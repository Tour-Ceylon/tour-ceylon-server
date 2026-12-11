"""Vendor & Admin Finance API: balances, escrow, bank accounts, payouts, and commission settlements."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, require_role
from app.models.enum import UserRole
from app.models.user import User
from app.models.vendor_finance import (
    VendorCommissionSettlement,
    VendorLedgerEntry,
    VendorPayout,
)
from app.payments import service as payment_service
from app.payments.constants import TargetType
from app.services import vendor_finance_service as finance_svc

router = APIRouter()


# ── Schemas ──────────────────────────────────────────────────────────────────


class BankAccountUpsertBody(BaseModel):
    bank_name: str = Field(..., min_length=2, max_length=120)
    branch_name: str = Field(..., min_length=1, max_length=120)
    account_holder_name: str = Field(..., min_length=2, max_length=160)
    account_number: str = Field(..., min_length=4, max_length=64)
    swift_code: Optional[str] = Field(default=None, max_length=32)
    notes: Optional[str] = Field(default=None, max_length=500)


class PayHereSettlementBody(BaseModel):
    currency: str = Field(default="LKR", min_length=3, max_length=3)
    amount: Optional[Decimal] = Field(default=None, gt=0)


class BankDepositSettlementBody(BaseModel):
    currency: str = Field(default="LKR", min_length=3, max_length=3)
    amount: Decimal = Field(..., gt=0)
    bank_reference: str = Field(..., min_length=2, max_length=120)
    receipt_url: Optional[str] = Field(default=None, max_length=500)
    notes: Optional[str] = Field(default=None, max_length=1000)


class AdminCreatePayoutBody(BaseModel):
    vendor_id: UUID
    currency: str = Field(default="LKR", min_length=3, max_length=3)
    amount: Optional[Decimal] = Field(default=None, gt=0)
    notes: Optional[str] = Field(default=None, max_length=1000)


class AdminMarkPayoutPaidBody(BaseModel):
    bank_reference: str = Field(..., min_length=2, max_length=120)
    notes: Optional[str] = Field(default=None, max_length=1000)


class AdminReviewSettlementBody(BaseModel):
    approve: bool
    notes: Optional[str] = Field(default=None, max_length=1000)


def _serialize_bank(b) -> Optional[Dict[str, Any]]:
    if b is None:
        return None
    return {
        "id": str(b.id),
        "bank_name": b.bank_name,
        "branch_name": b.branch_name,
        "account_holder_name": b.account_holder_name,
        "account_number": b.account_number,
        "swift_code": b.swift_code,
        "notes": b.notes,
        "updated_at": b.updated_at.isoformat() if b.updated_at else None,
    }


def _serialize_ledger_entry(e: VendorLedgerEntry) -> Dict[str, Any]:
    now = finance_svc._now()
    avail_ts = e.available_at if e.available_at.tzinfo else e.available_at.replace(tzinfo=now.tzinfo)
    in_escrow = e.entry_type == "online_earning" and avail_ts > now
    return {
        "id": str(e.id),
        "currency": e.currency,
        "entry_type": e.entry_type,
        "amount": float(e.amount),
        "gross_amount": float(e.gross_amount) if e.gross_amount is not None else None,
        "commission_rate": float(e.commission_rate) if e.commission_rate is not None else None,
        "booking_reference": e.booking_reference,
        "status": "escrow" if in_escrow else "available",
        "available_at": e.available_at.isoformat() if e.available_at else None,
        "description": e.description,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }


def _serialize_payout(p: VendorPayout, vendor: Optional[User] = None) -> Dict[str, Any]:
    return {
        "id": str(p.id),
        "reference": p.reference,
        "vendor_id": str(p.vendor_id),
        "vendor_name": (getattr(vendor, "full_name", None) or getattr(vendor, "email", "Vendor")) if vendor else "Vendor",
        "vendor_email": getattr(vendor, "email", None) if vendor else None,
        "currency": p.currency,
        "amount": float(p.amount),
        "status": p.status,
        "bank_snapshot": p.bank_snapshot,
        "bank_reference": p.bank_reference,
        "notes": p.notes,
        "paid_at": p.paid_at.isoformat() if p.paid_at else None,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _serialize_settlement(s: VendorCommissionSettlement, vendor: Optional[User] = None) -> Dict[str, Any]:
    return {
        "id": str(s.id),
        "reference": s.reference,
        "vendor_id": str(s.vendor_id),
        "vendor_name": (getattr(vendor, "full_name", None) or getattr(vendor, "email", "Vendor")) if vendor else "Vendor",
        "vendor_email": getattr(vendor, "email", None) if vendor else None,
        "currency": s.currency,
        "amount": float(s.amount),
        "method": s.method,
        "status": s.status,
        "bank_reference": s.bank_reference,
        "receipt_url": s.receipt_url,
        "notes": s.notes,
        "paid_at": s.paid_at.isoformat() if s.paid_at else None,
        "reviewed_at": s.reviewed_at.isoformat() if s.reviewed_at else None,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


# ── Vendor Endpoints ─────────────────────────────────────────────────────────


@router.get("/vendor/summary")
def get_vendor_finance_summary(
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Live per-currency vendor balances (Pending Escrow, Available, Commission Owed, Paid Out) + ledger."""
    balances = finance_svc.get_vendor_balances(db, current_user.id)
    bank = finance_svc.get_vendor_bank_account(db, current_user.id)
    ledger_rows = (
        db.query(VendorLedgerEntry)
        .filter(VendorLedgerEntry.vendor_id == current_user.id)
        .order_by(VendorLedgerEntry.created_at.desc())
        .limit(limit)
        .all()
    )
    payout_rows = (
        db.query(VendorPayout)
        .filter(VendorPayout.vendor_id == current_user.id)
        .order_by(VendorPayout.created_at.desc())
        .limit(30)
        .all()
    )
    settlement_rows = (
        db.query(VendorCommissionSettlement)
        .filter(VendorCommissionSettlement.vendor_id == current_user.id)
        .order_by(VendorCommissionSettlement.created_at.desc())
        .limit(30)
        .all()
    )
    return {
        "commission_rate_percent": float(finance_svc.get_platform_fee_percent(db)),
        "balances": balances,
        "bank_account": _serialize_bank(bank),
        "ledger": [_serialize_ledger_entry(r) for r in ledger_rows],
        "payouts": [_serialize_payout(p, current_user) for p in payout_rows],
        "settlements": [_serialize_settlement(s, current_user) for s in settlement_rows],
    }


