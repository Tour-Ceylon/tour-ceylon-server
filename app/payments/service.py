"""Provider-agnostic payment orchestration. Never imports a gateway adapter."""
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Mapping, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.local_time import SRI_LANKA_TZ
from app.models.booking import Booking
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import InquiryStatus, PaymentMethod, PaymentTransactionStatus
from app.models.transportBooking import TransportBooking
from app.models.user import User
from app.payments.base import (
    CheckoutCustomer,
    CheckoutInstructions,
    CheckoutRequest,
    NormalizedPaymentEvent,
    PaymentProviderError,
)
from app.payments.constants import FINAL_STATUSES, PaymentMode, PaymentStatus, TargetType, VoidReason
from app.payments.errors import PaymentError
from app.payments import links, pricing
from app.payments.models import Payment
from app.payments.registry import get_provider
from app.payments.repository import PaymentRepository

logger = logging.getLogger("app.payments")

# The team has accepted the request: stays may now be paid for.
APPROVED_INQUIRY_STATUSES = (InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING)


@dataclass
class PaidNotice:
    """Plain snapshot used by the payment emails so the task needs no DB session.

    `event` says which email it is for: "paid" (money taken), "held" (card held, not charged yet).
    """

    booking_reference: str
    customer_name: str
    customer_email: str
    amount: Decimal
    currency: str
    order_id: str
    kind: str = TargetType.TRANSPORT_BOOKING.value
    event: str = "paid"
    respond_by: Optional[datetime] = None
    instant_confirmed: bool = False
    inquiry_id: Optional[str] = None


@dataclass
class ReleaseNotice:
    """A card hold that was released without charging the customer."""

    booking_reference: str
    customer_name: str
    customer_email: str
    amount: Decimal
    currency: str
    order_id: str
    reason: str
    kind: str = TargetType.TRANSPORT_BOOKING.value


@dataclass
class NotifyResult:
    http_status: int
    message: str
    paid_notice: Optional[PaidNotice] = None
    release_notice: Optional[ReleaseNotice] = None


def _two_dp(value) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def hold_mode_enabled(provider=None) -> bool:
    """True when new payments should hold the card first and capture on confirmation."""
    if not settings.PAYMENT_HOLD_ENABLED:
        return False
    try:
        provider = provider or get_provider()
    except PaymentProviderError:
        return False
    return bool(getattr(provider, "supports_hold", False))



class TransportBookingTarget:
    """Adapter between a transport booking and the payment module."""

    target_type = TargetType.TRANSPORT_BOOKING.value

    def load(self, db: Session, target_id) -> Optional[TransportBooking]:
        return db.get(TransportBooking, target_id)

    def authorize(
        self,
        booking: TransportBooking,
        user: Optional[User],
        reference: Optional[str],
        email: Optional[str],
    ) -> bool:
        if user is not None and booking.user_id is not None and booking.user_id == user.id:
            return True
        # Guest bookings (and bookings created before sign-in): reference + email must match.
        if reference and email:
            return (
                reference.strip().upper() == (booking.booking_reference or "").upper()
                and email.strip().lower() == (booking.customer_email or "").strip().lower()
            )
        return False

    def not_payable_reason(self, booking: TransportBooking, db: Session) -> Optional[str]:
        if booking.payment_status == "paid":
            return "This booking is already paid."
        if booking.booking_status in ("cancelled", "completed"):
            return f"This booking is {booking.booking_status} and cannot be paid."
        return None

    def awaiting_confirmation(self, booking: TransportBooking) -> bool:
        """True while the team/driver has not yet confirmed the transfer."""
        return (booking.booking_status or "pending").lower() == "pending"

    def is_closed(self, booking: TransportBooking) -> bool:
        return (booking.booking_status or "").lower() == "cancelled"

    def service_start_at(self, booking: TransportBooking) -> Optional[datetime]:
        if not booking.travel_date:
            return None
        t = booking.pickup_time or datetime.min.time()
        return datetime.combine(booking.travel_date, t, tzinfo=SRI_LANKA_TZ)

    def amount_and_currency(self, booking: TransportBooking, db: Session):
        return _two_dp(booking.total_price), (booking.currency or "").upper()

    def customer_name(self, booking: TransportBooking) -> str:
        return booking.customer_name

    def customer_email(self, booking: TransportBooking) -> str:
        return booking.customer_email

    def description(self, booking: TransportBooking) -> str:
        text = f"Transfer {booking.booking_reference}: {booking.pickup_location} to {booking.destination_location}"
        return text[:120]

    def customer(self, booking: TransportBooking) -> CheckoutCustomer:
        parts = (booking.customer_name or "").strip().split(" ", 1)
        return CheckoutCustomer(
            first_name=parts[0] or "Customer",
            last_name=parts[1] if len(parts) > 1 else "-",
            email=booking.customer_email,
            phone=(booking.customer_phone or "").strip() or "0000000000",
            address=(booking.pickup_location or "N/A")[:100],
            city="N/A",
            country=booking.customer_country or "Sri Lanka",
        )

    def reference(self, booking: TransportBooking) -> str:
        return booking.booking_reference

    def apply_status(self, db: Session, booking: TransportBooking, status: PaymentStatus) -> None:
        if status == PaymentStatus.SUCCEEDED:
            booking.payment_status = "paid"
            if booking.booking_status == "pending":
                booking.booking_status = "confirmed"
        elif status == PaymentStatus.REFUNDED:
            booking.payment_status = "refunded"
        elif status == PaymentStatus.PARTIALLY_REFUNDED:
            booking.payment_status = "partially_refunded"
        elif status == PaymentStatus.CHARGEDBACK:
            booking.payment_status = "chargedback"
        # pending / failed / cancelled leave the booking unpaid so the customer can retry.


class BookingInquiryTarget:
    """Cart checkout (stays, packages, safaris, experiences) paid online.

    The amount is rebuilt from database prices; the inquiry's own stored total
    is browser-supplied and is never charged.
    """

    target_type = TargetType.BOOKING_INQUIRY.value

    def load(self, db: Session, target_id) -> Optional[BookingInquiry]:
        return db.get(BookingInquiry, target_id)

    def authorize(
        self,
        inquiry: BookingInquiry,
        user: Optional[User],
        reference: Optional[str],
        email: Optional[str],
    ) -> bool:
        # Inquiries are created without sign-in, so reference + email is the proof.
        if not (reference and email):
            return False
        return (
            reference.strip().upper() == (inquiry.reference or "").upper()
            and email.strip().lower() == (inquiry.email or "").strip().lower()
        )

    def not_payable_reason(self, inquiry: BookingInquiry, db: Session) -> Optional[str]:
        if inquiry.status == InquiryStatus.CANCELLED:
            return "This booking request was cancelled and cannot be paid."
        # Instant-confirmation stays/safaris/experiences can be paid immediately at checkout (Booking.com / Agoda standard).
        # Only non-instant stays (e.g. manual approval or mixed with custom Tour Packages) wait for approval when holds are off.
        if (
            inquiry.status not in APPROVED_INQUIRY_STATUSES
            and pricing.contains_stay(db, inquiry.cart_items)
            and not pricing.is_instant_confirmation_cart(db, inquiry.cart_items)
            and not hold_mode_enabled()
        ):
            return (
                "Stays are paid after our team confirms availability. "
                "We will email you a secure payment link as soon as your rooms are confirmed."
            )
        return None

    def awaiting_confirmation(self, inquiry: BookingInquiry, db: Optional[Session] = None) -> bool:
        """True while the vendor/team has not yet accepted a manual-confirmation request.
        Instant-confirmation carts (Stays, Safaris, Experiences) do NOT wait for manual confirmation.
        """
        if inquiry.status in APPROVED_INQUIRY_STATUSES or inquiry.status == InquiryStatus.CANCELLED:
            return False
        if db is not None and pricing.is_instant_confirmation_cart(db, inquiry.cart_items):
            return False
        return True

    def is_closed(self, inquiry: BookingInquiry) -> bool:
        return inquiry.status == InquiryStatus.CANCELLED

    def service_start_at(self, inquiry: BookingInquiry) -> Optional[datetime]:
        earliest = None
        for item in inquiry.cart_items or []:
            if not isinstance(item, dict):
                continue
            raw = item.get("travel_date") or item.get("travelDate") or item.get("checkInDate")
            if not raw:
                continue
            parsed = pricing._to_date(raw)
            if parsed is not None:
                dt = datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)
                if earliest is None or dt < earliest:
                    earliest = dt
        return earliest

    def amount_and_currency(self, inquiry: BookingInquiry, db: Session):
        priced = pricing.price_cart_for_charge(db, inquiry.cart_items)
        return priced.amount, priced.currency

    def description(self, inquiry: BookingInquiry) -> str:
        titles = [str(i.get("title") or "") for i in (inquiry.cart_items or []) if isinstance(i, dict)]
        text = f"Booking {inquiry.reference}: " + ", ".join(t for t in titles if t)
        return text[:120]

    def customer(self, inquiry: BookingInquiry) -> CheckoutCustomer:
        return CheckoutCustomer(
            first_name=inquiry.first_name or "Customer",
            last_name=inquiry.last_name or "-",
            email=inquiry.email,
            phone=(inquiry.phone or "").strip() or "0000000000",
            address="N/A",
            city="N/A",
            country=inquiry.nationality or "Sri Lanka",
        )

    def reference(self, inquiry: BookingInquiry) -> str:
        return inquiry.reference

    def customer_name(self, inquiry: BookingInquiry) -> str:
        return f"{inquiry.first_name} {inquiry.last_name}".strip()

    def customer_email(self, inquiry: BookingInquiry) -> str:
        return inquiry.email

    def apply_status(self, db: Session, inquiry: BookingInquiry, status: PaymentStatus) -> None:
        # The inquiry keeps its own workflow status; "paid" is read from the payments table.
        # The booking the approval created (stays) records the money too.
        booking = db.get(Booking, inquiry.booking_id) if getattr(inquiry, "booking_id", None) else None
        if booking is None:
            return
        if status == PaymentStatus.SUCCEEDED:
            booking.payment_method = PaymentMethod.ONLINE
            booking.payment_status = PaymentTransactionStatus.SUCCEEDED
        elif status in (PaymentStatus.REFUNDED, PaymentStatus.CHARGEDBACK):
            booking.payment_status = PaymentTransactionStatus.REFUNDED


