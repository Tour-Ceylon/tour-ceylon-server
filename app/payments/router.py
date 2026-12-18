import hmac
import logging
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.api.deps import _decode_and_verify_clerk_token, _resolve_local_user, bearer_scheme, require_role
from app.config.database import get_db
from app.core.rate_limit import enforce_payment_link_rate_limit, enforce_payment_notify_rate_limit
from app.integrations.email_provider import email_provider
from app.models.enum import UserRole
from app.models.user import User
from app.payments import notifications, service
from app.payments.base import PaymentProviderError
from app.payments.registry import get_provider
from app.payments.repository import PaymentRepository
from app.payments.schemas import (
    CheckoutBody,
    CheckoutResponse,
    HoldReleaseResult,
    PayLinkSummary,
    PaymentStatusResponse,
)

logger = logging.getLogger("app.payments")

router = APIRouter()


def get_optional_user(
    credentials=Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Signed-in user if a valid Clerk token is sent, otherwise None (guest)."""
    if not credentials:
        return None
    try:
        claims = _decode_and_verify_clerk_token(credentials.credentials)
        return _resolve_local_user(db=db, claims=claims)
    except HTTPException:
        return None


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@router.post("/checkout", response_model=CheckoutResponse)
def create_checkout(
    body: CheckoutBody,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    try:
        payment, instructions = service.initiate_checkout(
            db,
            target_type=body.target_type,
            target_id=body.target_id,
            user=user,
            booking_reference=body.booking_reference,
            customer_email=body.customer_email,
            expected_amount=body.expected_amount,
            idempotency_key=idempotency_key,
        )
    except service.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    return CheckoutResponse(
        payment_id=payment.id,
        order_id=payment.order_id,
        url=instructions.url,
        method=instructions.method,
        fields=instructions.fields,
        amount=payment.amount,
        currency=payment.currency,
    )


@router.get("/pay-link/{token}", response_model=PayLinkSummary)
def get_pay_link(token: str, request: Request, db: Session = Depends(get_db)):
    """Public: what an emailed payment link is for. The signed token is the only proof needed."""
    enforce_payment_link_rate_limit(_client_ip(request))
    try:
        return service.get_link_summary(db, token)
    except service.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.post("/pay-link/{token}/checkout", response_model=CheckoutResponse)
def checkout_from_pay_link(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Public: start the PayHere payment for an approved stay request."""
    enforce_payment_link_rate_limit(_client_ip(request))
    try:
        payment, instructions = service.initiate_link_checkout(db, token, idempotency_key=idempotency_key)
    except service.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    return CheckoutResponse(
        payment_id=payment.id,
        order_id=payment.order_id,
        url=instructions.url,
        method=instructions.method,
        fields=instructions.fields,
        amount=payment.amount,
        currency=payment.currency,
    )


def _send_payment_received_task(notice) -> None:
    try:
        if getattr(notice, "event", "paid") == "held":
            email_provider.send_payment_held(notice)
            return
        if notice.kind == "booking_inquiry":
            email_provider.send_inquiry_payment_received(notice)
            email_provider.send_inquiry_payment_team_alert(notice)
            # Notify the listing vendor(s) now that the online payment is confirmed.
            inquiry_id = getattr(notice, "inquiry_id", None)
            if inquiry_id and getattr(notice, "instant_confirmed", False):
                try:
                    from app.config.database import SessionLocal
                    from app.services.booking_inquiry_service import BookingInquiryService
                    from app.api.v1.booking_inquiries import send_vendor_notification_emails

                    vdb = SessionLocal()
                    try:
                        detailed = BookingInquiryService(vdb).get_inquiry_by_id(UUID(str(inquiry_id)))
                        if detailed:
                            send_vendor_notification_emails(detailed)
                    finally:
                        vdb.close()
                except Exception:
                    logger.exception("Vendor confirmed-booking email failed for %s", notice.booking_reference)
        elif notice.kind == "vendor_settlement":
            logger.info("Vendor commission settlement %s paid (%s %s)", notice.booking_reference, notice.currency, notice.amount)
        else:
            email_provider.send_transport_payment_received(notice)
    except Exception:  # an email problem must never affect the webhook
        logger.exception("Payment email failed for %s", notice.booking_reference)


def send_release_email_task(notice) -> None:
    try:
        email_provider.send_payment_released(notice)
    except Exception:
        logger.exception("Hold-released email failed for %s", notice.booking_reference)


@router.post("/payhere/notify", response_class=PlainTextResponse)
async def payhere_notify(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Public webhook called by PayHere; authenticated only by its md5sig."""
    enforce_payment_notify_rate_limit(_client_ip(request))
    raw_body = await request.body()
    try:
        provider = get_provider()
        if provider.name != "payhere":
            raise PaymentProviderError("PayHere is not the active payment provider")
    except PaymentProviderError:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Payments disabled")

    result = service.handle_notification(db, raw_body, dict(request.headers))
    if result.paid_notice is not None:
        background_tasks.add_task(_send_payment_received_task, result.paid_notice)
    if result.release_notice is not None:
        background_tasks.add_task(send_release_email_task, result.release_notice)
    return PlainTextResponse(result.message, status_code=result.http_status)


@router.post("/holds/release", response_model=HoldReleaseResult)
def release_stale_holds(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    """Release card holds nobody answered in time (and holds on cancelled bookings).

    Called on a schedule with `Authorization: Bearer <CRON_SECRET>` (what Vercel Cron sends), or by an admin.
    """
    from app.config.settings import settings

    supplied = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    cron_ok = bool(settings.CRON_SECRET) and hmac.compare_digest(supplied, settings.CRON_SECRET)
    admin_ok = user is not None and str(getattr(user.role, "value", user.role)).upper() == "ADMIN"
    if not (cron_ok or admin_ok):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authorised")

    notices = service.release_stale_holds(db)
    for notice in notices:
        send_release_email_task(notice)
    try:
        from app.services.booking_inquiry_service import BookingInquiryService

        ttl_minutes = getattr(settings, "ABANDONED_CHECKOUT_TTL_MINUTES", 30)
        BookingInquiryService(db).release_abandoned_online_inquiries(ttl_minutes=ttl_minutes)
    except Exception as exc:
        logger.warning("Abandoned checkout sweeper error: %s", exc)
    auto_billed_refs: list[str] = []
    try:
        from app.services import vendor_finance_service

        auto_billed_refs = vendor_finance_service.auto_bill_completed_pay_at_property_bookings(db)
    except Exception as exc:
        logger.warning("Auto-bill Pay-at-Property sweeper error: %s", exc)
    return HoldReleaseResult(
        released=len(notices),
        references=[n.booking_reference for n in notices],
        auto_billed_onsite=len(auto_billed_refs),
        auto_billed_references=auto_billed_refs,
    )


@router.get("/{payment_id}/status", response_model=PaymentStatusResponse)
def get_payment_status(
    payment_id: UUID,
    email: Optional[str] = Query(default=None, description="Customer email, for guest bookings"),
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    payment = PaymentRepository(db).get(payment_id)
    if payment is None or not service.can_view_payment(payment, db, user, email):
        raise HTTPException(status_code=404, detail="Payment not found")
    return PaymentStatusResponse(
        payment_id=payment.id,
        order_id=payment.order_id,
        status=payment.status,
        amount=payment.amount,
        currency=payment.currency,
        payment_mode=payment.payment_mode or "charge",
        hold_expires_at=payment.hold_expires_at,
        void_reason=payment.void_reason,
        refunded_amount=payment.refunded_amount,
        refund_reason=payment.refund_reason,
    )


@router.post("/admin/release-stale-holds")
def sweep_stale_holds(
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Void any authorized card holds past their 48h SLA or whose booking was cancelled."""
    notices = service.release_stale_holds(db)
    for notice in notices:
        notifications.send_release_notice(notice)
    abandoned_released = 0
    try:
        from app.config.settings import settings
        from app.services.booking_inquiry_service import BookingInquiryService

        ttl_minutes = getattr(settings, "ABANDONED_CHECKOUT_TTL_MINUTES", 30)
        abandoned_released = BookingInquiryService(db).release_abandoned_online_inquiries(ttl_minutes=ttl_minutes)
    except Exception as exc:
        logger.warning("Abandoned checkout sweeper error: %s", exc)
    auto_billed_refs: list[str] = []
    try:
        from app.services import vendor_finance_service

        auto_billed_refs = vendor_finance_service.auto_bill_completed_pay_at_property_bookings(db)
    except Exception as exc:
        logger.warning("Auto-bill Pay-at-Property sweeper error: %s", exc)
    return {
        "released_count": len(notices),
        "abandoned_released": abandoned_released,
        "auto_billed_onsite": len(auto_billed_refs),
        "auto_billed_references": auto_billed_refs,
    }