@router.get("/vendor/bank-account")
def get_vendor_bank_account(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {"bank_account": _serialize_bank(finance_svc.get_vendor_bank_account(db, current_user.id))}


@router.put("/vendor/bank-account")
def upsert_vendor_bank_account(
    body: BankAccountUpsertBody,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    acct = finance_svc.upsert_vendor_bank_account(db, current_user.id, body.model_dump())
    return {"bank_account": _serialize_bank(acct)}


@router.post("/vendor/settle-commission/payhere")
def start_payhere_commission_settlement(
    body: PayHereSettlementBody,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Create a PayHere instant-checkout session so a vendor can pay owed commission online."""
    settlement = finance_svc.create_payhere_commission_settlement(
        db, current_user, currency=body.currency, amount=body.amount
    )
    try:
        payment, instructions = payment_service.initiate_checkout(
            db,
            target_type=TargetType.VENDOR_SETTLEMENT.value,
            target_id=settlement.id,
            user=current_user,
            booking_reference=settlement.reference,
            customer_email=current_user.email,
            expected_amount=settlement.amount,
            idempotency_key=idempotency_key,
        )
    except payment_service.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    return {
        "settlement": _serialize_settlement(settlement, current_user),
        "checkout": {
            "payment_id": str(payment.id),
            "order_id": payment.order_id,
            "url": instructions.url,
            "method": instructions.method,
            "fields": instructions.fields,
            "amount": float(payment.amount),
            "currency": payment.currency,
        },
    }


@router.post("/vendor/settle-commission/bank-deposit", status_code=status.HTTP_201_CREATED)
def submit_bank_deposit_commission_settlement(
    body: BankDepositSettlementBody,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Vendor submits a bank deposit reference / receipt URL for staff verification."""
    settlement = finance_svc.submit_bank_deposit_settlement(
        db,
        current_user,
        currency=body.currency,
        amount=body.amount,
        bank_reference=body.bank_reference,
        receipt_url=body.receipt_url,
        notes=body.notes,
    )
    return {"settlement": _serialize_settlement(settlement, current_user)}


# ── Admin Endpoints ──────────────────────────────────────────────────────────


@router.get("/admin/overview", dependencies=[Depends(require_role([UserRole.ADMIN]))])
def get_admin_finance_overview(db: Session = Depends(get_db)):
    return finance_svc.get_admin_finance_overview(db)


@router.get("/admin/payouts", dependencies=[Depends(require_role([UserRole.ADMIN]))])
def list_admin_payouts(
    status_filter: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    q = db.query(VendorPayout)
    if status_filter and status_filter != "all":
        q = q.filter(VendorPayout.status == status_filter)
    payouts = q.order_by(VendorPayout.created_at.desc()).limit(200).all()
    vendor_ids = {p.vendor_id for p in payouts}
    users = db.query(User).filter(User.id.in_(vendor_ids)).all() if vendor_ids else []
    umap = {u.id: u for u in users}
    return {"payouts": [_serialize_payout(p, umap.get(p.vendor_id)) for p in payouts]}


@router.post("/admin/payouts", dependencies=[Depends(require_role([UserRole.ADMIN]))], status_code=status.HTTP_201_CREATED)
def create_admin_payout(body: AdminCreatePayoutBody, db: Session = Depends(get_db)):
    payout = finance_svc.create_admin_payout(
        db,
        vendor_id=body.vendor_id,
        currency=body.currency,
        amount=body.amount,
        notes=body.notes,
    )
    vendor = db.get(User, payout.vendor_id)
    return {"payout": _serialize_payout(payout, vendor)}


@router.patch("/admin/payouts/{payout_id}/mark-paid")
def mark_admin_payout_paid(
    payout_id: UUID,
    body: AdminMarkPayoutPaidBody,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    payout = finance_svc.mark_payout_paid(
        db,
        payout_id,
        admin_user,
        bank_reference=body.bank_reference,
        notes=body.notes,
    )
    vendor = db.get(User, payout.vendor_id)
    return {"payout": _serialize_payout(payout, vendor)}


@router.get("/admin/settlements", dependencies=[Depends(require_role([UserRole.ADMIN]))])
def list_admin_settlements(
    status_filter: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    q = db.query(VendorCommissionSettlement)
    if status_filter and status_filter != "all":
        q = q.filter(VendorCommissionSettlement.status == status_filter)
    rows = q.order_by(VendorCommissionSettlement.created_at.desc()).limit(200).all()
    vendor_ids = {s.vendor_id for s in rows}
    users = db.query(User).filter(User.id.in_(vendor_ids)).all() if vendor_ids else []
    umap = {u.id: u for u in users}
    return {"settlements": [_serialize_settlement(s, umap.get(s.vendor_id)) for s in rows]}


@router.patch("/admin/settlements/{settlement_id}/review")
def review_admin_settlement(
    settlement_id: UUID,
    body: AdminReviewSettlementBody,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """Staff approves or rejects a vendor's submitted bank deposit commission receipt."""
    settlement = finance_svc.review_bank_deposit_settlement(
        db,
        settlement_id,
        admin_user,
        approve=body.approve,
        notes=body.notes,
    )
    vendor = db.get(User, settlement.vendor_id)
    return {"settlement": _serialize_settlement(settlement, vendor)}