class VendorSettlementTarget:
    """Allows a vendor to pay owed Pay-at-Property commission to Tour Ceylon via instant PayHere checkout."""

    target_type = TargetType.VENDOR_SETTLEMENT.value

    def load(self, db: Session, target_id):
        from app.models.vendor_finance import VendorCommissionSettlement
        settlement = db.get(VendorCommissionSettlement, target_id)
        if settlement is not None and getattr(settlement, "vendor_id", None):
            try:
                settlement._vendor_user = db.get(User, settlement.vendor_id)
            except Exception:
                settlement._vendor_user = None
        return settlement

    def authorize(self, settlement, user: Optional[User], reference: Optional[str], email: Optional[str]) -> bool:
        if user is not None and settlement.vendor_id == user.id:
            return True
        vendor_email = self.customer_email(settlement)
        if reference and email and vendor_email:
            return (
                settlement.reference.upper() == reference.strip().upper()
                and email.strip().lower() == vendor_email.strip().lower()
            )
        return False

    def not_payable_reason(self, settlement, db: Session) -> Optional[str]:
        if settlement.status in ("paid", "verified"):
            return "This commission settlement is already paid."
        if settlement.status in ("cancelled", "rejected"):
            return "This commission settlement is closed."
        return None

    def awaiting_confirmation(self, settlement) -> bool:
        # Vendor settlements are always instant PayHere charges, never 48h holds.
        return False

    def is_closed(self, settlement) -> bool:
        return settlement.status in ("cancelled", "rejected")

    def service_start_at(self, settlement) -> Optional[datetime]:
        return None

    def amount_and_currency(self, settlement, db: Session):
        return _two_dp(settlement.amount), settlement.currency.upper()

    def description(self, settlement) -> str:
        return f"Commission Settlement {settlement.reference}"[:120]

    def _vendor_user(self, settlement) -> Optional[User]:
        return getattr(settlement, "_vendor_user", None)

    def customer(self, settlement) -> CheckoutCustomer:
        name = self.customer_name(settlement)
        parts = name.split(" ", 1)
        user = self._vendor_user(settlement)
        bp = getattr(user, "business_profile", None) if user is not None else None
        phone = ""
        if isinstance(bp, dict):
            phone = str(bp.get("phone") or bp.get("contact_phone") or "").strip()
        country = (getattr(user, "country", None) or "").strip() or "Sri Lanka" if user is not None else "Sri Lanka"
        return CheckoutCustomer(
            first_name=parts[0] or "Vendor",
            last_name=parts[1] if len(parts) > 1 else "Partner",
            email=self.customer_email(settlement) or "partner@tourceylon.com",
            phone=phone or "0770000000",
            address="Sri Lanka",
            city="Colombo",
            country=country,
        )

    def reference(self, settlement) -> str:
        return settlement.reference

    def customer_name(self, settlement) -> str:
        user = self._vendor_user(settlement)
        if user is not None:
            name = (getattr(user, "full_name", None) or getattr(user, "company_name", None) or "").strip()
            if name:
                return name
        return "Vendor Partner"

    def customer_email(self, settlement) -> str:
        user = self._vendor_user(settlement)
        if user is not None:
            email = (getattr(user, "email", None) or "").strip()
            if email:
                return email
        return ""

    def apply_status(self, db: Session, settlement, status: PaymentStatus) -> None:
        from app.services import vendor_finance_service

        if status == PaymentStatus.SUCCEEDED:
            vendor_finance_service.mark_payhere_settlement_paid(db, settlement)
        elif status in (PaymentStatus.FAILED, PaymentStatus.CANCELLED):
            settlement.status = status.value


_TARGETS = {
    TransportBookingTarget.target_type: TransportBookingTarget(),
    BookingInquiryTarget.target_type: BookingInquiryTarget(),
    VendorSettlementTarget.target_type: VendorSettlementTarget(),
}


def _get_target(target_type: str):
    target = _TARGETS.get(target_type)
    if target is None:
        raise PaymentError(400, "Unsupported payment target")
    return target


def initiate_checkout(
    db: Session,
    *,
    target_type: str,
    target_id,
    user: Optional[User],
    booking_reference: Optional[str],
    customer_email: Optional[str],
    expected_amount: Optional[Decimal] = None,
    idempotency_key: Optional[str] = None,
    return_url: Optional[str] = None,
    cancel_url: Optional[str] = None,
) -> tuple[Payment, CheckoutInstructions]:
    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        raise PaymentError(503, str(exc))

    target = _get_target(target_type)
    obj = target.load(db, target_id)
    # Same answer for "missing" and "not yours" so ids cannot be probed.
    if obj is None or not target.authorize(obj, user, booking_reference, customer_email):
        raise PaymentError(404, "Booking not found")

    return _start_payment(
        db,
        provider,
        target,
        target_type,
        obj,
        expected_amount,
        idempotency_key=idempotency_key,
        return_url=return_url,
        cancel_url=cancel_url,
    )


def initiate_link_checkout(
    db: Session, token: str, *, idempotency_key: Optional[str] = None
) -> tuple[Payment, CheckoutInstructions]:
    """Start a payment for an approved stay request from its emailed payment link."""
    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        raise PaymentError(503, str(exc))

    inquiry = _inquiry_from_token(db, token)
    return _start_payment(
        db,
        provider,
        _get_target(TargetType.BOOKING_INQUIRY.value),
        TargetType.BOOKING_INQUIRY.value,
        inquiry,
        None,
        idempotency_key=idempotency_key,
    )


def _inquiry_from_token(db: Session, token: str) -> BookingInquiry:
    inquiry = db.get(BookingInquiry, links.read_payment_token(token))
    if inquiry is None:
        raise PaymentError(404, "This payment link is not valid.")
    return inquiry


def get_link_summary(db: Session, token: str) -> dict:
    """What the pay page shows: the stay, the price and whether it can be paid right now."""
    inquiry = _inquiry_from_token(db, token)
    target = _get_target(TargetType.BOOKING_INQUIRY.value)
    summary = {
        "reference": inquiry.reference,
        "customer_name": target.customer_name(inquiry),
        "customer_email": inquiry.email,
        "state": "ready",
        "message": None,
        "amount": None,
        "currency": None,
        "subtotal": None,
        "taxes": None,
        "lines": [],
    }
    if PaymentRepository(db).has_succeeded_for_target(TargetType.BOOKING_INQUIRY.value, inquiry.id):
        return {**summary, "state": "paid", "message": "This booking has already been paid. Thank you!"}
    if PaymentRepository(db).get_held_for_target(TargetType.BOOKING_INQUIRY.value, inquiry.id) is not None:
        return {
            **summary,
            "state": "held",
            "message": "Your card is on hold for this booking. You will be charged as soon as it is confirmed.",
        }
    if inquiry.status == InquiryStatus.CANCELLED:
        return {**summary, "state": "cancelled", "message": "This booking request was cancelled."}
    reason = target.not_payable_reason(inquiry, db)
    if reason:
        return {**summary, "state": "not_approved", "message": reason}
    try:
        priced = pricing.price_cart_for_charge(db, inquiry.cart_items)
    except PaymentError as exc:
        return {**summary, "state": "unavailable", "message": exc.detail}
    return {
        **summary,
        "amount": priced.amount,
        "currency": priced.currency,
        "subtotal": priced.subtotal,
        "taxes": priced.taxes,
        "lines": [
            {
                "title": line.title,
                "start": line.start,
                "end": line.end,
                "nights": line.nights,
                "rooms": line.rooms,
                "travelers": line.travelers,
                "total": line.total,
            }
            for line in priced.lines
        ],
    }


