"""Sends the right email for a payment outcome. Kept out of service.py so the payment logic stays gateway- and mail-free."""
import logging
import threading

from app.integrations.email_provider import email_provider

logger = logging.getLogger("app.payments")


def _send_paid_notice_sync(notice) -> None:
    try:
        if getattr(notice, "event", "paid") == "held":
            email_provider.send_payment_held(notice)
        elif notice.kind == "booking_inquiry":
            email_provider.send_inquiry_payment_received(notice)
            email_provider.send_inquiry_payment_team_alert(notice)
        elif notice.kind == "vendor_settlement":
            logger.info(
                "Vendor commission settlement %s paid (%s %s)",
                notice.booking_reference,
                notice.currency,
                notice.amount,
            )
            email_provider.send_vendor_payhere_settlement_receipt_email(
                vendor_email=notice.customer_email,
                vendor_name=notice.customer_name,
                reference=notice.booking_reference,
                amount=float(notice.amount),
                currency=notice.currency,
                order_id=notice.order_id,
            )
        else:
            email_provider.send_transport_payment_received(notice)
    except Exception:  # an email problem must never undo a payment
        logger.exception("Payment email failed for %s", getattr(notice, "booking_reference", "?"))


def _send_release_notice_sync(notice) -> None:
    try:
        email_provider.send_payment_released(notice)
    except Exception:
        logger.exception("Hold-released email failed for %s", getattr(notice, "booking_reference", "?"))


def send_paid_notice(notice) -> None:
    """Money taken (capture or normal charge), or card held for a request that is waiting for confirmation."""
    if notice is None:
        return
    threading.Thread(target=_send_paid_notice_sync, args=(notice,), daemon=True).start()


def send_release_notice(notice) -> None:
    """A card hold was released without charging the guest."""
    if notice is None:
        return
    threading.Thread(target=_send_release_notice_sync, args=(notice,), daemon=True).start()
