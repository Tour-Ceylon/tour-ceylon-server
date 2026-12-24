from datetime import datetime
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import require_role
from app.config.database import get_db
from app.models.enum import UserRole
from app.models.user import User
from app.payments import service as payment_service
from app.payments.repository import PaymentRepository
from app.payments.router import _send_payment_received_task, send_release_email_task
from app.payments.schemas import (
    AdminPaymentCurrencyTotal,
    AdminPaymentDetail,
    AdminPaymentEventItem,
    AdminPaymentItem,
    AdminPaymentList,
    AdminPaymentSummary,
    AdminPaymentSyncResult,
    AdminRefundPaymentBody,
    AdminVoidPaymentBody,
)

router = APIRouter(
    prefix="/payments",
    tags=["admin-payments"],
    dependencies=[Depends(require_role([UserRole.ADMIN]))],
)


def _to_admin_item(db: Session, row) -> AdminPaymentItem:
    meta = payment_service.enrich_payment_target_meta(db, row)
    base = AdminPaymentItem.model_validate(row)
    return base.model_copy(update=meta)


def _to_admin_detail(db: Session, row) -> AdminPaymentDetail:
    item = _to_admin_item(db, row)
    events = PaymentRepository(db).list_events_for_payment(row.id)
    return AdminPaymentDetail(
        **item.model_dump(),
        events=[AdminPaymentEventItem.model_validate(e) for e in events],
    )


@router.get("", response_model=AdminPaymentList)
def list_payments(
    status: Optional[str] = Query(None, description="initiated, pending, authorized, succeeded, partially_refunded, refunded, voided, failed, cancelled, chargedback"),
    target_type: Optional[str] = Query(None, description="booking_inquiry, transport_booking, vendor_settlement"),
    search: Optional[str] = Query(None, description="Search by order_id or PayHere payment_id"),
    date_from: Optional[datetime] = Query(None),
    date_to: Optional[datetime] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    rows, total = PaymentRepository(db).list_payments(
        status,
        page,
        page_size,
        search=search,
        target_type=target_type,
        date_from=date_from,
        date_to=date_to,
    )
    return AdminPaymentList(
        items=[_to_admin_item(db, r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/summary", response_model=AdminPaymentSummary)
def payments_summary(db: Session = Depends(get_db)):
    """Net money received, refunded, held, and chargedback per currency."""
    breakdown = PaymentRepository(db).summary_breakdown()
    return AdminPaymentSummary(
        received=[AdminPaymentCurrencyTotal(currency=c, total=t, count=n) for c, t, n in breakdown["received"]],
        refunded=[AdminPaymentCurrencyTotal(currency=c, total=t, count=n) for c, t, n in breakdown["refunded"]],
        held=[AdminPaymentCurrencyTotal(currency=c, total=t, count=n) for c, t, n in breakdown["held"]],
        chargedback=[AdminPaymentCurrencyTotal(currency=c, total=t, count=n) for c, t, n in breakdown["chargedback"]],
    )


@router.get("/{payment_id}", response_model=AdminPaymentDetail)
def get_payment_detail(payment_id: UUID, db: Session = Depends(get_db)):
    """Full payment detail including webhook & action audit timeline."""
    row = PaymentRepository(db).get(payment_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    return _to_admin_detail(db, row)


@router.post("/{payment_id}/refund", response_model=AdminPaymentDetail)
def admin_refund_payment(
    payment_id: UUID,
    body: AdminRefundPaymentBody,
    background_tasks: BackgroundTasks,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """Execute a live PayHere full or partial refund and reverse vendor ledger atomically."""
    try:
        payment, notice = payment_service.admin_refund_payment(
            db,
            payment_id,
            amount=body.amount,
            reason=body.reason,
            admin_user=admin_user,
        )
    except payment_service.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    if notice is not None:
        background_tasks.add_task(send_release_email_task, notice)
    return _to_admin_detail(db, payment)


@router.post("/{payment_id}/capture", response_model=AdminPaymentDetail)
def admin_capture_payment(
    payment_id: UUID,
    background_tasks: BackgroundTasks,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """Manually capture a stuck authorized card hold."""
    try:
        payment, notice = payment_service.admin_capture_payment(db, payment_id, admin_user=admin_user)
    except payment_service.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    if notice is not None:
        background_tasks.add_task(_send_payment_received_task, notice)
    return _to_admin_detail(db, payment)


@router.post("/{payment_id}/void", response_model=AdminPaymentDetail)
def admin_void_payment(
    payment_id: UUID,
    body: AdminVoidPaymentBody,
    background_tasks: BackgroundTasks,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """Manually void / release a stuck authorized card hold."""
    try:
        payment, notice = payment_service.admin_void_payment(
            db, payment_id, reason=body.reason, admin_user=admin_user
        )
    except payment_service.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    if notice is not None:
        background_tasks.add_task(send_release_email_task, notice)
    return _to_admin_detail(db, payment)


@router.post("/{payment_id}/sync", response_model=AdminPaymentSyncResult)
def admin_sync_payment(
    payment_id: UUID,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """Query PayHere Retrieval API (/merchant/v1/payment/search) to reconcile a payment."""
    try:
        res = payment_service.admin_sync_payment(db, payment_id, admin_user=admin_user)
    except payment_service.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    return AdminPaymentSyncResult(
        payment=_to_admin_detail(db, res["payment"]),
        provider_found=res["provider_found"],
        provider_status=res["provider_status"],
        changed=res["changed"],
        message=res["message"],
    )