def _start_payment(
    db: Session,
    provider,
    target,
    target_type: str,
    obj,
    expected_amount: Optional[Decimal],
    *,
    idempotency_key: Optional[str] = None,
    return_url: Optional[str] = None,
    cancel_url: Optional[str] = None,
):
    reason = target.not_payable_reason(obj, db)
    repo = PaymentRepository(db)
    if reason is None and repo.has_succeeded_for_target(target_type, obj.id):
        reason = "This booking is already paid."
    if reason is None and repo.get_held_for_target(target_type, obj.id) is not None:
        reason = "A payment hold is already in place for this booking. You will be charged only when it is confirmed."
    if reason:
        raise PaymentError(409, reason)

    clean_key = (idempotency_key or "").strip()[:128] or None
    if clean_key is not None:
        existing = repo.get_by_idempotency_key(clean_key, lock=True)
        if existing is not None:
            if existing.target_type != target_type or str(existing.target_id) != str(obj.id):
                raise PaymentError(409, "Idempotency-Key was already used for a different booking.")
            if existing.status == PaymentStatus.INITIATED.value:
                # Safe retry: return fresh signed instructions for the exact same order_id without duplicating the row.
                retry_mode = PaymentMode(existing.payment_mode or PaymentMode.CHARGE.value)
                retry_req = CheckoutRequest(
                    order_id=existing.order_id,
                    amount=_two_dp(existing.amount),
                    currency=existing.currency,
                    description=target.description(obj),
                    customer=target.customer(obj),
                    internal_reference=target.reference(obj),
                    internal_payment_id=str(existing.id),
                    return_url=return_url,
                    cancel_url=cancel_url,
                )
                try:
                    instructions = (
                        provider.create_authorization(retry_req)
                        if retry_mode == PaymentMode.HOLD
                        else provider.create_checkout(retry_req)
                    )
                except PaymentProviderError as exc:
                    raise PaymentError(400, str(exc))
                return existing, instructions
            raise PaymentError(409, "This payment request has already been processed.")

    amount, currency = target.amount_and_currency(obj, db)
    if expected_amount is not None and abs(_two_dp(expected_amount) - amount) > pricing.TOLERANCE:
        raise PaymentError(409, "The price has changed. Please review your booking and try again.")

    # Only use PayHere /pay/authorize card holds when BOTH holds are enabled AND the booking
    # actually requires manual approval. Instant-confirmation stays/safaris/experiences and
    # vendor commission settlements go straight to /pay/checkout so they can never stall in `authorized`.
    try:
        needs_hold = bool(target.awaiting_confirmation(obj, db))
    except TypeError:
        needs_hold = bool(target.awaiting_confirmation(obj))
    mode = PaymentMode.HOLD if (hold_mode_enabled(provider) and needs_hold) else PaymentMode.CHARGE

    order_id = f"TRT-{target.reference(obj)}-{uuid.uuid4().hex[:8]}"[:64]
    try:
        payment = repo.create(
            target_type=target_type,
            target_id=obj.id,
            provider=provider.name,
            order_id=order_id,
            amount=amount,
            currency=currency,
            status=PaymentStatus.INITIATED.value,
            payment_mode=mode.value,
            idempotency_key=clean_key,
        )

        request = CheckoutRequest(
            order_id=order_id,
            amount=amount,
            currency=currency,
            description=target.description(obj),
            customer=target.customer(obj),
            internal_reference=target.reference(obj),
            internal_payment_id=str(payment.id),
            return_url=return_url,
            cancel_url=cancel_url,
        )
        try:
            instructions = (
                provider.create_authorization(request) if mode == PaymentMode.HOLD else provider.create_checkout(request)
            )
        except PaymentProviderError as exc:
            db.rollback()
            raise PaymentError(400, str(exc))

        db.commit()
    except IntegrityError:
        db.rollback()
        if clean_key is not None:
            existing = repo.get_by_idempotency_key(clean_key)
            if existing is not None:
                if existing.target_type != target_type or str(existing.target_id) != str(obj.id):
                    raise PaymentError(409, "Idempotency-Key was already used for a different booking.")
                if existing.status == PaymentStatus.INITIATED.value:
                    retry_mode = PaymentMode(existing.payment_mode or PaymentMode.CHARGE.value)
                    retry_req = CheckoutRequest(
                        order_id=existing.order_id,
                        amount=_two_dp(existing.amount),
                        currency=existing.currency,
                        description=target.description(obj),
                        customer=target.customer(obj),
                        internal_reference=target.reference(obj),
                        internal_payment_id=str(existing.id),
                        return_url=return_url,
                        cancel_url=cancel_url,
                    )
                    retry_instructions = (
                        provider.create_authorization(retry_req)
                        if retry_mode == PaymentMode.HOLD
                        else provider.create_checkout(retry_req)
                    )
                    return existing, retry_instructions
                raise PaymentError(409, "This payment request has already been processed.")
        raise PaymentError(409, "A payment for this booking is already in progress or completed.")
    db.refresh(payment)
    return payment, instructions


def _notice_for(
    payment: Payment,
    target,
    obj,
    *,
    event: str = "paid",
    instant_confirmed: bool = False,
) -> PaidNotice:
    return PaidNotice(
        booking_reference=target.reference(obj),
        customer_name=target.customer_name(obj),
        customer_email=target.customer_email(obj),
        amount=_two_dp(payment.amount),
        currency=payment.currency,
        order_id=payment.order_id,
        kind=payment.target_type,
        event=event,
        respond_by=payment.hold_expires_at if event == "held" else None,
        instant_confirmed=instant_confirmed,
        inquiry_id=str(obj.id) if payment.target_type == TargetType.BOOKING_INQUIRY.value and obj is not None else None,
    )


def _release_notice_for(payment: Payment, target, obj, reason: str) -> ReleaseNotice:
    return ReleaseNotice(
        booking_reference=target.reference(obj),
        customer_name=target.customer_name(obj),
        customer_email=target.customer_email(obj),
        amount=_two_dp(payment.amount),
        currency=payment.currency,
        order_id=payment.order_id,
        reason=reason,
        kind=payment.target_type,
    )


