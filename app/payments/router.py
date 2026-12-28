import hmac
import logging
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from html import escape as html_escape
from sqlalchemy.orm import Session

from app.api.deps import _decode_and_verify_clerk_token, _resolve_local_user, bearer_scheme, require_role
from app.config.database import get_db
from app.core.rate_limit import (
    enforce_payment_link_rate_limit,
    enforce_payment_notify_rate_limit,
    get_client_ip,
)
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
    return get_client_ip(request)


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
                        # Also create customer in-app bell notification for confirmed online booking
                        from app.models.bookingInquiry import BookingInquiry
                        from app.services.ota_lifecycle_service import create_bell_notification_safe
                        raw_inq = vdb.get(BookingInquiry, UUID(str(inquiry_id)))
                        if raw_inq is not None:
                            create_bell_notification_safe(vdb, raw_inq, "converted_to_booking")
                            vdb.commit()
                    finally:
                        vdb.close()
                except Exception:
                    logger.exception("Vendor confirmed-booking email failed for %s", notice.booking_reference)
        elif notice.kind == "vendor_settlement":
            logger.info("Vendor commission settlement %s paid (%s %s)", notice.booking_reference, notice.currency, notice.amount)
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
    return _execute_holds_release(request, db, user)


@router.get("/holds/release", response_model=HoldReleaseResult)
def release_stale_holds_cron(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    """GET handler for Vercel Cron calling /api/v1/payments/holds/release."""
    return _execute_holds_release(request, db, user)


def _execute_holds_release(
    request: Request,
    db: Session,
    user: Optional[User],
) -> HoldReleaseResult:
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
    try:
        from app.services.booking_service import BookingService

        BookingService(db).release_expired_bank_transfer_holds()
    except Exception as exc:
        logger.warning("Expired bank-transfer hold sweeper error: %s", exc)
    auto_billed_refs: list[str] = []
    try:
        from app.services import vendor_finance_service

        auto_billed_refs = vendor_finance_service.auto_bill_completed_pay_at_property_bookings(db)
    except Exception as exc:
        logger.warning("Auto-bill Pay-at-Property sweeper error: %s", exc)
    try:
        from app.services.ota_lifecycle_service import (
            enforce_overdue_vendor_commissions,
            run_booking_lifecycle_email_sweep,
        )

        enforce_overdue_vendor_commissions(db)
        run_booking_lifecycle_email_sweep(db)
    except Exception as exc:
        logger.warning("OTA lifecycle & commission enforcement sweeper error: %s", exc)
    return HoldReleaseResult(
        released=len(notices),
        references=[n.booking_reference for n in notices],
        auto_billed_onsite=len(auto_billed_refs),
        auto_billed_references=auto_billed_refs,
    )


_STATUS_SYNC_COOLDOWN_SECONDS = 10.0
_STATUS_SYNC_MIN_AGE_SECONDS = 5.0
_status_sync_last_checked: dict[str, float] = {}


@router.get("/{payment_id}/status", response_model=PaymentStatusResponse)
def get_payment_status(
    payment_id: UUID,
    background_tasks: BackgroundTasks,
    email: Optional[str] = Query(default=None, description="Customer email, for guest bookings"),
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    payment = PaymentRepository(db).get(payment_id)
    if payment is None or not service.can_view_payment(payment, db, user, email):
        raise HTTPException(status_code=404, detail="Payment not found")

    # Resilient fallback: if PayHere's webhook is delayed or dropped (or during local dev
    # when ngrok rotates), pull the authoritative status directly from PayHere's Retrieval API
    # once the payment is >= 5s old (throttled to at most once every 10s per payment).
    if (
        payment.status in ("initiated", "pending")
        and settings.PAYHERE_APP_ID
        and settings.PAYHERE_APP_SECRET
    ):
        import time as _time
        from datetime import datetime as _dt, timezone as _tz

        now_mono = _time.monotonic()
        key = str(payment.id)
        last = _status_sync_last_checked.get(key, 0.0)
        created = payment.created_at
        if created is not None and created.tzinfo is None:
            created = created.replace(tzinfo=_tz.utc)
        age_sec = (_dt.now(_tz.utc) - created).total_seconds() if created else _STATUS_SYNC_MIN_AGE_SECONDS

        if age_sec >= _STATUS_SYNC_MIN_AGE_SECONDS and (now_mono - last) >= _STATUS_SYNC_COOLDOWN_SECONDS:
            if len(_status_sync_last_checked) > 1000:
                _status_sync_last_checked.clear()
            _status_sync_last_checked[key] = now_mono
            try:
                sync_res = service.admin_sync_payment(db, payment.id)
                payment = sync_res["payment"]
                notice = sync_res.get("notice")
                if notice is not None:
                    background_tasks.add_task(_send_payment_received_task, notice)
            except Exception as sync_exc:
                logger.warning("Auto PayHere status sync skipped for %s: %s", payment.order_id, sync_exc)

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


@router.get("/{payment_id}/receipt")
def get_payment_receipt(
    payment_id: UUID,
    email: Optional[str] = Query(default=None, description="Customer email, for guest bookings"),
    format: str = Query(default="json", pattern="^(json|html)$"),
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    """Tax invoice / payment receipt in JSON or printable HTML format."""
    payment = PaymentRepository(db).get(payment_id)
    if payment is None or not service.can_view_payment(payment, db, user, email):
        raise HTTPException(status_code=404, detail="Payment not found")
    payload = service.get_payment_receipt_payload(db, payment)
    if format == "json":
        return JSONResponse(payload)

    rows_html = "".join(
        f"<tr><td>{html_escape(line['title'])}</td>"
        f"<td>{html_escape(line.get('travel_date') or '-')}</td>"
        f"<td style='text-align:right'>{int(line.get('travel_count') or 1)}</td></tr>"
        for line in payload["lines"]
    ) or "<tr><td colspan='3'>Booking Service</td></tr>"

    refunded_row = ""
    if payload["refunded_amount"] > 0:
        refunded_row = (
            f"<tr><td>Refunded</td><td style='text-align:right;color:#b91c1c'>"
            f"-{html_escape(payload['currency'])} {payload['refunded_amount']:,.2f}</td></tr>"
        )

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Receipt {html_escape(payload['invoice_number'])}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #0f172a; max-width: 720px; margin: 32px auto; padding: 24px; }}
  .card {{ border: 1px solid #e2e8f0; border-radius: 12px; padding: 28px; }}
  .head {{ display: flex; justify-content: space-between; border-bottom: 1px solid #e2e8f0; padding-bottom: 16px; margin-bottom: 20px; }}
  .badge {{ display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #ecfdf5; color: #065f46; text-transform: uppercase; }}
  table {{ width: 100%; border-collapse: collapse; margin: 16px 0; }}
  th, td {{ padding: 10px 8px; border-bottom: 1px solid #f1f5f9; text-align: left; font-size: 14px; }}
  th {{ color: #64748b; font-size: 12px; text-transform: uppercase; }}
  .totals td {{ border: none; padding: 6px 8px; }}
  .grand td {{ font-size: 17px; font-weight: 700; border-top: 2px solid #0f172a; padding-top: 10px; }}
  @media print {{ .no-print {{ display: none; }} body {{ margin: 0; }} .card {{ border: none; }} }}
</style>
</head>
<body>
  <div class="card">
    <div class="head">
      <div>
        <h2 style="margin:0 0 4px">{html_escape(payload['merchant']['name'])}</h2>
        <div style="color:#64748b;font-size:13px">{html_escape(payload['merchant']['country'])} · {html_escape(payload['merchant']['support_email'])}</div>
      </div>
      <div style="text-align:right">
        <div style="font-size:12px;color:#64748b">TAX INVOICE / RECEIPT</div>
        <div style="font-weight:700;font-size:16px">{html_escape(payload['invoice_number'])}</div>
        <span class="badge">{html_escape(payload['status'])}</span>
      </div>
    </div>
    <div style="display:flex;justify-content:space-between;font-size:13px;margin-bottom:20px">
      <div>
        <strong>Billed To</strong><br/>
        {html_escape(payload['customer_name'])}<br/>
        {html_escape(payload['customer_email'])}
      </div>
      <div style="text-align:right">
        <strong>Booking Ref:</strong> {html_escape(payload['booking_reference'] or '-')}<br/>
        <strong>Order ID:</strong> {html_escape(payload['order_id'])}<br/>
        <strong>Gateway Ref:</strong> {html_escape(payload['provider_payment_id'] or '-')}<br/>
        <strong>Issued:</strong> {html_escape(payload['issued_at'][:19].replace('T', ' '))} UTC
      </div>
    </div>
    <table>
      <thead><tr><th>Service</th><th>Date</th><th style="text-align:right">Guests</th></tr></thead>
      <tbody>{rows_html}</tbody>
    </table>
    <table class="totals" style="max-width:320px;margin-left:auto">
      <tr><td>Subtotal</td><td style="text-align:right">{html_escape(payload['currency'])} {payload['subtotal']:,.2f}</td></tr>
      <tr><td>Taxes &amp; Fees</td><td style="text-align:right">{html_escape(payload['currency'])} {payload['taxes']:,.2f}</td></tr>
      <tr class="grand"><td>Total Paid</td><td style="text-align:right">{html_escape(payload['currency'])} {payload['total']:,.2f}</td></tr>
      {refunded_row}
    </table>
    <div class="no-print" style="margin-top:24px;text-align:right">
      <button onclick="window.print()" style="padding:10px 18px;border-radius:8px;border:none;background:#0f172a;color:#fff;cursor:pointer;font-weight:600">Print / Save as PDF</button>
    </div>
  </div>
</body>
</html>"""
    return HTMLResponse(html)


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
    try:
        from app.services.booking_service import BookingService

        BookingService(db).release_expired_bank_transfer_holds()
    except Exception as exc:
        logger.warning("Expired bank-transfer hold sweeper error: %s", exc)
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
