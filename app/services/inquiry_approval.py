"""What the guest is told when the team approves a booking request."""
import logging
import threading
from uuid import UUID

from sqlalchemy.orm import Session

from app.config.database import SessionLocal
from app.integrations.email_provider import email_provider
from app.models.bookingInquiry import BookingInquiry
from app.payments.offers import build_inquiry_offer
from app.payments.service import hold_mode_enabled
from app.services.booking_inquiry_service import BookingInquiryService

logger = logging.getLogger("app.inquiry_approval")


def notify_inquiry_approved(db: Session, inquiry: BookingInquiry) -> bool:
    """Email the guest after approval.

    With card holds enabled, the guest already authorised at checkout so we always
    send the booking-confirmed email (never a stay payment link).
    """
    detailed = BookingInquiryService(db).get_inquiry_by_id(inquiry.id)
    if detailed is None:
        return False

    if not hold_mode_enabled():
        offer = build_inquiry_offer(db, inquiry)
        if offer is not None:
            logger.info("Sending stay payment request for %s", inquiry.reference)
            return email_provider.send_stay_payment_request(detailed, offer)
    return email_provider.send_vendor_booking_accepted_email(detailed)


def _notify_inquiry_approved_bg(inquiry_id: UUID) -> None:
    db = SessionLocal()
    try:
        inq = db.query(BookingInquiry).filter(BookingInquiry.id == inquiry_id).first()
        if inq is not None:
            notify_inquiry_approved(db, inq)
    except Exception as exc:
        logger.error("Background approval email failed for inquiry %s: %s", inquiry_id, exc)
    finally:
        db.close()


def notify_inquiry_approved_async(inquiry_id: UUID) -> None:
    """Dispatch the approval email on a background thread so PATCH /status returns immediately."""
    threading.Thread(target=_notify_inquiry_approved_bg, args=(inquiry_id,), daemon=True).start()