def handle_notification(
    db: Session, raw_body: bytes, headers: Mapping[str, str]
) -> NotifyResult:
    provider = get_provider()
    event = provider.parse_and_verify_webhook(raw_body, headers)
    repo = PaymentRepository(db)

    payment = repo.get_by_order_id(event.order_id, lock=True) if event.order_id else None

    def audit() -> None:
        repo.add_event(
            payment_id=payment.id if payment else None,
            provider=provider.name,
            raw_payload=_redact(event.raw),
            signature_valid=event.signature_valid,
            status_code=event.status_code,
        )
        db.commit()

    if not event.signature_valid:
        audit()
        logger.warning("Rejected %s notification: invalid signature (order=%s)", provider.name, event.order_id)
        return NotifyResult(400, "invalid signature")

    if payment is None:
        audit()
        logger.warning("Rejected %s notification: unknown order %s", provider.name, event.order_id)
        return NotifyResult(400, "unknown order")

    if event.amount is None or _two_dp(event.amount) != _two_dp(payment.amount) or (
        (event.currency or "").upper() != payment.currency
    ):
        audit()
        logger.warning("Rejected notification for %s: amount/currency mismatch", payment.order_id)
        return NotifyResult(400, "amount mismatch")

    if event.status is None:
        audit()
        logger.warning("Rejected notification for %s: unknown status code", payment.order_id)
        return NotifyResult(400, "unknown status")

    current = PaymentStatus(payment.status)
    new = event.status

    # A successful hold notification (status_code=3, or status_code=2 on a hold payment)
    # means "authorised", not "paid": the money is only reserved until capture.
    holding = payment.payment_mode == PaymentMode.HOLD.value
    if new == PaymentStatus.AUTHORIZED or (holding and new == PaymentStatus.SUCCEEDED):
        if not event.authorization_token:
            audit()
            logger.warning("Rejected hold notification for %s: no authorization token", payment.order_id)
            return NotifyResult(400, "missing authorization token")
        new = PaymentStatus.AUTHORIZED

    # Idempotency: a final payment never changes, EXCEPT:
    # 1. SUCCEEDED / PARTIALLY_REFUNDED -> CHARGEDBACK (dispute after capture or partial refund)
    # 2. FAILED / CANCELLED -> AUTHORIZED / SUCCEEDED (PayHere lets the customer retry
    #    a different card on the same checkout session / order_id after a declined card!).
    allow_retry_recovery = current in (PaymentStatus.FAILED, PaymentStatus.CANCELLED) and new in (
        PaymentStatus.AUTHORIZED,
        PaymentStatus.SUCCEEDED,
    )
    if current in FINAL_STATUSES and not (
        (current in (PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED) and new == PaymentStatus.CHARGEDBACK)
        or allow_retry_recovery
    ):
        audit()
        return NotifyResult(200, "already processed")
    if new == current:
        audit()
        return NotifyResult(200, "already processed")

    target = _get_target(payment.target_type)
    if payment.target_type == TargetType.BOOKING_INQUIRY.value:
        # Lock the BookingInquiry row to prevent concurrent Cancel-vs-PayHere-Webhook races.
        obj = (
            db.query(BookingInquiry)
            .filter(BookingInquiry.id == payment.target_id)
            .with_for_update()
            .first()
        )
    else:
        obj = target.load(db, payment.target_id)

    payment.status = new.value
    if event.provider_payment_id:
        payment.provider_payment_id = event.provider_payment_id
    if new == PaymentStatus.AUTHORIZED:
        payment.authorization_token = event.authorization_token
        payment.authorized_at = _now()
        payment.hold_expires_at = payment.authorized_at + timedelta(hours=settings.PAYMENT_HOLD_SLA_HOURS)
    if new == PaymentStatus.SUCCEEDED:
        payment.captured_at = _now()

    instant_confirmed = False
    post_cancel_auto_refund = False
    if (
        new == PaymentStatus.SUCCEEDED
        and payment.target_type == TargetType.BOOKING_INQUIRY.value
        and obj is not None
    ):
        if obj.status == InquiryStatus.CANCELLED:
            # Race condition guard: booking was cancelled (by customer or expiry sweeper) before webhook arrived.
            # Do NOT resurrect cancelled inventory; auto-refund the captured payment right after commit.
            post_cancel_auto_refund = True
            logger.warning(
                "Payment %s SUCCEEDED for already-CANCELLED inquiry %s; keeping cancelled and scheduling auto-refund.",
                payment.order_id,
                obj.reference,
            )
        else:
            if (
                pricing.is_instant_confirmation_cart(db, obj.cart_items)
                and obj.status not in APPROVED_INQUIRY_STATUSES
            ):
                obj.status = InquiryStatus.CONVERTED_TO_BOOKING
                db.add(obj)
                db.flush()
                try:
                    from app.services.booking_inquiry_service import BookingInquiryService

                    with db.begin_nested():
                        BookingInquiryService(db)._auto_provision_stay_bookings(obj, confirm=True, commit=False)
                except Exception as prov_exc:
                    logger.error(
                        "Instant confirmation provisioning failed for %s: %s",
                        obj.reference,
                        prov_exc,
                    )
                instant_confirmed = True
            elif obj.status in APPROVED_INQUIRY_STATUSES:
                instant_confirmed = True

            # Record vendor online earning in ledger (idempotent; savepoint-protected).
            try:
                from app.services import vendor_finance_service

                with db.begin_nested():
                    vendor_finance_service.record_online_booking_earning(
                        db,
                        obj,
                        _two_dp(payment.amount),
                        payment.currency,
                        service_start_at=target.service_start_at(obj),
                    )
            except Exception as ledger_exc:
                logger.error("Could not record vendor ledger earning for %s: %s", payment.order_id, ledger_exc)

    if (
        current in (PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED)
        and new == PaymentStatus.CHARGEDBACK
        and payment.target_type == TargetType.BOOKING_INQUIRY.value
        and obj is not None
    ):
        already_refunded = _two_dp(payment.refunded_amount or Decimal("0.00"))
        remaining_charged = max(Decimal("0.00"), _two_dp(payment.amount) - already_refunded)
        if remaining_charged > Decimal("0.00"):
            try:
                from app.services import vendor_finance_service

                with db.begin_nested():
                    vendor_finance_service.record_online_booking_refund(
                        db,
                        obj,
                        remaining_charged,
                        payment.currency,
                        entry_type="chargeback_reversal",
                    )
            except Exception as ledger_exc:
                logger.error("Could not record vendor chargeback reversal for %s: %s", payment.order_id, ledger_exc)
        # Also cancel booking & release stay rooms so disputed reservations don't keep blocking inventory.
        if obj.status != InquiryStatus.CANCELLED:
            try:
                from app.services.booking_inquiry_service import BookingInquiryService

                with db.begin_nested():
                    obj.status = InquiryStatus.CANCELLED
                    stamp = _now().strftime("%Y-%m-%d %H:%M UTC")
                    note = f"[CHARGEBACK on {stamp}: payment {payment.order_id} disputed; inventory released]"
                    obj.internal_notes = f"{(obj.internal_notes or '').strip()}\n{note}".strip()
                    db.add(obj)
                    db.flush()
                    BookingInquiryService(db)._release_stay_bookings(obj)
            except Exception as cb_rel_exc:
                logger.error("Could not release inventory after chargeback for %s: %s", payment.order_id, cb_rel_exc)

    if obj is not None:
        target.apply_status(db, obj, new)
    repo.add_event(
        payment_id=payment.id,
        provider=provider.name,
        raw_payload=_redact(event.raw),
        signature_valid=True,
        status_code=event.status_code,
    )
    db.commit()  # payment, booking and audit row land together

    # Auto-reactivate any vendor listings that were auto-suspended for overdue commission
    if new == PaymentStatus.SUCCEEDED and payment.target_type == TargetType.VENDOR_SETTLEMENT.value and obj is not None:
        try:
            from app.services.ota_lifecycle_service import maybe_reactivate_vendor_listings

            maybe_reactivate_vendor_listings(db, obj.vendor_id, settlement_reference=obj.reference)
        except Exception as react_exc:
            logger.warning("Auto-reactivation check failed after PayHere settlement %s: %s", payment.order_id, react_exc)

    # Urgent admin email on PayHere chargeback (-3)
    if new == PaymentStatus.CHARGEDBACK and obj is not None:
        try:
            from app.integrations.email_provider import email_provider
            from app.services.ota_lifecycle_service import _run_bg

            _run_bg(
                email_provider.send_admin_urgent_payment_alert,
                event_title="PayHere Chargeback Received",
                booking_reference=target.reference(obj),
                amount=float(_two_dp(payment.amount)),
                currency=payment.currency,
                details=f"Payment {payment.order_id} was disputed/chargedback by the cardholder. Vendor ledger reversed and inventory released.",
            )
        except Exception:
            pass

    if post_cancel_auto_refund and obj is not None and payment.provider_payment_id:
        try:
            provider.refund(
                payment.provider_payment_id,
                _two_dp(payment.amount),
                reason=f"Auto-refund: booking {target.reference(obj)} was already cancelled",
            )
            payment.status = PaymentStatus.REFUNDED.value
            payment.refunded_amount = _two_dp(payment.amount)
            payment.refunded_at = _now()
            payment.refund_reason = "late_webhook_after_cancel"
            target.apply_status(db, obj, PaymentStatus.REFUNDED)
            repo.add_event(
                payment_id=payment.id,
                provider=provider.name,
                raw_payload={
                    "action": "auto_refund_post_cancel",
                    "order_id": payment.order_id,
                    "refund_amount": str(_two_dp(payment.amount)),
                },
                signature_valid=True,
                status_code="-3",
            )
            db.commit()
            try:
                from app.integrations.email_provider import email_provider
                from app.services.ota_lifecycle_service import _run_bg

                _run_bg(
                    email_provider.send_admin_urgent_payment_alert,
                    event_title="Late PayHere Webhook Auto-Refunded",
                    booking_reference=target.reference(obj),
                    amount=float(_two_dp(payment.amount)),
                    currency=payment.currency,
                    details=f"Payment {payment.order_id} arrived after booking was already cancelled; automatic PayHere refund succeeded.",
                )
            except Exception:
                pass
            return NotifyResult(
                200,
                "ok",
                release_notice=ReleaseNotice(
                    booking_reference=target.reference(obj),
                    customer_name=target.customer_name(obj),
                    customer_email=target.customer_email(obj),
                    amount=_two_dp(payment.amount),
                    currency=payment.currency,
                    order_id=payment.order_id,
                    reason="late_webhook_after_cancel",
                    kind=payment.target_type,
                ),
            )
        except Exception as refund_exc:
            logger.error(
                "Auto-refund failed for post-cancel payment %s (manual Admin refund required): %s",
                payment.order_id,
                refund_exc,
            )
            try:
                repo.add_event(
                    payment_id=payment.id,
                    provider=provider.name,
                    raw_payload={
                        "action": "auto_refund_post_cancel_failed",
                        "order_id": payment.order_id,
                        "error": str(refund_exc)[:300],
                    },
                    signature_valid=True,
                    status_code="0",
                )
                db.commit()
            except Exception:
                db.rollback()
            return NotifyResult(200, "ok")

    if new == PaymentStatus.AUTHORIZED and obj is not None:
        # The team may have answered before the hold landed: settle it straight away.
        # If the gateway capture/void call fails, keep the hold safely recorded as AUTHORIZED
        # and still return 200 to PayHere so it does not endlessly retry the webhook.
        if target.is_closed(obj):
            try:
                released = _void_payment(db, provider, payment, target, obj, VoidReason.CANCELLED)
                return NotifyResult(200, "ok", release_notice=released)
            except (PaymentError, PaymentProviderError) as exc:
                logger.error("Auto-void failed after hold landed for %s: %s", payment.order_id, exc)
                return NotifyResult(200, "ok")
        try:
            still_waiting = target.awaiting_confirmation(obj, db)
        except TypeError:
            still_waiting = target.awaiting_confirmation(obj)
        if not still_waiting:
            try:
                paid = _capture_payment(db, provider, payment, target, obj)
                return NotifyResult(200, "ok", paid_notice=paid)
            except (PaymentError, PaymentProviderError) as exc:
                logger.error("Auto-capture failed after hold landed for %s: %s", payment.order_id, exc)
                return NotifyResult(200, "ok")
        return NotifyResult(200, "ok", paid_notice=_notice_for(payment, target, obj, event="held"))

    notice = None
    if new == PaymentStatus.SUCCEEDED and obj is not None and not target.is_closed(obj):
        notice = _notice_for(payment, target, obj, instant_confirmed=instant_confirmed)
    return NotifyResult(200, "ok", notice)


# ── card holds: capture, void, expiry ─────────────────────────────────────────


