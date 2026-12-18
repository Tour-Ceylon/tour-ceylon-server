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
        return datetime.combine(booking.travel_date, t, tzinfo=timezone.utc)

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
        priced = pricing.price_cart(db, inquiry.cart_items)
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
        if reference and settlement.reference.upper() == reference.strip().upper():
            return True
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
            email=self.customer_email(settlement),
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
        return "partner@tourceylon.com"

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
        priced = pricing.price_cart(db, inquiry.cart_items)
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

    # When card holds + Merchant Capture API are enabled, route checkouts through
    # PayHere /pay/authorize (fast & reliable in both Sandbox and Live):
    # - Manual-confirmation bookings (Tour Packages / Transport) stay on 48h hold until approved.
    # - Instant-confirmation bookings (Stays / Safaris / Experiences) & Vendor Commission
    #   Settlements auto-capture immediately on the AUTHORIZED webhook in ~1-2 seconds.
    mode = PaymentMode.HOLD if hold_mode_enabled(provider) else PaymentMode.CHARGE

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
    # 1. SUCCEEDED -> CHARGEDBACK (dispute after capture)
    # 2. FAILED / CANCELLED -> AUTHORIZED / SUCCEEDED (PayHere lets the customer retry
    #    a different card on the same checkout session / order_id after a declined card!).
    allow_retry_recovery = current in (PaymentStatus.FAILED, PaymentStatus.CANCELLED) and new in (
        PaymentStatus.AUTHORIZED,
        PaymentStatus.SUCCEEDED,
    )
    if current in FINAL_STATUSES and not (
        (current == PaymentStatus.SUCCEEDED and new == PaymentStatus.CHARGEDBACK)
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
    if (
        new == PaymentStatus.SUCCEEDED
        and payment.target_type == TargetType.BOOKING_INQUIRY.value
        and obj is not None
    ):
        if obj.status == InquiryStatus.CANCELLED:
            # Race condition guard: booking was cancelled (by customer or expiry sweeper) before webhook arrived.
            # Do NOT resurrect cancelled inventory; record the payment and log for automatic/manual refund.
            logger.warning(
                "Payment %s SUCCEEDED for already-CANCELLED inquiry %s; keeping cancelled to prevent overbooking.",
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
        current == PaymentStatus.SUCCEEDED
        and new == PaymentStatus.CHARGEDBACK
        and payment.target_type == TargetType.BOOKING_INQUIRY.value
        and obj is not None
    ):
        try:
            from app.services import vendor_finance_service

            with db.begin_nested():
                vendor_finance_service.record_online_booking_refund(
                    db, obj, _two_dp(payment.amount), payment.currency
                )
        except Exception as ledger_exc:
            logger.error("Could not record vendor chargeback reversal for %s: %s", payment.order_id, ledger_exc)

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


def calculate_cancellation_refund(
    amount: Decimal,
    service_start_at: Optional[datetime],
    now: Optional[datetime] = None,
    *,
    full_refund: bool = False,
) -> tuple[Decimal, str]:
    """Booking.com-style cancellation refund rule:
    - Vendor/admin rejection (full_refund=True): 100% refund.
    - Guest cancels >= 24h before check-in / travel start: 100% refund.
    - Guest cancels < 24h before check-in / travel start: 50% partial refund.
    """
    full = _two_dp(amount)
    if full_refund or service_start_at is None:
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
) -> Optional[ReleaseNotice]:
    """Handle cancellation/rejection money reversal for a booking:
    - If still held (`authorized`): void the hold (100% free, 0 charged).
    - If already captured (`succeeded`): refund 100% (>= 24h or vendor rejected) or 50% (< 24h).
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

    try:
        provider = get_provider()
    except PaymentProviderError as exc:
        logger.error("Cannot refund %s: %s", payment.order_id, exc)
        return None

    start_at = target.service_start_at(obj) if hasattr(target, "service_start_at") else None
    refund_amount, policy_tag = calculate_cancellation_refund(
        _two_dp(payment.amount),
        start_at,
        now=now,
        full_refund=full_refund or reason == VoidReason.REJECTED,
    )
    is_full = refund_amount >= _two_dp(payment.amount)
    description = (
        f"Booking {target.reference(obj)} cancelled (100% refund)"
        if is_full
        else f"Booking {target.reference(obj)} late cancellation (<24h, 50% refund)"
    )

    try:
        provider.refund(payment.provider_payment_id, refund_amount, reason=description)
    except (PaymentProviderError, NotImplementedError) as exc:
        logger.error("Refund failed for %s: %s", payment.order_id, exc)
        return None

    payment.status = PaymentStatus.REFUNDED.value if is_full else PaymentStatus.PARTIALLY_REFUNDED.value
    payment.refunded_amount = refund_amount
    payment.refunded_at = _now()
    payment.refund_reason = policy_tag
    if is_full:
        target.apply_status(db, obj, PaymentStatus.REFUNDED)
    else:
        target.apply_status(db, obj, PaymentStatus.PARTIALLY_REFUNDED)
    if payment.target_type == TargetType.BOOKING_INQUIRY.value and obj is not None:
        try:
            from app.services import vendor_finance_service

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


def _redact(raw: dict) -> dict:
    """Keep the audit payload useful but drop anything signature-like we don't need."""
    return {k: v for k, v in raw.items() if k.lower() not in {"merchant_secret", "secret"}}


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
    if user is not None and getattr(obj, "user_id", None) is not None and obj.user_id == user.id:
        return True
    return bool(email) and email.strip().lower() == (target.customer_email(obj) or "").strip().lower()
