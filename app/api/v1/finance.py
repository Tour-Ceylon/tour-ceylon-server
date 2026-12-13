"""Vendor & Admin Finance API: balances, escrow, bank accounts, payouts, and commission settlements."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, require_role
from app.config.settings import settings
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import UserRole
from app.models.listing import Listing
from app.models.stay import StayProperty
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
    return_url: Optional[str] = Field(default=None, max_length=500)
    cancel_url: Optional[str] = Field(default=None, max_length=500)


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


_LISTING_TYPE_LABELS = {
    "hotel": "Stay",
    "stay": "Stay",
    "safari": "Safari",
    "experience": "Experience",
    "activity": "Experience",
    "tour": "Tour",
    "transfer": "Transfer",
}

_PAYMENT_TYPE_LABELS = {
    "online_earning": "Online Payment",
    "online_refund_reversal": "Online Refund",
    "onsite_commission_due": "Pay at Property",
    "payout_debit": "Bank Payout",
    "commission_settlement_payhere": "Commission Settlement",
    "commission_settlement_bank": "Commission Settlement",
}


def _resolve_vendor_ledger_context(
    db: Session,
    vendor_id: UUID,
    all_rows: List[VendorLedgerEntry],
) -> tuple[Dict[UUID, Dict[str, Optional[str]]], List[Dict[str, Any]]]:
    """Batch-resolve listing title, category (Stay/Safari/Experience), payment type,
    and per-listing earnings breakdown for a vendor's ledger entries.
    """
    inquiry_ids = list(
        {
            r.source_id
            for r in all_rows
            if r.source_type == "booking_inquiry" and r.source_id is not None
        }
    )
    inquiries_by_id: Dict[UUID, BookingInquiry] = {}
    if inquiry_ids:
        for inq in db.query(BookingInquiry).filter(BookingInquiry.id.in_(inquiry_ids)).all():
            inquiries_by_id[inq.id] = inq

    candidate_listing_ids: set[UUID] = set()
    for inq in inquiries_by_id.values():
        for item in (inq.cart_items or []):
            if not isinstance(item, dict):
                continue
            raw_lid = item.get("listing_id") or item.get("listingId")
            if raw_lid:
                try:
                    candidate_listing_ids.add(UUID(str(raw_lid)))
                except (ValueError, TypeError):
                    pass

    listings_by_id: Dict[UUID, Listing] = {}
    stays_by_any_id: Dict[UUID, StayProperty] = {}
    if candidate_listing_ids:
        id_list = list(candidate_listing_ids)
        for lst in db.query(Listing).filter(Listing.id.in_(id_list)).all():
            listings_by_id[lst.id] = lst
        for sp in (
            db.query(StayProperty)
            .filter((StayProperty.id.in_(id_list)) | (StayProperty.listing_id.in_(id_list)))
            .all()
        ):
            stays_by_any_id[sp.id] = sp
            if sp.listing_id:
                stays_by_any_id[sp.listing_id] = sp

    entry_meta: Dict[UUID, Dict[str, Optional[str]]] = {}
    now = finance_svc._now()
    buckets: Dict[tuple[str, str], Dict[str, Any]] = {}

    for row in all_rows:
        listing_id_str: Optional[str] = None
        listing_title: Optional[str] = None
        listing_type: Optional[str] = None
        payment_type = _PAYMENT_TYPE_LABELS.get(row.entry_type, "Adjustment")

        if row.source_type == "booking_inquiry" and row.source_id in inquiries_by_id:
            inq = inquiries_by_id[row.source_id]
            matched_item = None
            # Prefer a cart item belonging to this vendor (important for multi-vendor carts).
            for item in (inq.cart_items or []):
                if not isinstance(item, dict):
                    continue
                raw_lid = item.get("listing_id") or item.get("listingId")
                if not raw_lid:
                    continue
                try:
                    lid = UUID(str(raw_lid))
                except (ValueError, TypeError):
                    continue
                lst = listings_by_id.get(lid)
                sp = stays_by_any_id.get(lid)
                item_vendor = (lst.vendor_id if lst else None) or (sp.vendor_id if sp else None)
                if item_vendor == vendor_id:
                    matched_item = (lid, item, lst, sp)
                    break
                if matched_item is None:
                    matched_item = (lid, item, lst, sp)

            if matched_item is not None:
                lid, item, lst, sp = matched_item
                listing_id_str = str(lst.id if lst else (sp.listing_id or sp.id if sp else lid))
                listing_title = (
                    (lst.title if lst else None)
                    or (sp.name if sp else None)
                    or str(item.get("title") or "Listing")
                )
                if lst is not None:
                    raw_type = str(getattr(lst.listing_type, "value", lst.listing_type) or "").lower()
                    listing_type = _LISTING_TYPE_LABELS.get(raw_type, raw_type.title() or "Listing")
                elif sp is not None or item.get("selected_rooms") or item.get("selectedRooms"):
                    listing_type = "Stay"
                else:
                    ref_upper = (inq.reference or "").upper()
                    if ref_upper.startswith("SAF"):
                        listing_type = "Safari"
                    elif ref_upper.startswith("STY"):
                        listing_type = "Stay"
                    elif ref_upper.startswith("EXP"):
                        listing_type = "Experience"
                    else:
                        listing_type = "Listing"

        entry_meta[row.id] = {
            "listing_id": listing_id_str,
            "listing_title": listing_title,
            "listing_type": listing_type,
            "payment_type": payment_type,
        }

        # Aggregate per-listing revenue & payout breakdown for booking ledger rows
        if row.entry_type in ("online_earning", "online_refund_reversal", "onsite_commission_due") and listing_title:
            cur = (row.currency or "LKR").upper()
            key = (listing_id_str or listing_title, cur)
            b = buckets.get(key)
            if b is None:
                b = {
                    "listing_id": listing_id_str,
                    "listing_title": listing_title,
                    "listing_type": listing_type or "Listing",
                    "currency": cur,
                    "booking_refs": set(),
                    "online_refs": set(),
                    "onsite_refs": set(),
                    "gross_total": Decimal("0"),
                    "net_earning": Decimal("0"),
                    "commission_owed": Decimal("0"),
                    "pending_escrow": Decimal("0"),
                    "available_amount": Decimal("0"),
                }
                buckets[key] = b

            amt = finance_svc._money(row.amount)
            gross = finance_svc._money(row.gross_amount or 0)
            avail_ts = row.available_at if row.available_at.tzinfo else row.available_at.replace(tzinfo=now.tzinfo)
            ref_key = row.booking_reference or str(row.source_id or row.id)

            if row.entry_type == "online_earning":
                b["booking_refs"].add(ref_key)
                b["online_refs"].add(ref_key)
                b["gross_total"] += gross
                b["net_earning"] += amt
                if avail_ts > now:
                    b["pending_escrow"] += amt
                else:
                    b["available_amount"] += amt
            elif row.entry_type == "online_refund_reversal":
                b["gross_total"] -= gross
                b["net_earning"] += amt  # negative
                b["available_amount"] += amt
            elif row.entry_type == "onsite_commission_due":
                b["booking_refs"].add(ref_key)
                b["onsite_refs"].add(ref_key)
                b["gross_total"] += gross
                b["commission_owed"] += abs(amt)

    breakdown: List[Dict[str, Any]] = []
    for b in buckets.values():
        breakdown.append(
            {
                "listing_id": b["listing_id"],
                "listing_title": b["listing_title"],
                "listing_type": b["listing_type"],
                "currency": b["currency"],
                "bookings_count": len(b["booking_refs"]),
                "online_bookings": len(b["online_refs"]),
                "onsite_bookings": len(b["onsite_refs"]),
                "gross_total": float(finance_svc._money(max(Decimal("0"), b["gross_total"]))),
                "net_earning": float(finance_svc._money(b["net_earning"])),
                "commission_owed": float(finance_svc._money(b["commission_owed"])),
                "pending_escrow": float(finance_svc._money(b["pending_escrow"])),
                "available_amount": float(finance_svc._money(max(Decimal("0"), b["available_amount"]))),
            }
        )
    breakdown.sort(key=lambda item: (item["gross_total"], item["bookings_count"]), reverse=True)
    return entry_meta, breakdown


def _serialize_ledger_entry(
    e: VendorLedgerEntry,
    meta: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    now = finance_svc._now()
    avail_ts = e.available_at if e.available_at.tzinfo else e.available_at.replace(tzinfo=now.tzinfo)
    in_escrow = e.entry_type == "online_earning" and avail_ts > now
    info = meta or {}
    return {
        "id": str(e.id),
        "currency": e.currency,
        "entry_type": e.entry_type,
        "payment_type": info.get("payment_type") or _PAYMENT_TYPE_LABELS.get(e.entry_type, "Adjustment"),
        "listing_id": info.get("listing_id"),
        "listing_title": info.get("listing_title"),
        "listing_type": info.get("listing_type"),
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
    vendor_id: Optional[UUID] = Query(default=None),
    listing_id: Optional[UUID] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Live per-currency vendor balances (Pending Escrow, Available, Commission Owed, Paid Out) + ledger.

    Vendors always receive strictly their own ledger.
    Admins previewing a vendor's listing or property may pass `vendor_id` or `listing_id`
    to inspect that listing owner's live ledger in read-only preview mode.
    """
    is_admin = current_user.role == UserRole.ADMIN
    target_user = current_user

    if vendor_id is not None:
        if not is_admin and vendor_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are not permitted to view another vendor's finance summary.",
            )
        if is_admin and vendor_id != current_user.id:
            resolved = db.query(User).filter(User.id == vendor_id).first()
            if not resolved:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor not found.")
            target_user = resolved
    elif listing_id is not None and is_admin:
        # Resolve the owner of the inspected listing or stay property.
        owner_id: Optional[UUID] = None
        sp = (
            db.query(StayProperty)
            .filter((StayProperty.id == listing_id) | (StayProperty.listing_id == listing_id))
            .first()
        )
        if sp and sp.vendor_id:
            owner_id = sp.vendor_id
        else:
            lst = db.query(Listing).filter(Listing.id == listing_id).first()
            if lst and lst.vendor_id:
                owner_id = lst.vendor_id

        if owner_id and owner_id != current_user.id:
            resolved = db.query(User).filter(User.id == owner_id).first()
            if resolved:
                target_user = resolved

    balances = finance_svc.get_vendor_balances(db, target_user.id)
    bank = finance_svc.get_vendor_bank_account(db, target_user.id)
    all_ledger_rows = (
        db.query(VendorLedgerEntry)
        .filter(VendorLedgerEntry.vendor_id == target_user.id)
        .order_by(VendorLedgerEntry.created_at.desc())
        .all()
    )
    entry_meta, listing_breakdown = _resolve_vendor_ledger_context(db, target_user.id, all_ledger_rows)
    ledger_rows = all_ledger_rows[:limit]
    payout_rows = (
        db.query(VendorPayout)
        .filter(VendorPayout.vendor_id == target_user.id)
        .order_by(VendorPayout.created_at.desc())
        .limit(30)
        .all()
    )
    settlement_rows = (
        db.query(VendorCommissionSettlement)
        .filter(VendorCommissionSettlement.vendor_id == target_user.id)
        .order_by(VendorCommissionSettlement.created_at.desc())
        .limit(30)
        .all()
    )
    return {
        "commission_rate_percent": float(finance_svc.get_platform_fee_percent(db)),
        "viewing_vendor": {
            "id": str(target_user.id),
            "name": getattr(target_user, "full_name", None) or target_user.email,
            "email": target_user.email,
            "is_admin_preview": target_user.id != current_user.id,
        },
        "balances": balances,
        "bank_account": _serialize_bank(bank),
        "listing_breakdown": listing_breakdown,
        "ledger": [_serialize_ledger_entry(r, entry_meta.get(r.id)) for r in ledger_rows],
        "payouts": [_serialize_payout(p, target_user) for p in payout_rows],
        "settlements": [_serialize_settlement(s, target_user) for s in settlement_rows],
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


def _is_allowed_portal_url(url: Optional[str]) -> bool:
    """Allow only http(s) URLs belonging to configured portal/client origins or localhost."""
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1"):
        return True
    allowed_origins = [
        str(settings.ADMIN_APP_URL),
        str(settings.CLIENT_APP_URL),
        *[str(o) for o in (settings.ADDITIONAL_CORS_ORIGINS or [])],
    ]
    target_origin = f"{parsed.scheme}://{parsed.netloc}".rstrip("/").lower()
    return any(target_origin == o.rstrip("/").lower() for o in allowed_origins if o)


def _resolve_portal_settlement_urls(
    request: Request,
    settlement_ref: str,
    requested_return: Optional[str],
    requested_cancel: Optional[str],
) -> tuple[str, str]:
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if not _is_allowed_portal_url(origin):
        origin = str(settings.ADMIN_APP_URL).rstrip("/")

    default_return = f"{origin}/hotel/finance?settlement_ref={settlement_ref}&payment_status=returned"
    default_cancel = f"{origin}/hotel/finance?settlement_ref={settlement_ref}&payment_status=cancelled"

    return_url = requested_return.strip() if _is_allowed_portal_url(requested_return) else default_return
    cancel_url = requested_cancel.strip() if _is_allowed_portal_url(requested_cancel) else default_cancel
    return return_url, cancel_url


@router.post("/vendor/settle-commission/payhere")
def start_payhere_commission_settlement(
    body: PayHereSettlementBody,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Create a PayHere instant-checkout session so a vendor can pay owed commission online."""
    settlement = finance_svc.create_payhere_commission_settlement(
        db, current_user, currency=body.currency, amount=body.amount
    )
    return_url, cancel_url = _resolve_portal_settlement_urls(
        request,
        settlement.reference,
        body.return_url,
        body.cancel_url,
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
            return_url=return_url,
            cancel_url=cancel_url,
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