def _capture_payment(db: Session, provider, payment: Payment, target, obj) -> PaidNotice:
    """Take the money from a held card. Raises PaymentError when PayHere refuses; the hold stays in place."""
    try:
        try:
            result = provider.capture(
                payment.authorization_token,
                _two_dp(payment.amount),
                note=f"Booking {target.reference(obj)} confirmed",
                order_id=payment.order_id,
            )
        except TypeError:
            result = provider.capture(
                payment.authorization_token,
                _two_dp(payment.amount),
                note=f"Booking {target.reference(obj)} confirmed",
            )
    except PaymentProviderError as exc:
        logger.error("Capture failed for %s: %s", payment.order_id, exc)
        raise PaymentError(502, f"The guest's card could not be charged: {exc}")

    now = _now()
    payment.status = PaymentStatus.SUCCEEDED.value
    payment.captured_at = now
    payment.authorization_token = None  # Clear sensitive token once captured
    if result.provider_payment_id:
        payment.provider_payment_id = result.provider_payment_id

    instant_confirmed = False
    if payment.target_type == TargetType.BOOKING_INQUIRY.value and obj is not None:
        if (
            pricing.is_instant_confirmation_cart(db, obj.cart_items)
            and obj.status not in APPROVED_INQUIRY_STATUSES
        ):
            obj.status = InquiryStatus.CONVERTED_TO_BOOKING
            db.add(obj)
            db.flush()
            try:
                from app.services.booking_inquiry_service import BookingInquiryService

                with db.begin_nested():
                    BookingInquiryService(db)._auto_provision_stay_bookings(obj, confirm=True, commit=False)
            except Exception as prov_exc:
                logger.error(
                    "Instant confirmation provisioning failed during auto-capture for %s: %s",
                    obj.reference,
                    prov_exc,
                )
            instant_confirmed = True
        elif obj.status in APPROVED_INQUIRY_STATUSES:
            instant_confirmed = True

    target.apply_status(db, obj, PaymentStatus.SUCCEEDED)
    if payment.target_type == TargetType.BOOKING_INQUIRY.value and obj is not None:
        try:
            from app.services import vendor_finance_service

            with db.begin_nested():
                vendor_finance_service.record_online_booking_earning(
                    db,
                    obj,
                    _two_dp(payment.amount),
                    payment.currency,
                    service_start_at=target.service_start_at(obj),
                )
        except Exception as ledger_exc:
            logger.error("Could not record vendor ledger earning for %s: %s", payment.order_id, ledger_exc)
    PaymentRepository(db).add_event(
        payment_id=payment.id,
        provider=provider.name,
        raw_payload={"action": "capture", "order_id": payment.order_id, "message": result.message},
        signature_valid=True,
        status_code="2",
    )
    db.commit()
    logger.info("Captured held payment %s (instant_confirmed=%s)", payment.order_id, instant_confirmed)
    return _notice_for(payment, target, obj, instant_confirmed=instant_confirmed)


def _void_payment(
    db: Session, provider, payment: Payment, target, obj, reason: VoidReason
) -> Optional[ReleaseNotice]:
    """Release a card hold without charging. A failure leaves the hold for the sweeper to retry."""
    try:
        provider.void(payment.authorization_token, reason=f"Booking {target.reference(obj)} {reason.value}")
    except PaymentProviderError as exc:
        logger.error("Could not release hold %s (%s): %s", payment.order_id, reason.value, exc)
        return None

    payment.status = PaymentStatus.VOIDED.value
    payment.voided_at = _now()
    payment.void_reason = reason.value
    payment.authorization_token = None  # Clear sensitive token once voided
    PaymentRepository(db).add_event(
        payment_id=payment.id,
        provider=provider.name,
        raw_payload={"action": "void", "order_id": payment.order_id, "reason": reason.value},
        signature_valid=True,
        status_code="-1",
    )
    db.commit()
    logger.info("Released hold %s (%s)", payment.order_id, reason.value)
    return _release_notice_for(payment, target, obj, reason.value)


def capture_for_target(db: Session, target_type: str, target_id) -> Optional[PaidNotice]:
    """The vendor/team accepted: charge the held card. None when there is no hold (nothing to do).

    Raises PaymentError if the card cannot be charged, so the caller can refuse the acceptance.
    """
    repo = PaymentRepository(db)
    payment = repo.get_held_for_target(target_type, target_id, lock=True)
    if payment is None:
        return None
    target = _get_target(target_type)
    obj = target.load(db, target_id)
    if obj is None:
        return None
    return _capture_payment(db, get_provider(), payment, target, obj)


def void_for_target(
    db: Session, target_type: str, target_id, reason: VoidReason
) -> Optional[ReleaseNotice]:
    """The vendor/team rejected (or the guest cancelled): release the hold. None when there is no hold."""
    repo = PaymentRepository(db)
    payment = repo.get_held_for_target(target_type, target_id, lock=True)
    if payment is None:
        return None
    target = _get_target(target_type)
    obj = target.load(db, target_id)
    if obj is None:
        return None
    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        logger.error("Cannot release hold %s: %s", payment.order_id, exc)
        return None
    return _void_payment(db, provider, payment, target, obj, reason)


FREE_CANCELLATION_HOURS = 24
LATE_CANCELLATION_REFUND_RATIO = Decimal("0.50")

_CANCELLATION_PRESET_HOURS: dict[str, tuple[int, Decimal, bool]] = {
    "non_refundable": (0, Decimal("0.00"), True),
    "flexible_24h": (24, Decimal("0.50"), False),
    "moderate_48h": (48, Decimal("0.50"), False),
    "strict_72h": (72, Decimal("0.50"), False),
    "standard_7d": (7 * 24, Decimal("0.50"), False),
    "strict_14d": (14 * 24, Decimal("0.50"), False),
}


def _resolve_inquiry_cancellation_policy(
    db: Optional[Session],
    inquiry: Optional[BookingInquiry],
) -> Optional[tuple[int, Decimal, bool]]:
    """Inspect inquiry cart items & listing policies to derive (free_hours, late_ratio, is_non_refundable).

    Returns None when no custom policy is configured so caller falls back to the 24h / 50% default.
    """
    if inquiry is None:
        return None
    items = [i for i in (getattr(inquiry, "cart_items", None) or []) if isinstance(i, dict)]
    if not items:
        return None

    # 1. Explicit non-refundable rate plan on any line overrides everything
    for item in items:
        rp = str(item.get("rate_plan") or item.get("ratePlan") or "").strip().lower()
        if rp == "non_refundable":
            return (0, Decimal("0.00"), True)

    if db is None:
        return None

    from sqlalchemy.exc import OperationalError
    from app.models.listing import Listing
    from app.models.stay import StayProperty

    best_hours: Optional[int] = None
    best_late_ratio: Optional[Decimal] = None
    found_custom = False

    def _apply_policy(hours: int, ratio: Decimal, non_ref: bool) -> bool:
        nonlocal best_hours, best_late_ratio, found_custom
        found_custom = True
        if non_ref:
            return True
        if best_hours is None or hours > best_hours:
            best_hours = hours
        if best_late_ratio is None or ratio < best_late_ratio:
            best_late_ratio = ratio
        return False

    for item in items:
        raw_lid = item.get("listing_id") or item.get("listingId")
        if not raw_lid:
            continue
        try:
            lid = uuid.UUID(str(raw_lid))
        except (ValueError, TypeError):
            continue

        listing = None
        stay = None
        try:
            with db.begin_nested():
                listing = db.get(Listing, lid)
        except OperationalError:
            listing = None
        try:
            with db.begin_nested():
                stay = (
                    db.query(StayProperty)
                    .filter((StayProperty.id == lid) | (StayProperty.listing_id == lid))
                    .first()
                )
        except OperationalError:
            stay = None

        if stay is not None and isinstance(stay.policies, dict):
            policies = stay.policies
            preset = str(policies.get("cancellationPreset") or policies.get("cancellation_preset") or "").strip().lower()
            if preset in _CANCELLATION_PRESET_HOURS:
                h, r, nr = _CANCELLATION_PRESET_HOURS[preset]
                if _apply_policy(h, r, nr):
                    return (0, Decimal("0.00"), True)
                continue

            policy_text = str(policies.get("cancellationPolicy") or policies.get("cancellation_policy") or "").strip().lower()
            if "non-refundable" in policy_text or "non_refundable" in policy_text or "no refund" in policy_text:
                return (0, Decimal("0.00"), True)

            window_days = policies.get("cancellationWindowDays")
            if window_days is None:
                window_days = policies.get("cancellation_window_days")
            partial_pct = policies.get("partialRefundPercent")
            if partial_pct is None:
                partial_pct = policies.get("partial_refund_percent")

            if window_days is not None or partial_pct is not None:
                try:
                    h = max(0, int(window_days) * 24) if window_days is not None else FREE_CANCELLATION_HOURS
                except (ValueError, TypeError):
                    h = FREE_CANCELLATION_HOURS
                try:
                    if partial_pct is not None:
                        pct = min(max(Decimal(str(partial_pct)), Decimal("0")), Decimal("100"))
                        r = (pct / Decimal("100")).quantize(Decimal("0.01"))
                    else:
                        r = LATE_CANCELLATION_REFUND_RATIO
                except Exception:
                    r = LATE_CANCELLATION_REFUND_RATIO
                if _apply_policy(h, r, False):
                    return (0, Decimal("0.00"), True)
                continue

        if listing is not None:
            ltype = str(getattr(listing.listing_type, "value", listing.listing_type) or "").lower()
            extra = None
            try:
                with db.begin_nested():
                    if ltype == "tour":
                        det = getattr(listing, "tour_detail", None)
                        extra = getattr(det, "extra_details", None) if det else None
                    elif ltype == "safari":
                        det = getattr(listing, "safari_detail", None)
                        extra = getattr(det, "extra_details", None) if det else None
                    elif ltype in ("experience", "activity"):
                        det = getattr(listing, "activity_detail", None)
                        extra = getattr(det, "extra_details", None) if det else None
            except OperationalError:
                extra = None

            if isinstance(extra, dict):
                preset = str(extra.get("cancellationPreset") or extra.get("cancellation_preset") or "").strip().lower()
                if preset in _CANCELLATION_PRESET_HOURS:
                    h, r, nr = _CANCELLATION_PRESET_HOURS[preset]
                    partial_pct = extra.get("partialRefundPercent")
                    if not nr and partial_pct is not None:
                        try:
                            pct = min(max(Decimal(str(partial_pct)), Decimal("0")), Decimal("100"))
                            r = (pct / Decimal("100")).quantize(Decimal("0.01"))
                        except Exception:
                            pass
                    if _apply_policy(h, r, nr):
                        return (0, Decimal("0.00"), True)

    if not found_custom:
        return None
    return (
        best_hours if best_hours is not None else FREE_CANCELLATION_HOURS,
        best_late_ratio if best_late_ratio is not None else LATE_CANCELLATION_REFUND_RATIO,
        False,
    )


