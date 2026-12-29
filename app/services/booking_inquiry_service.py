from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
import re
from typing import Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

SRI_LANKA_TZ = timezone(timedelta(hours=5, minutes=30))
_WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_SLOT_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})(?:\s*(AM|PM))?", re.IGNORECASE)


def _now_colombo() -> datetime:
    return datetime.now(SRI_LANKA_TZ)


def _parse_slot_start_time(slot: str | None, fallback_time: dt_time | None = None) -> dt_time:
    if isinstance(slot, str) and slot.strip():
        m = _SLOT_TIME_RE.search(slot)
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2))
            ampm = (m.group(3) or "").upper()
            if ampm == "PM" and hour < 12:
                hour += 12
            elif ampm == "AM" and hour == 12:
                hour = 0
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return dt_time(hour, minute)
        low = slot.lower()
        if "morning" in low:
            return dt_time(6, 0)
        if "afternoon" in low or "evening" in low:
            return dt_time(14, 0)
    if isinstance(fallback_time, dt_time):
        return fallback_time
    return dt_time(8, 0)


def _extract_item_service_date(item) -> Optional[date]:
    raw = (
        getattr(item, "travel_date", None)
        if not isinstance(item, dict)
        else (item.get("travel_date") or item.get("travelDate") or item.get("travel_date_raw"))
    )
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and raw.strip():
        val = raw.strip()
        if " to " in val:
            val = val.split(" to ")[0].strip()
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                return datetime.strptime(val[:10], "%Y-%m-%d").date()
            except ValueError:
                return None
    return None


def _block_matches_slot(block_slot: str | None, requested_slot: str | None) -> bool:
    if not block_slot or not str(block_slot).strip():
        return True
    if not requested_slot or not str(requested_slot).strip():
        return False
    return str(block_slot).strip().lower() == str(requested_slot).strip().lower()

from app.core.logging import logger
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import InquiryStatus, PaymentMethod
from app.repositories.booking_inquiry_repo import BookingInquiryRepository
from app.schemas.booking_inquiry_schema import (
    BookingInquiryCreate,
    BookingInquiryResponse, 
    BookingInquiryDetailed,
    BookingInquiryListResponse,
    BookingInquirySearchParams,
    BookingInquiryUpdate,
    BookingInquiryPublicView,
    CartItemSchema,
    PublicCartLine,
    QuoteRequestCreate,
)
from app.services.inquiry_totals import compute_totals

# FEAT-1: the inquiry lifecycle. `cancelled` is final; `converted_to_booking` can only be cancelled.
#
# What "converted_to_booking" creates: a parent Booking (reference = the inquiry
# reference) with one BookingItem per cart line, capacity reserved in the
# availability calendar, a StayBooking with allocated room units for stays, and
# `inquiry.booking_id` pointing at that Booking. A transfer line already has its
# TransportBooking from the moment the inquiry is created.
ALLOWED_INQUIRY_TRANSITIONS: dict[InquiryStatus, set[InquiryStatus]] = {
    InquiryStatus.PENDING_CONTACT: {
        InquiryStatus.CONTACTED, InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING, InquiryStatus.CANCELLED,
    },
    InquiryStatus.CONTACTED: {InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING, InquiryStatus.CANCELLED},
    InquiryStatus.QUOTED: {InquiryStatus.CONVERTED_TO_BOOKING, InquiryStatus.CANCELLED},
    InquiryStatus.CONVERTED_TO_BOOKING: {InquiryStatus.CANCELLED},
    InquiryStatus.CANCELLED: set(),
}
# A guest may cancel on their own before or after confirmation (triggers 0% hold-void or 24h/50% refund policy).
CUSTOMER_CANCELLABLE = {
    InquiryStatus.PENDING_CONTACT,
    InquiryStatus.CONTACTED,
    InquiryStatus.QUOTED,
    InquiryStatus.CONVERTED_TO_BOOKING,
}