def calculate_cancellation_refund(
    amount: Decimal,
    service_start_at: Optional[datetime],
    now: Optional[datetime] = None,
    *,
    full_refund: bool = False,
    db: Optional[Session] = None,
    inquiry: Optional[BookingInquiry] = None,
) -> tuple[Decimal, str]:
    """Per-listing cancellation refund engine (falls back to 24h full / <24h 50% rule):
    - Vendor/admin rejection (full_refund=True): 100% refund.
    - Non-refundable ratePlan or listing preset: 0% refund.
    - Listing-configured window (Stay policies or Tour/Safari/Experience cancellationPreset):
      100% refund >= window before start; partialRefundPercent (default 50%) within window.
    - Default (unconfigured): >= 24h -> 100%, < 24h -> 50%.
    """
    full = _two_dp(amount)
    if full_refund:
        return full, "full_refund"

    custom = _resolve_inquiry_cancellation_policy(db, inquiry)
    if custom is not None:
        free_hours, late_ratio, is_non_refundable = custom
        if is_non_refundable:
            return Decimal("0.00"), "non_refundable"
        if service_start_at is None:
            return full, "full_refund"
        now = now or _now()
        start = service_start_at if service_start_at.tzinfo is not None else service_start_at.replace(tzinfo=timezone.utc)
        if (start - now) >= timedelta(hours=free_hours):
            return full, f"cancelled_before_{free_hours}h"
        refund_amt = _two_dp(full * late_ratio)
        return refund_amt, f"cancelled_within_{free_hours}h_{int(late_ratio * 100)}pct"

    if service_start_at is None:
        return full, "full_refund"
    now = now or _now()
    start = service_start_at if service_start_at.tzinfo is not None else service_start_at.replace(tzinfo=timezone.utc)
    if (start - now) >= timedelta(hours=FREE_CANCELLATION_HOURS):
        return full, "cancelled_before_24h"
    return _two_dp(full * LATE_CANCELLATION_REFUND_RATIO), "cancelled_within_24h_50pct"


def refund_for_target(
    db: Session,
    target_type: str,
    target_id,
    *,
    reason: VoidReason = VoidReason.CANCELLED,
    full_refund: bool = False,
    now: Optional[datetime] = None,
    raise_on_failure: bool = False,
) -> Optional[ReleaseNotice]:
    """Handle cancellation/rejection money reversal for a booking:
    - If still held (`authorized`): void the hold (100% free, 0 charged).
    - If already captured (`succeeded`): refund according to per-listing cancellation policy
      (default: 100% >= 24h or vendor rejected, 50% < 24h; 0% for non-refundable).
    """
    held_notice = void_for_target(db, target_type, target_id, reason)
    if held_notice is not None:
        return held_notice

    repo = PaymentRepository(db)
    payment = repo.get_succeeded_for_target(target_type, target_id, lock=True)
    if payment is None or not payment.provider_payment_id:
        return None

    target = _get_target(target_type)
    obj = target.load(db, target_id)
    if obj is None:
        return None

    start_at = target.service_start_at(obj) if hasattr(target, "service_start_at") else None
    refund_amount, policy_tag = calculate_cancellation_refund(
        _two_dp(payment.amount),
        start_at,
        now=now,
        full_refund=full_refund or reason == VoidReason.REJECTED,
        db=db,
        inquiry=obj if payment.target_type == TargetType.BOOKING_INQUIRY.value else None,
    )

    if refund_amount <= Decimal("0.00"):
        payment.refunded_amount = Decimal("0.00")
        payment.refund_reason = policy_tag
        repo.add_event(
            payment_id=payment.id,
            provider=payment.provider,
            raw_payload={
                "action": "refund_skipped_non_refundable",
                "order_id": payment.order_id,
                "refund_amount": "0.00",
                "policy": policy_tag,
            },
            signature_valid=True,
            status_code="0",
        )
        db.commit()
        logger.info("No refund issued for non-refundable booking %s (%s)", payment.order_id, policy_tag)
        return ReleaseNotice(
            booking_reference=target.reference(obj),
            customer_name=target.customer_name(obj),
            customer_email=target.customer_email(obj),
            amount=Decimal("0.00"),
            currency=payment.currency,
            order_id=payment.order_id,
            reason=policy_tag,
            kind=payment.target_type,
        )

    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        logger.error("Cannot refund %s: %s", payment.order_id, exc)
        return None

    is_full = refund_amount >= _two_dp(payment.amount)
    description = (
        f"Booking {target.reference(obj)} cancelled (100% refund)"
        if is_full
        else f"Booking {target.reference(obj)} late cancellation ({policy_tag})"
    )

    try:
        provider.refund(payment.provider_payment_id, refund_amount, reason=description)
    except (PaymentProviderError, NotImplementedError) as exc:
        logger.error("Refund failed for %s: %s", payment.order_id, exc)
        try:
            with db.begin_nested():
                repo.add_event(
                    payment_id=payment.id,
                    provider=provider.name,
                    raw_payload={
                        "action": "refund_failed",
                        "order_id": payment.order_id,
                        "attempted_amount": str(refund_amount),
                        "policy": policy_tag,
                        "error": str(exc)[:300],
                    },
                    signature_valid=True,
                    status_code="0",
                )
            db.commit()
        except Exception:
            db.rollback()
        if raise_on_failure:
            raise PaymentError(502, f"The payment gateway could not process the refund: {exc}")
        return None

    already_refunded = _two_dp(payment.refunded_amount or Decimal("0.00"))
    new_total_refunded = min(_two_dp(payment.amount), _two_dp(already_refunded + refund_amount))
    is_full = new_total_refunded >= _two_dp(payment.amount)
    payment.status = PaymentStatus.REFUNDED.value if is_full else PaymentStatus.PARTIALLY_REFUNDED.value
    payment.refunded_amount = new_total_refunded
    payment.refunded_at = _now()
    payment.refund_reason = policy_tag
    if is_full:
        target.apply_status(db, obj, PaymentStatus.REFUNDED)
    else:
        target.apply_status(db, obj, PaymentStatus.PARTIALLY_REFUNDED)
    if payment.target_type == TargetType.BOOKING_INQUIRY.value and obj is not None:
        try:
            from app.services import vendor_finance_service

            with db.begin_nested():
                vendor_finance_service.record_online_booking_refund(
                    db, obj, refund_amount, payment.currency
                )
        except Exception as ledger_exc:
            logger.error("Could not record vendor refund reversal for %s: %s", payment.order_id, ledger_exc)
    repo.add_event(
        payment_id=payment.id,
        provider=provider.name,
        raw_payload={
            "action": "refund",
            "order_id": payment.order_id,
            "refund_amount": str(refund_amount),
            "policy": policy_tag,
        },
        signature_valid=True,
        status_code="-3",
    )
    db.commit()
    logger.info("Refunded %s %s for %s (%s)", refund_amount, payment.currency, payment.order_id, policy_tag)
    return ReleaseNotice(
        booking_reference=target.reference(obj),
        customer_name=target.customer_name(obj),
        customer_email=target.customer_email(obj),
        amount=refund_amount,
        currency=payment.currency,
        order_id=payment.order_id,
        reason=policy_tag,
        kind=payment.target_type,
    )


def reapply_paid_status(db: Session, target_type: str, target_id) -> None:
    """Re-record a succeeded payment on its booking.

    A stay's booking is only created when the request is approved, which can be just after the card was
    captured, so the paid state is written again once the booking exists.
    """
    if not PaymentRepository(db).has_succeeded_for_target(target_type, target_id):
        return
    target = _get_target(target_type)
    obj = target.load(db, target_id)
    if obj is not None:
        target.apply_status(db, obj, PaymentStatus.SUCCEEDED)
        db.commit()


def release_stale_holds(db: Session, now: Optional[datetime] = None) -> List[ReleaseNotice]:
    """Release holds nobody answered in time, and holds whose booking was cancelled. Safe to run often."""
    now = now or _now()
    repo = PaymentRepository(db)
    try:
        provider = get_provider()
    except PaymentProviderError:
        return []

    released: List[ReleaseNotice] = []
    for held in repo.list_held():
        payment = repo.get_by_order_id(held.order_id, lock=True)
        if payment is None or payment.status != PaymentStatus.AUTHORIZED.value:
            continue
        target = _get_target(payment.target_type)
        obj = target.load(db, payment.target_id)
        if obj is None:
            continue

        expires_at = payment.hold_expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)

        if target.is_closed(obj):
            reason = VoidReason.CANCELLED
        elif expires_at is not None and expires_at <= now:
            try:
                still_waiting = target.awaiting_confirmation(obj, db=db)
            except TypeError:
                still_waiting = target.awaiting_confirmation(obj)
            if not still_waiting:
                continue
            reason = VoidReason.EXPIRED
        else:
            continue

        notice = _void_payment(db, provider, payment, target, obj, reason)
        if notice is not None:
            released.append(notice)
    return released


_SENSITIVE_EVENT_KEYS = frozenset(
    {
        "merchant_secret",
        "secret",
        "authorization_token",
        "md5sig",
        "card_no",
        "card_holder_name",
    }
)


def _redact(raw: dict) -> dict:
    """Keep the audit payload useful while stripping secrets, tokens, signatures, and card PII."""
    return {k: v for k, v in raw.items() if k.lower() not in _SENSITIVE_EVENT_KEYS}


def can_view_payment(
    payment: Payment, db: Session, user: Optional[User], email: Optional[str]
) -> bool:
    if user is not None:
        role = getattr(user.role, "value", str(user.role)).upper()
        if role == "ADMIN":
            return True
    target = _TARGETS.get(payment.target_type)
    obj = target.load(db, payment.target_id) if target else None
    if obj is None:
        return False
    expected_email = (target.customer_email(obj) or "").strip().lower()
    if user is not None:
        if getattr(obj, "user_id", None) is not None and obj.user_id == user.id:
            return True
        if getattr(obj, "vendor_id", None) is not None and obj.vendor_id == user.id:
            return True
        user_email = (getattr(user, "email", None) or "").strip().lower()
        if user_email and expected_email and user_email == expected_email:
            return True
    return bool(email and expected_email) and email.strip().lower() == expected_email


def enrich_payment_target_meta(db: Session, payment: Payment) -> dict:
    """Resolve booking reference, customer name, and customer email for admin display/receipts."""
    target = _TARGETS.get(payment.target_type)
    if target is None:
        return {"booking_reference": None, "customer_email": None, "customer_name": None}
    obj = target.load(db, payment.target_id)
    if obj is None:
        return {"booking_reference": None, "customer_email": None, "customer_name": None}
    return {
        "booking_reference": target.reference(obj),
        "customer_email": target.customer_email(obj) or None,
        "customer_name": target.customer_name(obj) or None,
    }


def get_cancellation_refund_preview(db: Session, inquiry: BookingInquiry) -> dict:
    """Preview what refund (if any) a guest would receive if they cancel right now."""
    repo = PaymentRepository(db)
    held = repo.get_held_for_target(TargetType.BOOKING_INQUIRY.value, inquiry.id)
    if held is not None:
        return {
            "has_online_payment": True,
            "payment_status": held.status,
            "paid_amount": float(_two_dp(held.amount)),
            "currency": held.currency,
            "refund_amount": float(_two_dp(held.amount)),
            "refund_percent": 100,
            "policy_tag": "card_hold_release",
            "is_non_refundable": False,
            "summary": "Your card hold will be released in full with no charge.",
        }

    paid = repo.get_succeeded_for_target(TargetType.BOOKING_INQUIRY.value, inquiry.id)
    if paid is not None:
        target = _get_target(TargetType.BOOKING_INQUIRY.value)
        start_at = target.service_start_at(inquiry)
        amt = _two_dp(paid.amount)
        already_refunded = _two_dp(paid.refunded_amount or Decimal("0.00"))
        remaining = max(Decimal("0.00"), amt - already_refunded)
        refund_amt, policy_tag = calculate_cancellation_refund(
            amt, start_at, db=db, inquiry=inquiry
        )
        refund_amt = min(refund_amt, remaining)
        pct = int((refund_amt / amt * Decimal("100")).quantize(Decimal("1"))) if amt > 0 else 0
        is_nr = policy_tag == "non_refundable" or refund_amt <= Decimal("0.00")
        if is_nr:
            summary = f"This booking is non-refundable. Cancelling now results in a 0% refund ({paid.currency} 0.00)."
        elif pct >= 100:
            summary = f"Eligible for a 100% full refund ({paid.currency} {refund_amt:.2f})."
        else:
            summary = (
                f"Late cancellation policy applies: you will receive a {pct}% partial refund "
                f"({paid.currency} {refund_amt:.2f} of {paid.currency} {amt:.2f})."
            )
        return {
            "has_online_payment": True,
            "payment_status": paid.status,
            "paid_amount": float(amt),
            "currency": paid.currency,
            "refund_amount": float(refund_amt),
            "refund_percent": pct,
            "policy_tag": policy_tag,
            "is_non_refundable": is_nr,
            "summary": summary,
        }

    return {
        "has_online_payment": False,
        "payment_status": None,
        "paid_amount": 0.0,
        "currency": str(getattr(inquiry.currency, "value", inquiry.currency) or "LKR"),
        "refund_amount": 0.0,
        "refund_percent": 0,
        "policy_tag": "no_online_charge",
        "is_non_refundable": False,
        "summary": "No online card payment was charged for this booking.",
    }


def admin_refund_payment(
    db: Session,
    payment_id,
    *,
    amount: Optional[Decimal] = None,
    reason: str = "Admin refund",
    admin_user: Optional[User] = None,
) -> tuple[Payment, Optional[ReleaseNotice]]:
    """Admin manual full or partial refund against live PayHere + atomic vendor ledger reversal."""
    repo = PaymentRepository(db)
    payment = repo.get(payment_id, lock=True)
    if payment is None:
        raise PaymentError(404, "Payment not found")
    if payment.status not in (PaymentStatus.SUCCEEDED.value, PaymentStatus.PARTIALLY_REFUNDED.value):
        raise PaymentError(
            409,
            f"Only 'succeeded' or 'partially_refunded' payments can be refunded (current status: '{payment.status}').",
        )
    if not payment.provider_payment_id:
        raise PaymentError(
            409,
            "This payment has no PayHere payment_id on file. Run Sync with PayHere first to retrieve it.",
        )

    paid_total = _two_dp(payment.amount)
    already_refunded = _two_dp(payment.refunded_amount or Decimal("0.00"))
    remaining = max(Decimal("0.00"), paid_total - already_refunded)
    if remaining <= Decimal("0.00"):
        raise PaymentError(409, "This payment has already been refunded in full.")

    refund_amt = _two_dp(amount) if amount is not None else remaining
    if refund_amt <= Decimal("0.00") or refund_amt > remaining:
        raise PaymentError(
            400,
            f"Refund amount must be between 0.01 and {remaining:.2f} {payment.currency}.",
        )

    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        raise PaymentError(503, str(exc))

    clean_reason = (reason or "Admin refund").strip()[:200]
    try:
        provider.refund(payment.provider_payment_id, refund_amt, reason=clean_reason)
    except (PaymentProviderError, NotImplementedError) as exc:
        repo.add_event(
            payment_id=payment.id,
            provider=provider.name,
            raw_payload={
                "action": "admin_refund_failed",
                "order_id": payment.order_id,
                "attempted_amount": str(refund_amt),
                "reason": clean_reason,
                "admin_id": str(admin_user.id) if admin_user else None,
                "error": str(exc)[:300],
            },
            signature_valid=True,
            status_code="0",
        )
        db.commit()
        raise PaymentError(502, f"PayHere refund failed: {exc}")

    new_total_refunded = _two_dp(already_refunded + refund_amt)
    is_full = new_total_refunded >= paid_total
    payment.status = PaymentStatus.REFUNDED.value if is_full else PaymentStatus.PARTIALLY_REFUNDED.value
    payment.refunded_amount = new_total_refunded
    payment.refunded_at = _now()
    payment.refund_reason = clean_reason[:64]

    target = _TARGETS.get(payment.target_type)
    obj = target.load(db, payment.target_id) if target else None
    if target and obj is not None:
        target.apply_status(db, obj, PaymentStatus.REFUNDED if is_full else PaymentStatus.PARTIALLY_REFUNDED)
        if payment.target_type == TargetType.BOOKING_INQUIRY.value:
            try:
                from app.services import vendor_finance_service

                with db.begin_nested():
                    vendor_finance_service.record_online_booking_refund(
                        db,
                        obj,
                        refund_amt,
                        payment.currency,
                        source_override_id=uuid.uuid4() if already_refunded > 0 else None,
                        description_override=f"Admin refund for {obj.reference} ({clean_reason})",
                    )
            except Exception as ledger_exc:
                logger.error("Admin refund ledger reversal failed for %s: %s", payment.order_id, ledger_exc)

    repo.add_event(
        payment_id=payment.id,
        provider=provider.name,
        raw_payload={
            "action": "admin_refund",
            "order_id": payment.order_id,
            "refund_amount": str(refund_amt),
            "total_refunded": str(new_total_refunded),
            "reason": clean_reason,
            "admin_id": str(admin_user.id) if admin_user else None,
        },
        signature_valid=True,
        status_code="-3",
    )
    db.commit()
    db.refresh(payment)

    notice = (
        ReleaseNotice(
            booking_reference=target.reference(obj),
            customer_name=target.customer_name(obj),
            customer_email=target.customer_email(obj),
            amount=refund_amt,
            currency=payment.currency,
            order_id=payment.order_id,
            reason=clean_reason,
            kind=payment.target_type,
        )
        if target and obj is not None
        else None
    )
    return payment, notice