class BookingInquiryService:
    """Service class for booking inquiry business logic"""

    def __init__(self, db: Session):
        self.db = db
        self.repository = BookingInquiryRepository(db)
        self.last_provisioned_transports = []

    def create_inquiry(self, inquiry_data: BookingInquiryCreate) -> BookingInquiryResponse:
        """
        Create a new booking inquiry and trigger email notification
        """
        try:
            # Validate cart items pricing consistency
            self._validate_pricing(inquiry_data)

            # FLOW-3: totals come from the cart, never from the browser.
            totals = compute_totals(inquiry_data.cart_items, inquiry_data.currency.value, db=self.db)
            inquiry_data.subtotal = totals.subtotal
            inquiry_data.total = totals.total
            inquiry_data.currency = totals.currency
            
            # Create the inquiry
            db_inquiry = self.repository.create(inquiry_data)

            # OTA standard (Booking.com / Agoda): Pay-at-Property Stays/Safaris/Experiences with
            # real-time calendar inventory are confirmed immediately upon checkout (no manual wait).
            from app.payments import pricing as payment_pricing

            is_instant_pay_at_property = (
                db_inquiry.payment_method == PaymentMethod.PAY_AT_PROPERTY
                and payment_pricing.is_instant_confirmation_cart(self.db, db_inquiry.cart_items)
            )
            if is_instant_pay_at_property:
                db_inquiry.status = InquiryStatus.CONVERTED_TO_BOOKING
                self.db.add(db_inquiry)
                self.db.flush()

            # Immediately reserve/provision room units or Safari/Experience capacity
            try:
                self._auto_provision_stay_bookings(db_inquiry, confirm=is_instant_pay_at_property)
                if is_instant_pay_at_property:
                    from app.services.ota_lifecycle_service import create_bell_notification_safe
                    create_bell_notification_safe(self.db, db_inquiry, "converted_to_booking")
                    self.db.commit()
                    self.db.refresh(db_inquiry)
            except HTTPException:
                # Overbooking / sold-out race condition: cancel the inquiry and surface 409 immediately
                try:
                    db_inquiry.status = InquiryStatus.CANCELLED
                    self.db.add(db_inquiry)
                    self.db.commit()
                except Exception:
                    self.db.rollback()
                raise
            except Exception as auto_ex:
                logger.error(f"Error auto-provisioning stay booking on inquiry creation: {auto_ex}")
            
            logger.info(
                f"Created booking inquiry {db_inquiry.reference} "
                f"({'Instant Confirmed - Pay at Property' if is_instant_pay_at_property else 'Pending Payment / Review'})"
            )

            # Auto-provision a TransportBooking if cart contains a transfer item
            try:
                self._auto_provision_transport_booking(db_inquiry, inquiry_data)
            except Exception as tp_ex:
                logger.error(f"Auto-provision transport booking failed for {db_inquiry.reference}: {tp_ex}")
            
            # Convert to response schema
            return BookingInquiryResponse(
                id=db_inquiry.id,
                reference=db_inquiry.reference,
                status=db_inquiry.status,
                created_at=db_inquiry.created_at,
                subtotal=totals.subtotal,
                taxes=totals.taxes,
                total=totals.total,
                currency=totals.currency,
                payment_method=db_inquiry.payment_method,
            )
            
        except Exception as e:
            logger.error(f"Error creating booking inquiry: {str(e)}")
            raise

    def get_inquiry_by_id(self, inquiry_id: UUID) -> Optional[BookingInquiryDetailed]:
        """Get booking inquiry by ID"""
        try:
            db_inquiry = self.repository.get_by_id(inquiry_id)
            if not db_inquiry:
                return None
                
            return self._convert_to_detailed_response(db_inquiry)
            
        except Exception as e:
            logger.error(f"Error retrieving inquiry {inquiry_id}: {str(e)}")
            raise

    def get_inquiry_by_reference(self, reference: str) -> Optional[BookingInquiryDetailed]:
        """Get booking inquiry by reference"""
        try:
            db_inquiry = self.repository.get_by_reference(reference)
            if not db_inquiry:
                return None
                
            return self._convert_to_detailed_response(db_inquiry)
            
        except Exception as e:
            logger.error(f"Error retrieving inquiry by reference {reference}: {str(e)}")
            raise

    def get_inquiries_by_email(self, email: str) -> list[BookingInquiryDetailed]:
        """Get all inquiries for a specific email"""
        try:
            db_inquiries = self.repository.get_by_email(email)
            return self._convert_many_to_detailed_responses(db_inquiries)
            
        except Exception as e:
            logger.error(f"Error retrieving inquiries by email: {str(e)}")
            raise

    def search_inquiries(self, search_params: BookingInquirySearchParams) -> BookingInquiryListResponse:
        """Search inquiries with pagination"""
        try:
            inquiries, total_count = self.repository.search(search_params)
            
            inquiry_responses = self._convert_many_to_detailed_responses(inquiries)
            
            total_pages = (total_count + search_params.per_page - 1) // search_params.per_page
            
            return BookingInquiryListResponse(
                inquiries=inquiry_responses,
                total=total_count,
                page=search_params.page,
                per_page=search_params.per_page,
                total_pages=total_pages
            )
            
        except Exception as e:
            logger.error(f"Error searching inquiries: {str(e)}")
            raise

    def update_inquiry(self, inquiry_id: UUID, inquiry_data: BookingInquiryUpdate) -> Optional[BookingInquiryDetailed]:
        """Update a booking inquiry"""
        try:
            new_status = inquiry_data.status
            if new_status is not None:
                # Status changes must go through the lifecycle rules (and notify the guest).
                existing = self.repository.get_by_id(inquiry_id)
                if not existing:
                    return None
                self.transition_status(existing, new_status)
                inquiry_data = inquiry_data.model_copy(update={"status": None})
                inquiry_data.model_fields_set.discard("status")
            db_inquiry = self.repository.update(inquiry_id, inquiry_data)
            if not db_inquiry:
                return None
                
            logger.info(f"Updated booking inquiry {db_inquiry.reference}")
            return self._convert_to_detailed_response(db_inquiry)
            
        except Exception as e:
            logger.error(f"Error updating inquiry {inquiry_id}: {str(e)}")
            raise

    def transition_status(
        self, db_inquiry: BookingInquiry, new_status: InquiryStatus, *, by_customer: bool = False
    ) -> BookingInquiry:
        """Move an inquiry to `new_status`: validate, provision/release, and create the in-app notification.

        The only place an inquiry status changes (admin and vendor endpoints and the
        customer cancel all come through here). Raises 409 for an invalid move.
        """
        current = db_inquiry.status
        if new_status == current:
            return db_inquiry
        if new_status not in ALLOWED_INQUIRY_TRANSITIONS.get(current, set()):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot change an inquiry from '{current.value}' to '{new_status.value}'.",
            )

        # Card hold: accepting charges the held card first, so a card that cannot be charged blocks the acceptance.
        approving = new_status in (InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING) and current not in (
            InquiryStatus.QUOTED,
            InquiryStatus.CONVERTED_TO_BOOKING,
        )
        if approving:
            from app.payments import notifications as payment_notifications
            from app.payments import service as payment_service
            from app.payments.constants import TargetType
            from app.payments.errors import PaymentError

            try:
                paid_notice = payment_service.capture_for_target(
                    self.db, TargetType.BOOKING_INQUIRY.value, db_inquiry.id
                )
            except PaymentError as exc:
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=exc.detail)
        else:
            paid_notice = None

        db_inquiry.status = new_status
        self.db.commit()
        self.db.refresh(db_inquiry)
        logger.info(f"Inquiry {db_inquiry.reference}: {current.value} -> {new_status.value}")

        if new_status in (InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING):
            try:
                self._auto_provision_stay_bookings(db_inquiry, confirm=True)
                self.db.refresh(db_inquiry)
            except Exception as auto_ex:
                logger.error(f"Error provisioning booking for {db_inquiry.reference}: {auto_ex}")
            if paid_notice is not None:
                try:
                    # The stay's booking exists only now, so record the captured payment on it.
                    payment_service.reapply_paid_status(self.db, TargetType.BOOKING_INQUIRY.value, db_inquiry.id)
                except Exception as pay_ex:
                    logger.error(f"Could not record payment on booking for {db_inquiry.reference}: {pay_ex}")
                payment_notifications.send_paid_notice(paid_notice)
        elif new_status == InquiryStatus.CANCELLED:
            # Attempt payment refund/void BEFORE committing cancellation if a live refund fails?
            # Note: db_inquiry.status is already set to CANCELLED above; propagate gateway refund errors
            # clearly when a live payment refund fails, and log an internal alert note.
            try:
                self._release_stay_bookings(db_inquiry)
            except Exception as rel_ex:
                self.db.rollback()
                logger.error(f"Error releasing bookings for {db_inquiry.reference}: {rel_ex}")
            self._release_card_hold(db_inquiry, rejected=not by_customer)

        # NOTIF-1: the customer's in-app notification for this change.
        self._notify_status(db_inquiry, new_status)
        if db_inquiry.status != new_status:  # provisioning moved a quote straight to a booking
            self._notify_status(db_inquiry, db_inquiry.status)
        return db_inquiry

    def _release_card_hold(self, db_inquiry: BookingInquiry, *, rejected: bool = True) -> None:
        """Void a held card (100% free) or refund a captured payment per per-listing cancellation policy."""
        from app.payments import notifications as payment_notifications
        from app.payments import service as payment_service
        from app.payments.constants import TargetType, VoidReason
        from app.payments.errors import PaymentError

        reason = VoidReason.REJECTED if rejected else VoidReason.CANCELLED
        try:
            notice = payment_service.refund_for_target(
                self.db,
                TargetType.BOOKING_INQUIRY.value,
                db_inquiry.id,
                reason=reason,
                full_refund=rejected,
                raise_on_failure=True,
            )
            if notice is not None:
                payment_notifications.send_release_notice(notice)
        except PaymentError as pay_err:
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            alert = f"[REFUND FAILED on {stamp}: {pay_err.detail} — manual Admin refund required in /payments]"
            db_inquiry.internal_notes = f"{(db_inquiry.internal_notes or '').strip()}\n{alert}".strip()
            self.db.add(db_inquiry)
            self.db.commit()
            logger.error(f"Refund failed for {db_inquiry.reference}: {pay_err.detail}")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Booking was cancelled, but the automatic card refund failed ({pay_err.detail}). Please retry the refund from Admin → Payments.",
            )
        except Exception as pay_ex:
            self.db.rollback()
            logger.error(f"Could not release/refund payment for {db_inquiry.reference}: {pay_ex}")

    def _notify_status(self, db_inquiry: BookingInquiry, status_value: InquiryStatus) -> None:
        try:
            from app.services.notification_service import NotificationService

            NotificationService(self.db).create_booking_status_notification(db_inquiry, status_value.value)
        except Exception as notif_ex:  # never let a notification problem break a status change
            self.db.rollback()
            logger.error(f"Could not create notification for {db_inquiry.reference}: {notif_ex}")

    def update_inquiry_status(self, inquiry_id: UUID, status: InquiryStatus) -> Optional[BookingInquiryDetailed]:
        """Update inquiry status"""
        db_inquiry = self.repository.get_by_id(inquiry_id)
        if not db_inquiry:
            return None
        self.transition_status(db_inquiry, status)
        return self._convert_to_detailed_response(db_inquiry)

    # ---- Customer-facing (FLOW-2, FLOW-6, FLOW-7) ----

    @staticmethod
    def is_unpaid_online_checkout(inquiry: BookingInquiry, payment_status: Optional[str]) -> bool:
        """Booking.com/Agoda standard: an online checkout whose card payment was never completed
        (guest closed PayHere or card failed) is an internal temporary lock, not a real booking.
        """
        if inquiry.payment_method != PaymentMethod.ONLINE:
            return False
        if inquiry.status != InquiryStatus.PENDING_CONTACT:
            return False
        pay = (payment_status or "").strip().lower()
        return pay not in {"succeeded", "authorized"}

    def list_inquiries_for_email(self, email: str) -> list[BookingInquiryDetailed]:
        inquiries = self.repository.get_by_email(email)
        if not inquiries:
            return []
        pay_map = self.latest_payment_statuses([i.id for i in inquiries])
        visible = [
            i for i in inquiries
            if not self.is_unpaid_online_checkout(i, pay_map.get(i.id))
        ]
        return [self._convert_to_detailed_response(i) for i in visible]

    def get_public_view(self, reference: str) -> Optional[BookingInquiryPublicView]:
        db_inquiry = self.repository.get_by_reference(reference)
        if not db_inquiry:
            return None
        lines = []
        for raw in db_inquiry.cart_items or []:
            item = dict(raw)
            raw_passengers = item.get("passengers")
            passengers_val = None
            if raw_passengers is not None:
                try:
                    passengers_val = int(raw_passengers)
                except (ValueError, TypeError):
                    passengers_val = None
            lines.append(PublicCartLine(
                listingId=str(item.get("listing_id") or item.get("listingId") or ""),
                title=str(item.get("title") or "Booking"),
                travelDate=item.get("travel_date_raw") or item.get("travel_date") or item.get("travelDate"),
                travelDateEnd=item.get("travel_date_end") or item.get("travelDateEnd"),
                travelCount=int(item.get("travel_count") or item.get("travelCount") or 1),
                price=Decimal(str(item.get("price") or 0)),
                baseCurrency=str(item.get("base_currency") or item.get("baseCurrency") or "USD"),
                selectedRooms=item.get("selected_rooms") or item.get("selectedRooms"),
                bookingUnit=item.get("booking_unit") or item.get("bookingUnit"),
                variantId=str(item.get("variant_id") or item.get("variantId")) if (item.get("variant_id") or item.get("variantId")) else None,
                variantName=item.get("variant_name") or item.get("variantName"),
                passengers=passengers_val,
                hotelTierId=str(item.get("hotel_tier_id") or item.get("hotelTierId")) if (item.get("hotel_tier_id") or item.get("hotelTierId")) else None,
                hotelTierName=item.get("hotel_tier_name") or item.get("hotelTierName"),
                selectedTimeSlot=item.get("selected_time_slot") or item.get("selectedTimeSlot") or item.get("time_slot"),
                selectedAddOns=item.get("selected_add_ons") or item.get("selectedAddOns"),
                adultCount=item.get("adult_count") if item.get("adult_count") is not None else item.get("adultCount"),
                childCount=item.get("child_count") if item.get("child_count") is not None else item.get("childCount"),
                ratePlan=item.get("rate_plan") or item.get("ratePlan"),
                roomAllocation=item.get("room_allocation") or item.get("roomAllocation"),
                jeepCount=item.get("jeep_count") if item.get("jeep_count") is not None else item.get("jeepCount"),
            ))
        subtotal = Decimal(str(db_inquiry.subtotal))
        total = Decimal(str(db_inquiry.total))
        return BookingInquiryPublicView(
            id=db_inquiry.id,
            reference=db_inquiry.reference,
            status=db_inquiry.status,
            created_at=db_inquiry.created_at,
            firstName=db_inquiry.first_name,
            numberOfTravelers=db_inquiry.number_of_travelers,
            cartItems=lines,
            subtotal=subtotal,
            taxes=total - subtotal,
            total=total,
            currency=db_inquiry.currency,
            paymentMethod=db_inquiry.payment_method,
            payment_status=(
                _preloaded_payment_statuses.get(db_inquiry.id)
                if _preloaded_payment_statuses is not None
                else self._latest_payment_status(db_inquiry.id)
            ),
        )

    def cancel_for_customer(self, reference: str, email: str) -> Optional[BookingInquiryPublicView]:
        """Cancel on behalf of the guest who made it. Returns None when reference and email don't match."""
        # Lock the inquiry row so a concurrent PayHere webhook cannot confirm while cancelling.
        db_inquiry = (
            self.db.query(BookingInquiry)
            .filter(BookingInquiry.reference == reference)
            .with_for_update()
            .first()
        )
        if not db_inquiry or (db_inquiry.email or "").strip().lower() != (email or "").strip().lower():
            return None
        if db_inquiry.status not in CUSTOMER_CANCELLABLE and db_inquiry.status != InquiryStatus.CANCELLED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This request is already confirmed. Please contact support to change or cancel it.",
            )
        was_already_cancelled = db_inquiry.status == InquiryStatus.CANCELLED
        self.transition_status(db_inquiry, InquiryStatus.CANCELLED, by_customer=True)
        if not was_already_cancelled:
            try:
                from app.services.ota_lifecycle_service import dispatch_booking_cancelled_emails
                dispatch_booking_cancelled_emails(self.db, db_inquiry, cancelled_by="customer")
            except Exception as exc:
                logger.warning("Failed to dispatch cancellation emails for %s: %s", db_inquiry.reference, exc)
        return self.get_public_view(reference)

    def create_quote_request(self, data: QuoteRequestCreate) -> BookingInquiryResponse:
        """FLOW-4: a custom-quote request. Stored as an inquiry with an unpriced line; no cart, no payment."""
        from app.models.enum import CurrencyCode

        when = data.preferred_date or datetime.now(timezone.utc)
        line = {
            "listing_id": data.listing_id,
            "title": data.listing_title,
            "travel_date": when.isoformat(),
            "travel_count": data.number_of_travelers,
            "price": 0,
            "base_currency": data.currency.value,
            "kind": "quote_request",
        }
        note = "[Custom quote request]" + (f" {data.message.strip()}" if data.message and data.message.strip() else "")
        db_inquiry = BookingInquiry(
            reference=self.repository.generate_inquiry_reference(prefix="QUO"),
            first_name=data.first_name,
            last_name=data.last_name,
            email=data.email,
            phone=data.phone,
            nationality=data.nationality or "",
            number_of_travelers=data.number_of_travelers,
            special_requests=note[:1000],
            subtotal=Decimal("0"),
            total=Decimal("0"),
            currency=CurrencyCode(data.currency.value),
            payment_method=None,
            status=InquiryStatus.PENDING_CONTACT,
            cart_items=[line],
        )
        self.db.add(db_inquiry)
        self.db.commit()
        self.db.refresh(db_inquiry)
        logger.info(f"Created quote request {db_inquiry.reference}")
        return BookingInquiryResponse(
            id=db_inquiry.id,
            reference=db_inquiry.reference,
            status=db_inquiry.status,
            created_at=db_inquiry.created_at,
            subtotal=Decimal("0"),
            taxes=Decimal("0"),
            total=Decimal("0"),
            currency=db_inquiry.currency,
        )

    def delete_inquiry(self, inquiry_id: UUID) -> bool:
        """Delete a booking inquiry"""
        try:
            success = self.repository.delete(inquiry_id)
            if success:
                logger.info(f"Deleted booking inquiry {inquiry_id}")
            return success
            
        except Exception as e:
            logger.error(f"Error deleting inquiry {inquiry_id}: {str(e)}")
            raise

    def get_inquiries_by_status(self, status: InquiryStatus) -> list[BookingInquiryDetailed]:
        """Get all inquiries with specific status"""
        try:
            db_inquiries = self.repository.get_by_status(status)
            return [self._convert_to_detailed_response(inquiry) for inquiry in db_inquiries]
            
        except Exception as e:
            logger.error(f"Error retrieving inquiries by status {status}: {str(e)}")
            raise

    def get_inquiry_statistics(self) -> dict:
        """Get inquiry statistics"""
        try:
            status_counts = self.repository.count_by_status()
            total_count = self.repository.count_total()
            
            return {
                "total_inquiries": total_count,
                "by_status": status_counts,
                "recent_inquiries": len(self.repository.get_recent_inquiries(10))
            }
            
        except Exception as e:
            logger.error(f"Error retrieving inquiry statistics: {str(e)}")
            raise

    def _validate_pricing(self, inquiry_data: BookingInquiryCreate) -> None:
        """Validate payment policy and authoritative DB pricing for catalog cart items (SRV-PRC-02)."""
        from app.models.listing import Listing
        from app.models.stay import StayProperty
        from app.payments import pricing as payment_pricing
        from app.payments.errors import PaymentError

        is_pay_at_property = inquiry_data.payment_method == PaymentMethod.PAY_AT_PROPERTY

        for item in inquiry_data.cart_items:
            raw_lid = str(getattr(item, "listing_id", "") or "")
            # Skip custom quote requests and non-catalog transfer lines
            if getattr(item, "kind", None) == "quote_request" or raw_lid.lower().startswith("transfer-"):
                continue

            listing = None
            prop = None
            try:
                lid_uuid = UUID(raw_lid)
                listing = self.db.query(Listing).filter(Listing.id == lid_uuid).first()
                prop = (
                    self.db.query(StayProperty)
                    .filter((StayProperty.id == lid_uuid) | (StayProperty.listing_id == lid_uuid))
                    .first()
                )
                if listing is None and prop is not None and prop.listing_id:
                    listing = self.db.query(Listing).filter(Listing.id == prop.listing_id).first()
            except (ValueError, TypeError):
                pass

            # Enforce StayProperty.payment_policy (both full_online_payment and online_only)
            if is_pay_at_property and prop is not None:
                policy = (getattr(prop, "payment_policy", None) or "").strip().lower()
                if policy in ("full_online_payment", "online_only"):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"'{prop.name or item.title}' requires full online payment and "
                            "does not accept Pay at Property."
                        ),
                    )

            # Past-date guard for real catalog stays / tours / safaris / experiences
            if listing is not None or prop is not None:
                service_date = _extract_item_service_date(item)
                now_sl = _now_colombo()
                if service_date is not None and service_date < now_sl.date():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Travel or check-in date ({service_date.isoformat()}) cannot be in the past.",
                    )

            if listing is None:
                continue

            ltype_str = str(getattr(listing.listing_type, "value", listing.listing_type) or "").lower()

            # Tour Packages require online payment only
            if is_pay_at_property and ltype_str in ("tour", "package"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Tour packages require online payment.",
                )

            # Load detail extra_details safely for Safari / Experience / Tour policy & schedule checks
            detail_obj = None
            extra_details: dict = {}
            if ltype_str in ("tour", "safari", "experience", "activity"):
                try:
                    with self.db.begin_nested():
                        if ltype_str == "tour":
                            detail_obj = getattr(listing, "tour_detail", None)
                        elif ltype_str == "safari":
                            detail_obj = getattr(listing, "safari_detail", None)
                        else:
                            detail_obj = getattr(listing, "activity_detail", None)
                    raw_extra = getattr(detail_obj, "extra_details", None) if detail_obj is not None else None
                    if isinstance(raw_extra, dict):
                        extra_details = raw_extra
                except OperationalError:
                    detail_obj = None
                    extra_details = {}

            # Enforce Safari / Experience online-only paymentPolicy
            if is_pay_at_property and ltype_str in ("safari", "experience", "activity"):
                ext_policy = str(extra_details.get("paymentPolicy") or extra_details.get("payment_policy") or "").strip().lower()
                if ext_policy in ("full_online_payment", "online_only"):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"'{listing.title or item.title}' requires online payment and "
                            "does not accept Pay at Property."
                        ),
                    )

            # Enforce operatingDays and bookingCutoffHours for Tour / Safari / Experience
            if ltype_str in ("tour", "safari", "experience", "activity") and extra_details:
                service_date = _extract_item_service_date(item)
                if service_date is not None:
                    op_days = extra_details.get("operatingDays")
                    if isinstance(op_days, list) and len(op_days) > 0:
                        allowed = {str(d).strip().lower()[:3] for d in op_days if str(d).strip()}
                        day_key = _WEEKDAY_KEYS[service_date.weekday()]
                        if allowed and day_key not in allowed:
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail=(
                                    f"'{listing.title or item.title}' does not operate on "
                                    f"{service_date.strftime('%A')}s. Please choose another date."
                                ),
                            )

                    raw_cutoff = extra_details.get("bookingCutoffHours")
                    if raw_cutoff is not None and not isinstance(raw_cutoff, bool):
                        try:
                            cutoff_hours = float(raw_cutoff)
                        except (ValueError, TypeError):
                            cutoff_hours = 0.0
                        if cutoff_hours > 0:
                            now_sl = _now_colombo()
                            slot_val = getattr(item, "selected_time_slot", None)
                            start_t = _parse_slot_start_time(slot_val, getattr(detail_obj, "start_time", None))
                            service_start_sl = datetime.combine(service_date, start_t, tzinfo=SRI_LANKA_TZ)
                            if (service_start_sl - now_sl) < timedelta(hours=cutoff_hours):
                                raise HTTPException(
                                    status_code=status.HTTP_400_BAD_REQUEST,
                                    detail=(
                                        f"Bookings for '{listing.title or item.title}' require at least "
                                        f"{int(cutoff_hours)} hours advance notice."
                                    ),
                                )

            # If the listing is inactive, reject
            if hasattr(listing, "is_active") and not listing.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Listing '{item.title}' is currently unavailable.",
                )

            if item.price <= Decimal("0"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid price for listing '{item.title}'.",
                )

            # Recompute authoritative line price from DB using app/payments/pricing.py helpers
            item_dict = item.model_dump() if hasattr(item, "model_dump") else dict(item)
            currency = str(getattr(item.base_currency, "value", item.base_currency) or "").upper()
            if not currency:
                currency = str(getattr(listing.base_currency, "value", listing.base_currency) or "LKR").upper()

            verified = False
            try:
                if item_dict.get("selected_rooms") or item_dict.get("selectedRooms"):
                    nights = payment_pricing.nights_between(
                        item_dict.get("travel_date") or item_dict.get("travelDate"),
                        item_dict.get("travel_date_end") or item_dict.get("travelDateEnd"),
                    )
                    payment_pricing._price_stay(self.db, listing, item_dict, currency, nights)
                    verified = True
                else:
                    payment_pricing._price_variant_listing(listing, item_dict, currency)
                    verified = True
            except PaymentError as exc:
                if exc.detail != payment_pricing.UNVERIFIABLE:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=exc.detail,
                    )

            # Verify selected add-ons if attached
            if item_dict.get("selected_add_ons") or item_dict.get("selectedAddOns"):
                try:
                    payment_pricing._price_selected_addons(self.db, listing.id, item_dict, currency)
                except PaymentError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=exc.detail,
                    )

            # Fallback for listings without variants/room_types configured: enforce exact/min from_price
            if not verified:
                min_price = Decimal("0")
                from_p = getattr(listing, "from_price", None)
                if isinstance(from_p, dict):
                    min_price = Decimal(str(from_p.get("amount") or 0))
                elif isinstance(from_p, (int, float, Decimal)):
                    min_price = Decimal(str(from_p))
                if min_price > Decimal("0") and item.price < (min_price - Decimal("0.01")):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=payment_pricing.PRICE_CHANGED,
                    )


    def latest_payment_statuses(self, inquiry_ids: list, *, inquiries: Optional[list] = None) -> dict:
        """Newest payment status per inquiry id (online Payment, linked Booking, or on-site ledger)."""
        if not inquiry_ids:
            return {}
        statuses: dict = {}
        try:
            from app.payments.models import Payment

            rows = (
                self.db.query(Payment.target_id, Payment.status)
                .filter(Payment.target_type == "booking_inquiry", Payment.target_id.in_(inquiry_ids))
                .order_by(Payment.created_at.asc())
                .all()
            )
            statuses = {target_id: payment_status for target_id, payment_status in rows}  # later rows win
        except Exception as exc:
            self.db.rollback()
            logger.warning("Could not read payment statuses for inquiries: %s", exc)

        remaining_ids = [iid for iid in inquiry_ids if statuses.get(iid) != "succeeded"]
        if remaining_ids and inquiries is not None:
            linked_remaining = [
                inq.id for inq in inquiries
                if inq.id in remaining_ids and getattr(inq, "booking_id", None) is not None
            ]
        else:
            linked_remaining = remaining_ids

        if linked_remaining:
            try:
                from app.models.booking import Booking
                from app.models.enum import PaymentTransactionStatus

                paid_booking_rows = (
                    self.db.query(BookingInquiry.id)
                    .join(Booking, BookingInquiry.booking_id == Booking.id)
                    .filter(
                        BookingInquiry.id.in_(linked_remaining),
                        Booking.payment_status == PaymentTransactionStatus.SUCCEEDED,
                    )
                    .all()
                )
                for (iid,) in paid_booking_rows:
                    statuses[iid] = "succeeded"
            except Exception as exc:
                self.db.rollback()
                logger.debug("Could not read linked booking payment statuses: %s", exc)

        remaining_ids = [iid for iid in inquiry_ids if statuses.get(iid) != "succeeded"]
        if remaining_ids:
            try:
                from app.models.vendor_finance import VendorLedgerEntry

                onsite_rows = (
                    self.db.query(VendorLedgerEntry.source_id)
                    .filter(
                        VendorLedgerEntry.source_type == "booking_inquiry",
                        VendorLedgerEntry.source_id.in_(remaining_ids),
                        VendorLedgerEntry.entry_type == "onsite_commission_due",
                    )
                    .all()
                )
                for (iid,) in onsite_rows:
                    statuses[iid] = "succeeded"
            except Exception as exc:
                self.db.rollback()
                logger.debug("Could not read onsite ledger payment statuses: %s", exc)

        return statuses

    def _latest_payment_status(self, inquiry_id: UUID) -> str | None:
        """Status of the newest payment for this inquiry (online Payment, linked Booking, or on-site ledger)."""
        latest: str | None = None
        try:
            from app.payments.models import Payment

            with self.db.begin_nested():
                row = (
                    self.db.query(Payment.status)
                    .filter(Payment.target_type == "booking_inquiry", Payment.target_id == inquiry_id)
                    .order_by(Payment.created_at.desc())
                    .first()
                )
            if row:
                latest = row[0]
        except Exception as exc:
            logger.warning("Could not read payment status for inquiry %s: %s", inquiry_id, exc)

        if latest == "succeeded":
            return latest

        try:
            from app.models.booking import Booking
            from app.models.enum import PaymentTransactionStatus

            with self.db.begin_nested():
                paid_row = (
                    self.db.query(BookingInquiry.id)
                    .join(Booking, BookingInquiry.booking_id == Booking.id)
                    .filter(
                        BookingInquiry.id == inquiry_id,
                        Booking.payment_status == PaymentTransactionStatus.SUCCEEDED,
                    )
                    .first()
                )
            if paid_row is not None:
                return "succeeded"
        except Exception as exc:
            logger.debug("Could not read linked booking payment status for %s: %s", inquiry_id, exc)

        try:
            from app.models.vendor_finance import VendorLedgerEntry

            with self.db.begin_nested():
                onsite_row = (
                    self.db.query(VendorLedgerEntry.id)
                    .filter(
                        VendorLedgerEntry.source_type == "booking_inquiry",
                        VendorLedgerEntry.source_id == inquiry_id,
                        VendorLedgerEntry.entry_type == "onsite_commission_due",
                    )
                    .first()
                )
            if onsite_row is not None:
                return "succeeded"
        except Exception as exc:
            logger.debug("Could not read onsite ledger payment status for %s: %s", inquiry_id, exc)

        return latest

    def _convert_many_to_detailed_responses(
        self, db_inquiries: list[BookingInquiry]
    ) -> list[BookingInquiryDetailed]:
        """Batch-preload listings, stay properties, vendors, and payment statuses so
        list/search endpoints execute ~6 SQL queries total instead of N*10 queries."""
        if not db_inquiries:
            return []

        from uuid import UUID
        from app.models.listing import Listing
        from app.models.stay import StayProperty
        from app.models.user import User

        all_lids: set[UUID] = set()
        for inq in db_inquiries:
            for item_data in (inq.cart_items or []):
                if not isinstance(item_data, dict):
                    continue
                raw_lid = item_data.get("listing_id") or item_data.get("listingId")
                if raw_lid:
                    try:
                        all_lids.add(UUID(str(raw_lid)))
                    except (ValueError, TypeError):
                        pass

        vendor_id_by_lid: dict[UUID, UUID] = {}
        users_by_id: dict[UUID, User] = {}
        if all_lids:
            listing_rows = (
                self.db.query(Listing.id, Listing.vendor_id, User)
                .outerjoin(User, Listing.vendor_id == User.id)
                .filter(Listing.id.in_(all_lids))
                .all()
            )
            for lid, vid, user_obj in listing_rows:
                if vid is not None:
                    vendor_id_by_lid[lid] = vid
                    if user_obj is not None:
                        users_by_id[vid] = user_obj

            unresolved_lids = [lid for lid in all_lids if lid not in vendor_id_by_lid]
            if unresolved_lids:
                prop_rows = (
                    self.db.query(StayProperty.id, StayProperty.listing_id, StayProperty.vendor_id, User)
                    .outerjoin(User, StayProperty.vendor_id == User.id)
                    .filter(
                        StayProperty.id.in_(unresolved_lids)
                        | StayProperty.listing_id.in_(unresolved_lids)
                    )
                    .all()
                )
                for pid, plid, vid, user_obj in prop_rows:
                    if vid is None:
                        continue
                    if user_obj is not None:
                        users_by_id[vid] = user_obj
                    if pid in unresolved_lids and pid not in vendor_id_by_lid:
                        vendor_id_by_lid[pid] = vid
                    if plid and plid in unresolved_lids and plid not in vendor_id_by_lid:
                        vendor_id_by_lid[plid] = vid

        preloaded_vendor_by_lid: dict[UUID, Optional[User]] = {
            lid: users_by_id.get(vendor_id_by_lid[lid]) if lid in vendor_id_by_lid else None
            for lid in all_lids
        }
        preloaded_payment_statuses = self.latest_payment_statuses(
            [inq.id for inq in db_inquiries],
            inquiries=db_inquiries,
        )

        return [
            self._convert_to_detailed_response(
                inq,
                _preloaded_vendor_by_lid=preloaded_vendor_by_lid,
                _preloaded_payment_statuses=preloaded_payment_statuses,
            )
            for inq in db_inquiries
        ]

    def _convert_to_detailed_response(
        self,
        db_inquiry: BookingInquiry,
        *,
        _preloaded_vendor_by_lid: Optional[dict] = None,
        _preloaded_payment_statuses: Optional[dict] = None,
    ) -> BookingInquiryDetailed:
        """Convert database model to detailed response schema"""
        from decimal import Decimal
        from uuid import UUID
        from app.models.listing import Listing
        from app.models.stay import StayProperty
        from app.models.user import User

        top_vendor_id = None
        top_vendor_name = None
        top_vendor_email = None
        top_vendor_role = None

        # Convert JSON cart_items back to CartItemSchema objects
        cart_items = []
        for item_data in db_inquiry.cart_items:
            # Handle datetime and Decimal deserialization from JSON format
            item_dict = dict(item_data)
            
            # Process field values
            for key, value in item_dict.items():
                if key in ('travel_date', 'travel_date_end') and isinstance(value, str):
                    try:
                        # Parse ISO datetime string back to datetime object
                        item_dict[key] = datetime.fromisoformat(value.replace('Z', '+00:00'))
                    except (ValueError, AttributeError):
                        # Fallback if parsing fails, keep as string
                        pass
                elif key == 'price' and isinstance(value, (int, float)):
                    try:
                        # Convert numeric price back to Decimal
                        item_dict[key] = Decimal(str(value))
                    except (ValueError, TypeError):
                        # Fallback if conversion fails, keep as original type
                        pass

            # Resolve vendor for this cart item
            lid = item_dict.get("listing_id") or item_dict.get("listingId")
            if lid:
                try:
                    lid_uuid = UUID(str(lid))
                    v_user = None
                    if _preloaded_vendor_by_lid is not None and lid_uuid in _preloaded_vendor_by_lid:
                        v_user = _preloaded_vendor_by_lid[lid_uuid]
                    else:
                        listing = self.db.query(Listing).filter(Listing.id == lid_uuid).first()
                        if listing and listing.vendor_id:
                            v_user = self.db.query(User).filter(User.id == listing.vendor_id).first()
                        if not v_user:
                            prop = self.db.query(StayProperty).filter(
                                (StayProperty.id == lid_uuid) | (StayProperty.listing_id == lid_uuid)
                            ).first()
                            if prop and prop.vendor_id:
                                v_user = self.db.query(User).filter(User.id == prop.vendor_id).first()
                    
                    if v_user:
                        v_role = v_user.role.value if hasattr(v_user.role, "value") else str(v_user.role or "")
                        display_name = v_user.company_name or v_user.full_name or v_user.email
                        if v_user.company_name and v_user.full_name and v_user.company_name != v_user.full_name:
                            display_name = f"{v_user.company_name} ({v_user.full_name})"
                        
                        item_dict["vendor_id"] = str(v_user.id)
                        item_dict["vendor_name"] = display_name
                        item_dict["vendor_email"] = v_user.email
                        item_dict["vendor_role"] = v_role

                        if not top_vendor_name:
                            top_vendor_id = str(v_user.id)
                            top_vendor_name = display_name
                            top_vendor_email = v_user.email
                            top_vendor_role = v_role
                    else:
                        item_dict["vendor_name"] = "Platform Admin (Direct)"
                        item_dict["vendor_email"] = "admin@tourceylon.com"
                        item_dict["vendor_role"] = "ADMIN"
                        if not top_vendor_name:
                            top_vendor_name = "Platform Admin (Direct)"
                            top_vendor_email = "admin@tourceylon.com"
                            top_vendor_role = "ADMIN"
                except Exception as ve:
                    logger.debug(f"Could not resolve vendor for listing {lid}: {ve}")
            
            # Create CartItemSchema with proper field mapping
            try:
                cart_items.append(CartItemSchema(**item_dict))
            except Exception as e:
                # Log the problematic data for debugging
                logger.error(f"Failed to create CartItemSchema from item_dict: {item_dict}")
                logger.error(f"CartItemSchema creation error: {str(e)}")
                raise
        
        return BookingInquiryDetailed(
            id=db_inquiry.id,
            reference=db_inquiry.reference,
            first_name=db_inquiry.first_name,
            last_name=db_inquiry.last_name,
            email=db_inquiry.email,
            phone=db_inquiry.phone,
            nationality=db_inquiry.nationality,
            emergency_contact=db_inquiry.emergency_contact,
            number_of_travelers=db_inquiry.number_of_travelers,
            special_requests=db_inquiry.special_requests,
            cart_items=cart_items,
            subtotal=db_inquiry.subtotal,
            total=db_inquiry.total,
            currency=db_inquiry.currency,
            payment_method=db_inquiry.payment_method,
            status=db_inquiry.status,
            created_at=db_inquiry.created_at,
            updated_at=db_inquiry.updated_at,
            vendor_id=top_vendor_id,
            vendor_name=top_vendor_name,
            vendor_email=top_vendor_email,
            vendor_role=top_vendor_role,
            payment_status=(
                _preloaded_payment_statuses.get(db_inquiry.id)
                if _preloaded_payment_statuses is not None
                else self._latest_payment_status(db_inquiry.id)
            ),
            booking_id=getattr(db_inquiry, "booking_id", None),
        )

    def _auto_provision_stay_bookings(self, db_inquiry: BookingInquiry, confirm: bool = False, *, commit: bool = True) -> None:
        """
        Auto-allocate room units and create StayBooking + StayBookingRoom records
        when a client places a stay booking inquiry.

        Rooms are reserved immediately, but the stay/parent booking stays PENDING
        until an admin or vendor confirms the inquiry (confirm=True).
        """
        from app.models.stay import StayProperty, StayRoomType, StayRoomUnit, StayBooking, StayBookingRoom, StayRoomBlock
        from app.models.booking import Booking
        from app.models.user import User
        from app.models.enum import StayBookingStatus, StayRoomBlockStatus, BookingStatus, PaymentTransactionStatus, CurrencyCode, UserRole, InquiryStatus
        from datetime import datetime, timedelta, date
        from decimal import Decimal
        from uuid import UUID

        # Attribute to inquiry owner if registered, otherwise fallback to admin user (SRV-PRC-09)
        target_user = self.db.query(User).filter(User.email.ilike(db_inquiry.email.strip())).first()
        if not target_user:
            target_user = self.db.query(User).filter(User.role == UserRole.ADMIN).first()


        from app.models.listing import Listing
        from app.models.listingVariant import ListingVariant
        from app.models.bookingItem import BookingItem
        from app.models.availabilityCalendar import AvailabilityCalendar
        from app.models.enum import AvailabilityStatus, BookingUnit, ListingType
        from sqlalchemy import func

        for item in db_inquiry.cart_items or []:
            lid = item.get("listing_id")
            if not lid:
                continue
            
            prop = None
            listing = None
            try:
                lid_uuid = UUID(str(lid))
                prop = self.db.query(StayProperty).filter(
                    (StayProperty.id == lid_uuid) | (StayProperty.listing_id == lid_uuid)
                ).first()
                listing = self.db.query(Listing).filter(Listing.id == lid_uuid).first()
            except ValueError:
                pass

            if not prop and not listing:
                continue

            # DO NOT TOUCH TRANSPORT RELATED (User constraint)
            if listing and getattr(listing, "listing_type", None) == ListingType.TRANSFER:
                continue

            # --- Fix 3: Parse date ranges properly for multi-night stays ---
            tdate_raw = item.get("travel_date_raw") or item.get("travelDateRaw")
            tdate_end = item.get("travel_date_end") or item.get("travelDateEnd")
            tdate_str = item.get("travel_date") or item.get("travelDate")

            check_in = date.today()
            check_out = None

            # 1. Parse check_in date
            in_val = tdate_str or tdate_raw
            if in_val:
                val = str(in_val).strip()
                if " to " in val:
                    val = val.split(" to ")[0].strip()
                try:
                    dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                    check_in = dt.date()
                except ValueError:
                    try:
                        check_in = datetime.strptime(val[:10], "%Y-%m-%d").date()
                    except ValueError:
                        pass

            # 2. Parse check_out date
            if tdate_end:
                end_val = str(tdate_end).strip()
                try:
                    co_dt = datetime.fromisoformat(end_val.replace("Z", "+00:00"))
                    check_out = co_dt.date()
                except ValueError:
                    try:
                        check_out = datetime.strptime(end_val[:10], "%Y-%m-%d").date()
                    except ValueError:
                        pass
            elif tdate_raw and " to " in str(tdate_raw):
                parts = str(tdate_raw).split(" to ")
                try:
                    co_dt = datetime.fromisoformat(parts[1].strip().replace("Z", "+00:00"))
                    check_out = co_dt.date()
                except (ValueError, IndexError):
                    try:
                        check_out = datetime.strptime(parts[1].strip()[:10], "%Y-%m-%d").date()
                    except (ValueError, IndexError):
                        pass
            elif tdate_str and " to " in str(tdate_str):
                parts = str(tdate_str).split(" to ")
                try:
                    co_dt = datetime.fromisoformat(parts[1].strip().replace("Z", "+00:00"))
                    check_out = co_dt.date()
                except (ValueError, IndexError):
                    try:
                        check_out = datetime.strptime(parts[1].strip()[:10], "%Y-%m-%d").date()
                    except (ValueError, IndexError):
                        pass

            if check_out is None or check_out <= check_in:
                check_out = check_in + timedelta(days=1)

            if prop:
                # Extract the specific rooms selected from the frontend multi-room payload
                selected_rooms = item.get("selectedRooms") or item.get("selected_rooms") or []
                rooms_to_book = []
                
                if selected_rooms:
                    for sr in selected_rooms:
                        qty = int(sr.get("qty") or 1)
                        r_id = sr.get("roomId")
                        rt = None
                        if r_id:
                            try:
                                rt = self.db.query(StayRoomType).filter(
                                    StayRoomType.property_id == prop.id,
                                    (StayRoomType.id == UUID(r_id)) | (StayRoomType.metadata_json['sourceVariantId'].astext == r_id)
                                ).first()
                            except ValueError:
                                pass
                        if not rt:
                            r_name = sr.get("roomName")
                            if r_name:
                                rt = self.db.query(StayRoomType).filter(
                                    StayRoomType.property_id == prop.id,
                                    StayRoomType.name.ilike(f"%{r_name.strip()}%")
                                ).first()
                        if not rt:
                            rt = self.db.query(StayRoomType).filter(StayRoomType.property_id == prop.id).first()
                        if rt:
                            rooms_to_book.append({"room_type": rt, "qty": qty})
                else:
                    rt = self.db.query(StayRoomType).filter(StayRoomType.property_id == prop.id).first()
                    if rt:
                        try:
                            qty = int(item.get("travel_count") or item.get("travelCount") or 1)
                        except (ValueError, TypeError):
                            qty = 1
                        rooms_to_book.append({"room_type": rt, "qty": qty})

                if not rooms_to_book:
                    continue

                try:
                    existing_sb = self.db.query(StayBooking).filter(
                        StayBooking.property_id == prop.id,
                        StayBooking.metadata_json['inquiry_reference'].astext == db_inquiry.reference,
                        StayBooking.status != StayBookingStatus.CANCELLED
                    ).first()
                    if existing_sb:
                        if confirm and existing_sb.status == StayBookingStatus.PENDING:
                            existing_sb.status = StayBookingStatus.CONFIRMED
                            if existing_sb.booking and existing_sb.booking.status == BookingStatus.PENDING:
                                existing_sb.booking.status = BookingStatus.CONFIRMED
                            if existing_sb.booking_id and not db_inquiry.booking_id:
                                db_inquiry.booking_id = existing_sb.booking_id
                            self.db.flush()
                            if commit:
                                self.db.commit()
                        continue

                    target_booking_status = BookingStatus.CONFIRMED if confirm else BookingStatus.PENDING
                    target_stay_status = StayBookingStatus.CONFIRMED if confirm else StayBookingStatus.PENDING
                    initial_pay_status = PaymentTransactionStatus.PENDING

                    parent_booking = self.db.query(Booking).filter(
                        Booking.booking_reference == db_inquiry.reference
                    ).first()
                    if not parent_booking:
                        parent_booking = Booking(
                            booking_reference=db_inquiry.reference,
                            user_id=target_user.id if target_user else None,
                            status=target_booking_status,
                            total_amount=Decimal(str(db_inquiry.total or 0)),
                            # DATA-2: the booking carries the currency the guest was quoted in, not a fixed USD.
                            currency=db_inquiry.currency or CurrencyCode.LKR,
                            payment_method=db_inquiry.payment_method,
                            payment_status=initial_pay_status,
                            booked_at=db_inquiry.created_at or datetime.now(timezone.utc),
                        )
                        self.db.add(parent_booking)
                        self.db.flush()
                    elif confirm and parent_booking.status == BookingStatus.PENDING:
                        parent_booking.status = BookingStatus.CONFIRMED
                        self.db.flush()

                    # Set foreign key on inquiry (SRV-PRC-10)
                    db_inquiry.booking_id = parent_booking.id
                    if confirm:
                        db_inquiry.status = InquiryStatus.CONVERTED_TO_BOOKING

                    stay_booking = StayBooking(
                        booking_id=parent_booking.id,
                        property_id=prop.id,
                        status=target_stay_status,
                        check_in_date=check_in,
                        check_out_date=check_out,
                        guest_name=f"{db_inquiry.first_name} {db_inquiry.last_name}",
                        guest_email=db_inquiry.email,
                        guest_phone=db_inquiry.phone,
                        special_requests=db_inquiry.special_requests,
                        metadata_json={"inquiry_reference": db_inquiry.reference}
                    )
                    self.db.add(stay_booking)
                    self.db.flush()

                    from app.services.stay_pricing import compute_effective_stay_room_price

                    def _parse_room_max_guests(raw_val) -> int:
                        if raw_val is None:
                            return 2
                        if isinstance(raw_val, (int, float)):
                            return max(1, int(raw_val))
                        digits = "".join(ch for ch in str(raw_val) if ch.isdigit())
                        return max(1, int(digits)) if digits else 2

                    # Enforce Booking.com-style room max_guests capacity on the server:
                    # total requested guests for this stay MUST NOT exceed sum(room.max_guests * qty).
                    try:
                        item_pax = int(item.get("passengers") or 0)
                    except (ValueError, TypeError):
                        item_pax = 0
                    try:
                        inquiry_pax = int(db_inquiry.number_of_travelers or 1)
                    except (ValueError, TypeError):
                        inquiry_pax = 1
                    is_single_item_cart = len(db_inquiry.cart_items or []) == 1
                    requested_guests = max(
                        1,
                        max(item_pax, inquiry_pax) if is_single_item_cart else (item_pax or inquiry_pax),
                    )

                    selected_room_capacity = sum(
                        _parse_room_max_guests(rb["room_type"].max_guests) * max(1, int(rb["qty"]))
                        for rb in rooms_to_book
                    )
                    if requested_guests > selected_room_capacity:
                        logger.warning(
                            f"Stay guest capacity exceeded for {prop.name}: requested={requested_guests}, "
                            f"selected_room_capacity={selected_room_capacity}"
                        )
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=(
                                f"Your selected rooms at '{prop.name}' accommodate up to "
                                f"{selected_room_capacity} guest(s), but {requested_guests} guest(s) "
                                f"were requested. Please select additional rooms or reduce your guest count."
                            ),
                        )

                    total_item_price = Decimal(str(item.get("price") or 0))
                    total_qty = sum(rb["qty"] for rb in rooms_to_book)
                    fallback_unit_rate = total_item_price / Decimal(str(max(1, total_qty)))
                    item_rate_plan = str(item.get("rate_plan") or item.get("ratePlan") or "standard").strip().lower()

                    # Allocate units for each requested room type with pessimistic locking (SRV-PRC-09)
                    inactive_statuses = {"maintenance", "blocked", "inactive", "out_of_service"}
                    allocated_room_entries: list[tuple[StayRoomUnit, StayRoomType, Decimal, int]] = []
                    for rb in rooms_to_book:
                        room_type = rb["room_type"]
                        requested_qty = rb["qty"]
                        rt_max_guests = _parse_room_max_guests(room_type.max_guests)
                        effective_rate, _, _ = compute_effective_stay_room_price(
                            room_type.base_price,
                            discounts=getattr(room_type, "discounts", None),
                            rate_plan=item_rate_plan,
                            policies=getattr(prop, "policies", None),
                        )
                        room_nightly_rate = effective_rate if effective_rate > Decimal("0") else fallback_unit_rate
                        
                        all_units = self.db.query(StayRoomUnit).filter(
                            StayRoomUnit.property_id == prop.id,
                            StayRoomUnit.room_type_id == room_type.id
                        ).with_for_update().all()

                        available_units = []
                        for unit in all_units:
                            if unit.status.lower() in inactive_statuses:
                                continue
                            has_booking = self.db.query(StayBookingRoom.id).join(
                                StayBooking, StayBookingRoom.stay_booking_id == StayBooking.id
                            ).join(Booking, StayBooking.booking_id == Booking.id).filter(
                                StayBookingRoom.room_unit_id == unit.id,
                                StayBookingRoom.check_in_date < check_out,
                                StayBookingRoom.check_out_date > check_in,
                                StayBooking.status != StayBookingStatus.CANCELLED,
                                Booking.status.in_(["pending", "confirmed", "completed"]),
                            ).first() is not None
                            if has_booking:
                                continue
                            has_block = self.db.query(StayRoomBlock.id).filter(
                                StayRoomBlock.room_unit_id == unit.id,
                                StayRoomBlock.status == StayRoomBlockStatus.ACTIVE,
                                StayRoomBlock.start_date < check_out,
                                StayRoomBlock.end_date > check_in,
                            ).first() is not None
                            if has_block:
                                continue
                            available_units.append(unit)

                        if not available_units or len(available_units) < requested_qty:
                            logger.warning(
                                f"Insufficient available room units for {room_type.name} on {check_in}-{check_out} "
                                f"(needed {requested_qty}, available {len(available_units)})"
                            )
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=(
                                    f"Sorry, '{room_type.name}' does not have {requested_qty} available "
                                    f"room(s) from {check_in} to {check_out}."
                                ),
                            )

                        for unit in available_units[:requested_qty]:
                            allocated_room_entries.append((unit, room_type, room_nightly_rate, rt_max_guests))

                    # Distribute requested_guests proportionally across allocated rooms (respecting each room's max_guests)
                    assigned_counts = [1] * len(allocated_room_entries)
                    extra_guests = max(0, requested_guests - len(allocated_room_entries))
                    while extra_guests > 0:
                        progressed = False
                        for idx, (_unit, _rt, _rate, rt_cap) in enumerate(allocated_room_entries):
                            if extra_guests <= 0:
                                break
                            if assigned_counts[idx] < rt_cap:
                                assigned_counts[idx] += 1
                                extra_guests -= 1
                                progressed = True
                        if not progressed:
                            break

                    for (unit, room_type, room_nightly_rate, _rt_cap), room_guests in zip(
                        allocated_room_entries, assigned_counts
                    ):
                        stay_booking_room = StayBookingRoom(
                            stay_booking_id=stay_booking.id,
                            room_unit_id=unit.id,
                            room_type_id=room_type.id,
                            check_in_date=check_in,
                            check_out_date=check_out,
                            nightly_rate=room_nightly_rate,
                            guests=room_guests,
                            metadata_json={}
                        )
                        self.db.add(stay_booking_room)
                    self.db.flush()
                    units_to_allocate = [entry[0] for entry in allocated_room_entries]

                    self.db.flush()
                    if commit:
                        self.db.commit()

                    # Refresh calendar so availability search reflects this booking
                    try:
                        from app.services.stay_inventory_service import StayInventoryService
                        with self.db.begin_nested():
                            inv_service = StayInventoryService(self.db)
                            room_type_ids = {rb["room_type"].id for rb in rooms_to_book}
                            inv_service.refresh_calendar(prop.id, room_type_ids, check_in, check_out - timedelta(days=1))
                        if commit:
                            self.db.commit()
                    except Exception as cal_ex:
                        logger.error(f"Error refreshing calendar for stay booking on {prop.name}: {cal_ex}")

                    logger.info(f"Auto-provisioned StayBooking with {len(units_to_allocate)} room units for inquiry {db_inquiry.reference} on property {prop.name}")
                except HTTPException:
                    if commit:
                        self.db.rollback()
                    raise
                except Exception as ex:
                    if commit:
                        self.db.rollback()
                    logger.error(f"Failed to auto-provision StayBooking for inquiry {db_inquiry.reference}: {str(ex)}")

            elif listing:
                # Safari, Tour, or Experience (Transfers excluded by earlier check)
                try:
                    target_booking_status = BookingStatus.CONFIRMED if confirm else BookingStatus.PENDING
                    initial_pay_status = PaymentTransactionStatus.PENDING
                    parent_booking = self.db.query(Booking).filter(
                        Booking.booking_reference == db_inquiry.reference
                    ).first()
                    if not parent_booking:
                        parent_booking = Booking(
                            booking_reference=db_inquiry.reference,
                            user_id=target_user.id if target_user else None,
                            status=target_booking_status,
                            total_amount=Decimal(str(db_inquiry.total or 0)),
                            # DATA-2: the booking carries the currency the guest was quoted in, not a fixed USD.
                            currency=db_inquiry.currency or CurrencyCode.LKR,
                            payment_method=db_inquiry.payment_method,
                            payment_status=initial_pay_status,
                            booked_at=db_inquiry.created_at or datetime.now(timezone.utc),
                        )
                        self.db.add(parent_booking)
                        self.db.flush()
                    elif confirm and parent_booking.status == BookingStatus.PENDING:
                        parent_booking.status = BookingStatus.CONFIRMED
                        self.db.flush()

                    # Link parent Booking to inquiry so webhooks, vendor views, and cancellation release work reliably.
                    db_inquiry.booking_id = parent_booking.id
                    if confirm:
                        db_inquiry.status = InquiryStatus.CONVERTED_TO_BOOKING

                    existing_item = self.db.query(BookingItem).filter(
                        BookingItem.booking_id == parent_booking.id,
                        BookingItem.listing_id == listing.id,
                    ).first()
                    if existing_item:
                        # Capacity was already reserved when the inquiry was created; don't double-reserve on confirm.
                        self.db.flush()
                        if commit:
                            self.db.commit()
                        continue

                    variant = None
                    v_id_val = item.get("variant_id") or item.get("variantId")
                    if v_id_val:
                        try:
                            variant = self.db.query(ListingVariant).filter(
                                ListingVariant.id == UUID(str(v_id_val)),
                                ListingVariant.listing_id == listing.id,
                            ).first()
                        except ValueError:
                            pass
                    if not variant:
                        v_name = item.get("variant_name") or item.get("variantName")
                        if v_name:
                            variant = self.db.query(ListingVariant).filter(
                                ListingVariant.listing_id == listing.id,
                                ListingVariant.name.ilike(f"%{v_name.strip()}%")
                            ).first()
                    if not variant:
                        submitted_price = Decimal(str(item.get("price") or 0))
                        if submitted_price > 0:
                            for candidate in (listing.variants or []):
                                c_amt = (candidate.pricing or {}).get("amount")
                                if c_amt is not None and abs(Decimal(str(c_amt)) - submitted_price) <= Decimal("0.01"):
                                    variant = candidate
                                    break
                    if not variant:
                        variant = self.db.query(ListingVariant).filter(
                            ListingVariant.listing_id == listing.id
                        ).first()
                    if not variant:
                        raw_bu = str(item.get("booking_unit") or item.get("bookingUnit") or "").lower()
                        try:
                            fallback_unit = BookingUnit(raw_bu) if raw_bu else BookingUnit.PER_PERSON
                        except ValueError:
                            fallback_unit = BookingUnit.PER_PERSON
                        variant = ListingVariant(
                            listing_id=listing.id,
                            name="Standard Package",
                            booking_unit=fallback_unit,
                            capacity_min=1,
                            capacity_max=20,
                            is_default=True,
                        )
                        self.db.add(variant)
                        self.db.flush()

                    raw_slot = item.get("selected_time_slot") or item.get("selectedTimeSlot") or item.get("time_slot")
                    time_slot = str(raw_slot).strip()[:60] if raw_slot and str(raw_slot).strip() else None

                    # Enforce ListingBlock before reserving capacity
                    try:
                        from app.models.listingBlock import ListingBlock

                        block_end = check_in
                        if listing.listing_type == ListingType.TOUR:
                            try:
                                with self.db.begin_nested():
                                    t_det = getattr(listing, "tour_detail", None)
                                dur_days = max(1, int(getattr(t_det, "duration_days", 1) or 1))
                            except OperationalError:
                                dur_days = 1
                            block_end = check_in + timedelta(days=dur_days - 1)

                        with self.db.begin_nested():
                            matching_blocks = (
                                self.db.query(ListingBlock)
                                .filter(
                                    ListingBlock.listing_id == listing.id,
                                    ListingBlock.start_date <= block_end,
                                    ListingBlock.end_date >= check_in,
                                )
                                .all()
                            )
                    except OperationalError:
                        matching_blocks = []

                    is_blocked = any(
                        (b.variant_id is None or b.variant_id == variant.id)
                        and _block_matches_slot(getattr(b, "time_slot", None), time_slot)
                        for b in matching_blocks
                    )
                    if is_blocked:
                        if commit:
                            self.db.rollback()
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Selected date is unavailable / blocked.",
                        )

                    qty = int(item.get("travel_count") or item.get("travelCount") or db_inquiry.number_of_travelers or 1)
                    unit_price = float(item.get("price") or 0)
                    item_unit = str(item.get("booking_unit") or item.get("bookingUnit") or "").lower()
                    booking_unit_val = item_unit or str(getattr(variant.booking_unit, "value", variant.booking_unit) or "").lower()
                    is_flat_unit = booking_unit_val in ("per_vehicle", "per_group", "per_package")
                    jeep_count = max(1, int(item.get("jeep_count") or item.get("jeepCount") or 1)) if booking_unit_val == "per_vehicle" else 1
                    total_price = (unit_price * jeep_count) if booking_unit_val == "per_vehicle" else (unit_price if is_flat_unit else unit_price * qty)

                    b_item = BookingItem(
                        booking_id=parent_booking.id,
                        listing_id=listing.id,
                        variant_id=variant.id,
                        travel_date=check_in,
                        time_slot=time_slot,
                        quantity=qty,
                        unit_price=unit_price,
                        total_price=total_price,
                    )
                    self.db.add(b_item)
                    self.db.flush()

                    # Lock parent ListingVariant first to serialize first-booking AvailabilityCalendar creation
                    variant_lock_q = self.db.query(ListingVariant).filter(ListingVariant.id == variant.id)
                    try:
                        variant_lock_q = variant_lock_q.with_for_update()
                    except Exception:
                        pass
                    locked_variant = variant_lock_q.first() or variant

                    # Resolve daily capacity per listing type
                    cap = locked_variant.capacity_max or 10
                    try:
                        if listing.listing_type == ListingType.TOUR:
                            with self.db.begin_nested():
                                tour_det = getattr(listing, "tour_detail", None)
                            tour_extra = getattr(tour_det, "extra_details", None) if tour_det else None
                            max_deps = int((tour_extra or {}).get("maxDeparturesPerDate") or 0) if isinstance(tour_extra, dict) else 0
                            if booking_unit_val == "per_package" or max_deps > 0:
                                cap = max_deps if max_deps > 0 else 20
                        elif listing.listing_type == ListingType.SAFARI:
                            with self.db.begin_nested():
                                saf_det = getattr(listing, "safari_detail", None)
                            ex_det = (getattr(saf_det, "extra_details", None) or {}) if saf_det else {}
                            pkgs = ex_det.get("jeepPackages") or ex_det.get("safariPackages") or []
                            matched_pkg = next(
                                (p for p in pkgs if isinstance(p, dict) and p.get("name") and str(p["name"]).lower() in str(locked_variant.name or "").lower()),
                                None,
                            )
                            avail_units = int(matched_pkg.get("availableUnits") or 0) if matched_pkg else 0
                            if booking_unit_val == "per_person":
                                seats_per_jeep = max(1, int(locked_variant.capacity_max or (matched_pkg.get("maxPassengers") if matched_pkg else 0) or 1))
                                if avail_units > 0:
                                    cap = avail_units * seats_per_jeep
                            elif avail_units > 0:
                                cap = avail_units
                        elif listing.listing_type == ListingType.EXPERIENCE:
                            with self.db.begin_nested():
                                act_det = getattr(listing, "activity_detail", None)
                            pkgs = ((getattr(act_det, "extra_details", None) or {}).get("packages") or []) if act_det else []
                            matched_pkg = next(
                                (p for p in pkgs if isinstance(p, dict) and p.get("name") and str(p["name"]).lower() == str(locked_variant.name or "").lower()),
                                None,
                            )
                            if matched_pkg and int(matched_pkg.get("availableUnits") or 0) > 0:
                                cap = int(matched_pkg["availableUnits"])
                    except Exception:
                        pass

                    # Reserve capacity atomically in AvailabilityCalendar keyed by (variant_id, service_date, time_slot)
                    avail_q = self.db.query(AvailabilityCalendar).filter(
                        AvailabilityCalendar.variant_id == locked_variant.id,
                        func.date(AvailabilityCalendar.service_date) == check_in,
                    )
                    if time_slot is None:
                        avail_q = avail_q.filter(AvailabilityCalendar.time_slot.is_(None))
                    else:
                        avail_q = avail_q.filter(AvailabilityCalendar.time_slot == time_slot)
                    try:
                        avail_q = avail_q.with_for_update()
                    except Exception:
                        pass
                    avail_cal = avail_q.first()

                    # per_vehicle consumes jeep_count; per_group / per_package consumes 1; per_person consumes qty
                    if booking_unit_val == "per_vehicle":
                        units_needed = jeep_count
                    elif is_flat_unit:
                        units_needed = 1
                    else:
                        units_needed = qty

                    if not avail_cal:
                        if cap < units_needed:
                            if commit:
                                self.db.rollback()
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=f"Not enough availability for {listing.title} on {check_in}.",
                            )
                        avail_cal = AvailabilityCalendar(
                            variant_id=locked_variant.id,
                            service_date=check_in,
                            time_slot=time_slot,
                            total_capacity=cap,
                            reserved_capacity=units_needed,
                            available_capacity=max(0, cap - units_needed),
                            available_status=(
                                AvailabilityStatus.OPEN.value
                                if (cap - units_needed) > 0
                                else AvailabilityStatus.SOLD_OUT.value
                            ),
                        )
                        self.db.add(avail_cal)
                    else:
                        if (avail_cal.available_capacity or 0) < units_needed:
                            if commit:
                                self.db.rollback()
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=f"Sorry, {listing.title} is fully booked on {check_in}.",
                            )
                        avail_cal.reserved_capacity = (avail_cal.reserved_capacity or 0) + units_needed
                        avail_cal.available_capacity = max(0, (avail_cal.total_capacity or cap) - avail_cal.reserved_capacity)
                        if avail_cal.available_capacity == 0:
                            avail_cal.available_status = AvailabilityStatus.SOLD_OUT.value
                    self.db.flush()
                    if commit:
                        self.db.commit()
                    logger.info(f"Auto-provisioned {listing.listing_type.value} booking and reserved capacity for inquiry {db_inquiry.reference} on {listing.title}")
                except HTTPException:
                    raise
                except Exception as non_stay_err:
                    if commit:
                        self.db.rollback()
                    logger.error(f"Error provisioning non-stay booking for inquiry {db_inquiry.reference}: {non_stay_err}")

    def _release_stay_bookings(self, db_inquiry: BookingInquiry) -> None:
        """Release allocated stay bookings and update calendar when inquiry is cancelled/rejected."""
        from app.models.stay import StayBooking, StayBookingRoom
        from app.models.booking import Booking
        from app.models.enum import AvailabilityStatus, StayBookingStatus, BookingStatus
        from app.services.stay_inventory_service import StayInventoryService
        from datetime import timedelta

        try:
            stay_bookings = self.db.query(StayBooking).filter(
                StayBooking.metadata_json['inquiry_reference'].astext == db_inquiry.reference,
                StayBooking.status != StayBookingStatus.CANCELLED
            ).all()

            stay_parent_booking_ids = set()
            for sb in stay_bookings:
                sb.status = StayBookingStatus.CANCELLED
                rooms = self.db.query(StayBookingRoom).filter(StayBookingRoom.stay_booking_id == sb.id).all()
                room_type_ids = {r.room_type_id for r in rooms}
                if sb.booking_id:
                    stay_parent_booking_ids.add(sb.booking_id)
                self.db.flush()
                if room_type_ids:
                    try:
                        with self.db.begin_nested():
                            inv_svc = StayInventoryService(self.db)
                            inv_svc.refresh_calendar(sb.property_id, room_type_ids, sb.check_in_date, sb.check_out_date - timedelta(days=1))
                    except Exception as cal_err:
                        logger.error(f"Error refreshing calendar on release: {cal_err}")

            # Release non-stay (Safari / Experience / Tour) AvailabilityCalendar capacity BEFORE cancelling parent_booking
            if db_inquiry.booking_id:
                from app.models.bookingItem import BookingItem
                from app.models.availabilityCalendar import AvailabilityCalendar
                from app.models.listingVariant import ListingVariant
                from sqlalchemy import func

                parent_booking = self.db.query(Booking).filter(Booking.id == db_inquiry.booking_id).first()
                if parent_booking and parent_booking.status != BookingStatus.CANCELLED:
                    b_items = self.db.query(BookingItem).filter(BookingItem.booking_id == parent_booking.id).all()
                    cart_items_list = [ci for ci in (db_inquiry.cart_items or []) if isinstance(ci, dict)]
                    for b_item in b_items:
                        if not b_item.variant_id or not b_item.travel_date:
                            continue
                        variant_obj = self.db.query(ListingVariant).filter(ListingVariant.id == b_item.variant_id).first()
                        matching_ci = next(
                            (
                                ci
                                for ci in cart_items_list
                                if str(ci.get("listing_id") or ci.get("listingId") or "") == str(b_item.listing_id)
                            ),
                            None,
                        )
                        ci_unit = str((matching_ci or {}).get("booking_unit") or (matching_ci or {}).get("bookingUnit") or "").lower()
                        unit_val = ci_unit or (
                            str(getattr(variant_obj.booking_unit, "value", variant_obj.booking_unit) or "").lower()
                            if variant_obj
                            else ""
                        )
                        if unit_val == "per_vehicle":
                            units_to_restore = max(1, int((matching_ci or {}).get("jeep_count") or (matching_ci or {}).get("jeepCount") or 1))
                        elif unit_val in ("per_group", "per_package"):
                            units_to_restore = 1
                        else:
                            units_to_restore = max(1, int(b_item.quantity or 1))

                        b_slot = getattr(b_item, "time_slot", None)
                        avail_q = self.db.query(AvailabilityCalendar).filter(
                            AvailabilityCalendar.variant_id == b_item.variant_id,
                            func.date(AvailabilityCalendar.service_date) == b_item.travel_date,
                        )
                        if b_slot is None:
                            avail_q = avail_q.filter(AvailabilityCalendar.time_slot.is_(None))
                        else:
                            avail_q = avail_q.filter(AvailabilityCalendar.time_slot == b_slot)
                        try:
                            avail_q = avail_q.with_for_update()
                        except Exception:
                            pass
                        avail_cal = avail_q.first()
                        if avail_cal:
                            avail_cal.reserved_capacity = max(0, (avail_cal.reserved_capacity or 0) - units_to_restore)
                            avail_cal.available_capacity = min(
                                avail_cal.total_capacity or 0,
                                (avail_cal.available_capacity or 0) + units_to_restore,
                            )
                            if avail_cal.available_capacity > 0:
                                avail_cal.available_status = AvailabilityStatus.OPEN.value
                    parent_booking.status = BookingStatus.CANCELLED

            # Ensure any parent bookings referenced by stay_bookings are also marked cancelled
            for p_id in stay_parent_booking_ids:
                parent_b = self.db.query(Booking).filter(Booking.id == p_id).first()
                if parent_b and parent_b.status != BookingStatus.CANCELLED:
                    parent_b.status = BookingStatus.CANCELLED

            self.db.commit()
        except Exception as ex:
            self.db.rollback()
            logger.error(f"Failed to release stay bookings for inquiry {db_inquiry.reference}: {ex}")

    def release_abandoned_online_inquiries(self, ttl_minutes: int = 30) -> int:
        """
        Expire PENDING_CONTACT online-payment inquiries older than `ttl_minutes` that never
        completed PayHere checkout (no AUTHORIZED or SUCCEEDED payment), freeing held
        rooms and safari/experience slots automatically.
        """
        from datetime import timedelta
        from app.models.enum import PaymentMethod
        from app.payments.models import Payment
        from app.payments.constants import PaymentStatus as TxStatus, TargetType

        cutoff = datetime.now(timezone.utc) - timedelta(minutes=ttl_minutes)
        stale_inquiries = (
            self.db.query(BookingInquiry)
            .filter(
                BookingInquiry.status == InquiryStatus.PENDING_CONTACT,
                BookingInquiry.payment_method == PaymentMethod.ONLINE,
                BookingInquiry.created_at < cutoff,
            )
            .all()
        )
        released = 0
        for inq in stale_inquiries:
            has_live_payment = (
                self.db.query(Payment.id)
                .filter(
                    Payment.target_type == TargetType.BOOKING_INQUIRY.value,
                    Payment.target_id == inq.id,
                    Payment.status.in_([TxStatus.AUTHORIZED.value, TxStatus.SUCCEEDED.value]),
                )
                .first()
                is not None
            )
            if has_live_payment:
                continue
            try:
                # Also close any abandoned `initiated`/`pending` Payment rows for this inquiry
                stale_payments = (
                    self.db.query(Payment)
                    .filter(
                        Payment.target_type == TargetType.BOOKING_INQUIRY.value,
                        Payment.target_id == inq.id,
                        Payment.status.in_([TxStatus.INITIATED.value, TxStatus.PENDING.value]),
                    )
                    .all()
                )
                for sp in stale_payments:
                    sp.status = TxStatus.CANCELLED.value
                self.transition_status(inq, InquiryStatus.CANCELLED, by_customer=False)
                released += 1
            except Exception as exc:
                self.db.rollback()
                logger.warning("Could not expire abandoned inquiry %s: %s", inq.reference, exc)
        return released


    def _auto_provision_transport_booking(self, db_inquiry: BookingInquiry, inquiry_data: 'BookingInquiryCreate') -> None:
        """
        When a booking inquiry contains a transfer cart item (listing_id starts with 'transfer-'),
        create a corresponding TransportBooking record so it appears in the admin Transport Requests page.
        Parses route/pricing details from the special_requests string written by the frontend.
        """
        from app.models.vehicleCategory import VehicleCategory
        from app.models.transportBooking import TransportBooking
        from datetime import date, time
        import re, random, string

        self.last_provisioned_transports = []
        for item in inquiry_data.cart_items:
            lid = str(getattr(item, 'listing_id', '') or '').lower()
            if not lid.startswith('transfer-'):
                continue

            # Derive the vehicle category slug from the listing_id
            # listing_id format: "transfer-standard-sedan" -> slug: "standard-sedan"
            category_slug = lid[len('transfer-'):]

            # Resolve VehicleCategory by slug
            vehicle_category = self.db.query(VehicleCategory).filter(
                VehicleCategory.slug == category_slug
            ).first()

            if not vehicle_category:
                logger.warning(
                    f"Cannot auto-provision transport booking for {db_inquiry.reference}: "
                    f"VehicleCategory with slug '{category_slug}' not found."
                )
                continue

            # Parse special_requests metadata injected by the frontend
            sr = db_inquiry.special_requests or ''
            def _extract(pattern: str, text: str, default: str = '') -> str:
                m = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
                return m.group(1).strip() if m else default

            pickup_location   = _extract(r'Pickup Location:\s*(.+)', sr) or 'Unknown'
            destination_loc   = _extract(r'Destination Location:\s*(.+)', sr) or 'Unknown'
            travel_date_str   = _extract(r'Travel Date:\s*(\S+)', sr)
            distance_str      = _extract(r'Distance:\s*([\d.]+)', sr, '0')
            duration_str      = _extract(r'Duration:\s*(\d+)', sr, '0')
            luggage_str       = _extract(r'Luggage Count:\s*(\d+)', sr, '0')

            # Parse travel_date and pickup_time
            try:
                td_parts = travel_date_str.replace('T', ' ').split(' ')
                travel_date_val = date.fromisoformat(td_parts[0]) if td_parts[0] else item.travel_date.date() if hasattr(item.travel_date, 'date') else date.today()
                pickup_time_val = time.fromisoformat(td_parts[1][:8]) if len(td_parts) > 1 else time(12, 0)
            except Exception:
                travel_date_val = item.travel_date.date() if hasattr(item.travel_date, 'date') else date.today()
                pickup_time_val = time(12, 0)

            distance_km  = Decimal(distance_str) if distance_str else Decimal('0')
            duration_min = int(duration_str) if duration_str.isdigit() else 0
            luggage_cnt  = int(luggage_str)  if luggage_str.isdigit()  else 0

            # Pricing: use item price as total; derive route_price from vehicle category
            total_price   = Decimal(str(item.price))
            base_fare     = Decimal(str(vehicle_category.base_fare))
            price_per_km  = Decimal(str(vehicle_category.price_per_km))
            route_price   = total_price - base_fare
            if route_price < Decimal('0'):
                route_price = Decimal('0')

            # Generate unique transport booking reference tied to inquiry
            timestamp   = db_inquiry.created_at.strftime('%Y%m%d') if db_inquiry.created_at else datetime.now(timezone.utc).strftime('%Y%m%d')
            rand_suffix = ''.join(random.choices(string.ascii_uppercase + string.digits, k=4))
            transport_ref = f"TR-{timestamp}-{rand_suffix}"

            db_transport = TransportBooking(
                booking_reference=transport_ref,
                vehicle_category_id=vehicle_category.id,

                customer_name=f"{db_inquiry.first_name} {db_inquiry.last_name}",
                customer_email=db_inquiry.email,
                customer_phone=db_inquiry.phone,
                customer_country=None,

                pickup_location=pickup_location,
                destination_location=destination_loc,

                distance_km=distance_km,
                estimated_duration_minutes=duration_min,

                travel_date=travel_date_val,
                pickup_time=pickup_time_val,

                passengers_count=int(item.travel_count),
                luggage_count=luggage_cnt,
                special_requests=db_inquiry.special_requests,

                base_fare=base_fare,
                price_per_km=price_per_km,
                route_price=route_price,
                extra_charges=Decimal('0'),
                total_price=total_price,
                currency=str(item.base_currency.value) if hasattr(item.base_currency, 'value') else 'USD',

                booking_status='pending',
                payment_status='unpaid',
            )

            try:
                self.db.add(db_transport)
                self.db.commit()
                self.db.refresh(db_transport)
                self.last_provisioned_transports.append(db_transport)
                logger.info(
                    f"Auto-provisioned TransportBooking {transport_ref} for inquiry {db_inquiry.reference} "
                    f"(category: {category_slug}, route: {pickup_location} → {destination_loc})"
                )
            except Exception as ex:
                self.db.rollback()
                logger.error(f"Failed to commit TransportBooking for inquiry {db_inquiry.reference}: {ex}")


def get_booking_inquiry_service(db: Session) -> BookingInquiryService:
    """Get booking inquiry service instance"""
    return BookingInquiryService(db)