def admin_capture_payment(
    db: Session, payment_id, *, admin_user: Optional[User] = None
) -> tuple[Payment, Optional[PaidNotice]]:
    """Admin manual capture of a stuck `authorized` card hold."""
    repo = PaymentRepository(db)
    payment = repo.get(payment_id, lock=True)
    if payment is None:
        raise PaymentError(404, "Payment not found")
    if payment.status != PaymentStatus.AUTHORIZED.value:
        raise PaymentError(409, f"Only 'authorized' holds can be captured (current status: '{payment.status}').")
    target = _get_target(payment.target_type)
    obj = target.load(db, payment.target_id)
    if obj is None:
        raise PaymentError(404, "Linked booking target not found")
    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        raise PaymentError(503, str(exc))
    notice = _capture_payment(db, provider, payment, target, obj)
    db.refresh(payment)
    return payment, notice


def admin_void_payment(
    db: Session,
    payment_id,
    *,
    reason: str = "Admin voided card hold",
    admin_user: Optional[User] = None,
) -> tuple[Payment, Optional[ReleaseNotice]]:
    """Admin manual void of a stuck `authorized` card hold."""
    repo = PaymentRepository(db)
    payment = repo.get(payment_id, lock=True)
    if payment is None:
        raise PaymentError(404, "Payment not found")
    if payment.status != PaymentStatus.AUTHORIZED.value:
        raise PaymentError(409, f"Only 'authorized' holds can be voided (current status: '{payment.status}').")
    target = _get_target(payment.target_type)
    obj = target.load(db, payment.target_id)
    if obj is None:
        raise PaymentError(404, "Linked booking target not found")
    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        raise PaymentError(503, str(exc))
    notice = _void_payment(db, provider, payment, target, obj, VoidReason.CANCELLED)
    if notice is None:
        raise PaymentError(502, "PayHere could not release the card hold.")
    db.refresh(payment)
    return payment, notice


def admin_sync_payment(
    db: Session, payment_id, *, admin_user: Optional[User] = None
) -> dict:
    """Reconcile a local payment row against PayHere's `/merchant/v1/payment/search` Retrieval API."""
    repo = PaymentRepository(db)
    payment = repo.get(payment_id, lock=True)
    if payment is None:
        raise PaymentError(404, "Payment not found")

    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        raise PaymentError(503, str(exc))

    try:
        lookup = provider.search_payment(payment.order_id)
    except (PaymentProviderError, NotImplementedError) as exc:
        raise PaymentError(502, f"Could not query PayHere for order {payment.order_id}: {exc}")

    repo.add_event(
        payment_id=payment.id,
        provider=provider.name,
        raw_payload={
            "action": "admin_sync",
            "order_id": payment.order_id,
            "found": lookup.found,
            "provider_status": lookup.status.value if lookup.status else lookup.status_code,
            "provider_payment_id": lookup.provider_payment_id,
            "admin_id": str(admin_user.id) if admin_user else None,
        },
        signature_valid=True,
        status_code=lookup.status_code or "0",
    )

    if not lookup.found:
        db.commit()
        db.refresh(payment)
        return {
            "payment": payment,
            "provider_found": False,
            "provider_status": None,
            "changed": False,
            "message": "PayHere has no transaction record for this order_id (checkout was likely abandoned).",
        }

    changed = False
    if lookup.provider_payment_id and not payment.provider_payment_id:
        payment.provider_payment_id = lookup.provider_payment_id
        changed = True

    current = PaymentStatus(payment.status)
    remote = lookup.status
    target = _TARGETS.get(payment.target_type)
    obj = target.load(db, payment.target_id) if target else None
    notice: Optional[PaidNotice] = None

    if remote is not None and remote != current:
        if current in (PaymentStatus.INITIATED, PaymentStatus.PENDING) or (
            current in (PaymentStatus.FAILED, PaymentStatus.CANCELLED)
            and remote in (PaymentStatus.SUCCEEDED, PaymentStatus.AUTHORIZED)
        ):
            payment.status = remote.value
            changed = True
            instant_confirmed = False
            if remote == PaymentStatus.SUCCEEDED:
                payment.captured_at = payment.captured_at or _now()
                if obj is not None and target is not None:
                    if payment.target_type == TargetType.BOOKING_INQUIRY.value and obj.status != InquiryStatus.CANCELLED:
                        if pricing.is_instant_confirmation_cart(db, obj.cart_items) and obj.status not in APPROVED_INQUIRY_STATUSES:
                            obj.status = InquiryStatus.CONVERTED_TO_BOOKING
                            instant_confirmed = True
                            db.add(obj)
                            db.flush()
                            try:
                                from app.services.booking_inquiry_service import BookingInquiryService

                                with db.begin_nested():
                                    BookingInquiryService(db)._auto_provision_stay_bookings(obj, confirm=True, commit=False)
                            except Exception as prov_exc:
                                logger.error("Sync provisioning failed for %s: %s", obj.reference, prov_exc)
                        try:
                            from app.services import vendor_finance_service

                            with db.begin_nested():
                                vendor_finance_service.record_online_booking_earning(
                                    db,
                                    obj,
                                    _two_dp(payment.amount),
                                    payment.currency,
                                    service_start_at=target.service_start_at(obj),
                                )
                        except Exception as ledger_exc:
                            logger.error("Sync ledger recording failed for %s: %s", payment.order_id, ledger_exc)
                    target.apply_status(db, obj, PaymentStatus.SUCCEEDED)
                    notice = _notice_for(
                        payment, target, obj, event="paid", instant_confirmed=instant_confirmed
                    )
                    if payment.target_type == TargetType.BOOKING_INQUIRY.value:
                        notice.inquiry_id = str(obj.id)
            elif remote == PaymentStatus.AUTHORIZED:
                if lookup.authorization_token:
                    payment.authorization_token = lookup.authorization_token
                payment.authorized_at = payment.authorized_at or _now()
                payment.hold_expires_at = payment.hold_expires_at or (
                    payment.authorized_at + timedelta(hours=settings.PAYMENT_HOLD_SLA_HOURS)
                )
                if obj is not None and target is not None:
                    notice = _notice_for(payment, target, obj, event="held")

    db.commit()
    db.refresh(payment)
    return {
        "payment": payment,
        "provider_found": True,
        "provider_status": remote.value if remote else lookup.status_code,
        "changed": changed,
        "notice": notice,
        "message": (
            f"Synced with PayHere: status updated to '{payment.status}'."
            if changed
            else f"In sync with PayHere (status: '{payment.status}')."
        ),
    }


def get_payment_receipt_payload(db: Session, payment: Payment) -> dict:
    """Build structured tax-invoice / receipt metadata for a payment."""
    meta = enrich_payment_target_meta(db, payment)
    amount = _two_dp(payment.amount)
    subtotal = amount
    taxes = Decimal("0.00")
    lines: list[dict] = []

    if payment.target_type == TargetType.BOOKING_INQUIRY.value:
        inq = db.get(BookingInquiry, payment.target_id)
        if inq is not None:
            raw_sub = _two_dp(inq.subtotal or 0)
            raw_tot = _two_dp(inq.total or 0)
            if raw_sub > 0 and raw_tot > 0 and raw_sub <= raw_tot:
                ratio = raw_sub / raw_tot
                subtotal = _two_dp(amount * ratio)
                taxes = _two_dp(amount - subtotal)
            for item in (inq.cart_items or []):
                if isinstance(item, dict):
                    lines.append(
                        {
                            "title": str(item.get("title") or "Travel Service"),
                            "travel_date": str(item.get("travel_date") or item.get("travelDate") or "")[:10],
                            "travel_date_end": str(item.get("travel_date_end") or item.get("travelDateEnd") or "")[:10] or None,
                            "travel_count": int(item.get("travel_count") or item.get("travelCount") or 1),
                        }
                    )

    invoice_no = f"INV-{payment.created_at.strftime('%Y%m')}-{str(payment.id)[:8].upper()}"
    return {
        "invoice_number": invoice_no,
        "payment_id": str(payment.id),
        "order_id": payment.order_id,
        "provider": payment.provider,
        "provider_payment_id": payment.provider_payment_id,
        "status": payment.status,
        "booking_reference": meta["booking_reference"],
        "customer_name": meta["customer_name"] or "Guest",
        "customer_email": meta["customer_email"] or "",
        "currency": payment.currency,
        "subtotal": float(subtotal),
        "taxes": float(taxes),
        "total": float(amount),
        "refunded_amount": float(_two_dp(payment.refunded_amount)) if payment.refunded_amount else 0.0,
        "issued_at": (payment.captured_at or payment.created_at).isoformat(),
        "lines": lines,
        "merchant": {
            "name": "Travel Ready Tours (Pvt) Ltd",
            "country": "Sri Lanka",
            "support_email": settings.INQUIRY_EMAIL or settings.EMAIL_FROM or "info@travelreadytours.com",
        },
    }
