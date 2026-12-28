"""Vendor & Admin Finance API: balances, escrow, bank accounts, payouts, and commission settlements."""
from __future__ import annotations

from collections import defaultdict
import csv
from datetime import datetime
from decimal import Decimal
import hashlib
import io
import os
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db, require_role
from app.config.settings import settings
from app.integrations import storage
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
    bank_reference: Optional[str] = Field(default=None, max_length=120)
    transfer_date: Optional[str] = Field(default=None, max_length=16)
    receipt_url: Optional[str] = Field(default=None, max_length=500)
    receipt_sha256: Optional[str] = Field(default=None, max_length=64)
    notes: Optional[str] = Field(default=None, max_length=1000)


class AdminCreatePayoutBody(BaseModel):
    vendor_id: UUID
    currency: str = Field(default="LKR", min_length=3, max_length=3)
    amount: Optional[Decimal] = Field(default=None, gt=0)
    notes: Optional[str] = Field(default=None, max_length=1000)


class AdminMarkPayoutPaidBody(BaseModel):
    bank_reference: str = Field(..., min_length=2, max_length=120)
    receipt_url: Optional[str] = Field(default=None, max_length=500)
    receipt_sha256: Optional[str] = Field(default=None, max_length=64)
    notes: Optional[str] = Field(default=None, max_length=1000)


class AdminReviewSettlementBody(BaseModel):
    approve: bool
    verified_amount: Optional[Decimal] = Field(default=None, gt=0)
    bank_reference: Optional[str] = Field(default=None, max_length=120)
    notes: Optional[str] = Field(default=None, max_length=1000)


class AdminCancelPayoutBody(BaseModel):
    reason: Optional[str] = Field(default="Cancelled by admin", max_length=400)


class AdminLedgerAdjustmentBody(BaseModel):
    vendor_id: UUID
    currency: str = Field(default="LKR", min_length=3, max_length=3)
    amount: Decimal
    reason: str = Field(..., min_length=3, max_length=240)
    booking_reference: Optional[str] = Field(default=None, max_length=64)


def _company_bank_account_info() -> Optional[Dict[str, str]]:
    """Company bank account details shown to vendors when submitting commission bank deposits.
    Returns None unless COMPANY_BANK_ACCOUNT_NUMBER is explicitly configured in the environment
    so placeholder bank numbers are never displayed in production.
    """
    account_number = (os.getenv("COMPANY_BANK_ACCOUNT_NUMBER") or "").strip()
    bank_name = (os.getenv("COMPANY_BANK_NAME") or "").strip()
    if not account_number or not bank_name:
        return None
    return {
        "bank_name": bank_name,
        "branch_name": (os.getenv("COMPANY_BANK_BRANCH") or "").strip(),
        "account_holder_name": (os.getenv("COMPANY_BANK_ACCOUNT_NAME") or "Travel Ready Tours (Pvt) Ltd").strip(),
        "account_number": account_number,
        "swift_code": (os.getenv("COMPANY_BANK_SWIFT") or "").strip(),
    }


_ALLOWED_SLIP_CONTENT_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "application/pdf",
}
_MAX_SLIP_BYTES = 10 * 1024 * 1024  # 10 MB


_SLIP_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "application/pdf": "pdf",
}


def _store_slip(file: UploadFile, file_bytes: bytes, direction: str, vendor_id: UUID, error_label: str) -> dict:
    """Upload a validated slip to R2 and return its public URL plus the folder (key prefix) it lives in."""
    content_type = (file.content_type or "").split(";")[0].strip().lower()
    key = storage.build_finance_slip_key(direction, vendor_id, _SLIP_EXTENSIONS.get(content_type, "bin"))
    try:
        stored = storage.put(file_bytes, key, content_type)
    except storage.StorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not upload {error_label} right now: {exc}",
        ) from exc
    return {"url": stored.url, "key": stored.key, "folder": stored.key.rsplit("/", 1)[0]}


def _validate_and_hash_slip_upload(upload: UploadFile) -> tuple[bytes, str, str]:
    """Validate an uploaded bank slip (JPG/PNG/WebP/PDF via magic bytes, <=10MB) and compute SHA-256."""
    ct = (upload.content_type or "").split(";")[0].strip().lower()
    if ct not in _ALLOWED_SLIP_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unsupported slip file type. Please upload a JPG, PNG, WebP, or PDF file.",
        )
    file_bytes = upload.file.read(_MAX_SLIP_BYTES + 1)
    if not file_bytes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Uploaded bank slip file is empty.",
        )
    if len(file_bytes) > _MAX_SLIP_BYTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Bank slip file exceeds the 10 MB limit.",
        )
    is_valid_magic = (
        file_bytes.startswith(b"\xff\xd8\xff")
        or file_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or file_bytes.startswith(b"%PDF-")
        or (len(file_bytes) >= 12 and file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP")
    )
    if not is_valid_magic:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="File content does not match a valid JPEG, PNG, WebP, or PDF receipt.",
        )
    sha256_hex = hashlib.sha256(file_bytes).hexdigest()
    return file_bytes, sha256_hex, (upload.filename or "bank-slip")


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
    "refund_reversal": "Online Refund",
    "online_refund_reversal": "Online Refund",
    "chargeback_reversal": "Chargeback Reversal",
    "onsite_commission_due": "Pay at Property",
    "payout_debit": "Bank Payout",
    "commission_settlement_payhere": "Commission Settlement",
    "commission_settlement_bank": "Commission Settlement",
    "manual_adjustment": "Manual Adjustment",
}


def require_approved_vendor_or_admin(current_user: User = Depends(get_current_user)) -> User:
    role_val = getattr(current_user.role, "value", current_user.role)
    role_upper = str(role_val or "").strip().upper()
    if role_upper == UserRole.ADMIN.value:
        return current_user
    if role_upper == UserRole.VENDOR.value:
        if (getattr(current_user, "vendor_status", None) or "").strip().lower() != "approved":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Vendor account must be approved.",
            )
        return current_user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Forbidden: Vendor or Admin role required.",
    )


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
        if row.entry_type in ("online_earning", "refund_reversal", "online_refund_reversal", "chargeback_reversal", "onsite_commission_due") and listing_title:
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
            elif row.entry_type in ("refund_reversal", "online_refund_reversal", "chargeback_reversal"):
                b["gross_total"] -= gross
                b["net_earning"] += amt  # negative
                if avail_ts > now:
                    b["pending_escrow"] += amt
                else:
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
                "pending_escrow": float(finance_svc._money(max(Decimal("0"), b["pending_escrow"]))),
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
        "receipt_url": getattr(p, "receipt_url", None),
        "receipt_sha256": getattr(p, "receipt_sha256", None),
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
        "transfer_date": getattr(s, "transfer_date", None),
        "receipt_url": s.receipt_url,
        "receipt_sha256": getattr(s, "receipt_sha256", None),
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
    current_user: User = Depends(require_approved_vendor_or_admin),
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
    from app.services.ota_lifecycle_service import compute_vendor_commission_aging

    return {
        "commission_rate_percent": float(finance_svc.get_platform_fee_percent(db)),
        "company_bank_account": _company_bank_account_info(),
        "viewing_vendor": {
            "id": str(target_user.id),
            "name": getattr(target_user, "full_name", None) or target_user.email,
            "email": target_user.email,
            "is_admin_preview": target_user.id != current_user.id,
        },
        "balances": balances,
        "commission_enforcement": compute_vendor_commission_aging(db, target_user.id),
        "bank_account": _serialize_bank(bank),
        "listing_breakdown": listing_breakdown,
        "ledger": [_serialize_ledger_entry(r, entry_meta.get(r.id)) for r in ledger_rows],
        "payouts": [_serialize_payout(p, target_user) for p in payout_rows],
        "settlements": [_serialize_settlement(s, target_user) for s in settlement_rows],
    }


@router.get("/vendor/bank-account")
def get_vendor_bank_account(
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
):
    return {"bank_account": _serialize_bank(finance_svc.get_vendor_bank_account(db, current_user.id))}


@router.put("/vendor/bank-account")
def upsert_vendor_bank_account(
    body: BankAccountUpsertBody,
    current_user: User = Depends(require_approved_vendor_or_admin),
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
    if host in ("localhost", "127.0.0.1") and settings.ENV != "production":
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
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Create a PayHere instant-checkout session so a vendor can pay owed commission online."""
    from app.payments.repository import PaymentRepository

    clean_key = (idempotency_key or "").strip()[:128] or None
    settlement = None
    if clean_key:
        existing_payment = PaymentRepository(db).get_by_idempotency_key(clean_key)
        if existing_payment is not None:
            if existing_payment.target_type != TargetType.VENDOR_SETTLEMENT.value:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key was already used for a different payment.",
                )
            existing_settlement = db.get(VendorCommissionSettlement, existing_payment.target_id)
            if existing_settlement is None or existing_settlement.vendor_id != current_user.id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key belongs to another settlement.",
                )
            settlement = existing_settlement

    if settlement is None:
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
            idempotency_key=clean_key,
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


@router.post("/vendor/settle-commission/upload-slip", status_code=status.HTTP_201_CREATED)
def upload_incoming_commission_slip(
    file: UploadFile = File(...),
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
):
    """Upload an INCOMING bank deposit slip (vendor -> Travel Ready Tours commission payment).

    Stored in R2 under `{STORAGE_KEY_PREFIX}/finance-slips/incoming/{YYYY-MM}/{vendor_id}/`
    and checked via SHA-256 fingerprint to prevent reusing an old bank slip.
    """
    file_bytes, sha256_hex, filename = _validate_and_hash_slip_upload(file)

    dup_file = (
        db.query(VendorCommissionSettlement)
        .filter(
            VendorCommissionSettlement.receipt_sha256 == sha256_hex,
            VendorCommissionSettlement.status.in_(("submitted", "verified", "paid")),
        )
        .first()
    )
    if dup_file is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This bank slip image/PDF was already submitted under {dup_file.reference}. Please upload the slip for your new transfer.",
        )

    uploaded = _store_slip(file, file_bytes, "incoming", current_user.id, "bank slip")

    return {
        "receipt_url": uploaded["url"],
        "receipt_sha256": sha256_hex,
        "filename": filename,
        "folder": uploaded["folder"],
        "key": uploaded["key"],
        "direction": "incoming",
    }


@router.post("/vendor/settle-commission/bank-deposit", status_code=status.HTTP_201_CREATED)
def submit_bank_deposit_commission_settlement(
    body: BankDepositSettlementBody,
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
):
    """Vendor submits a bank deposit reference / receipt URL for staff verification."""
    settlement = finance_svc.submit_bank_deposit_settlement(
        db,
        current_user,
        currency=body.currency,
        amount=body.amount,
        bank_reference=body.bank_reference,
        transfer_date=body.transfer_date,
        receipt_url=body.receipt_url,
        receipt_sha256=body.receipt_sha256,
        notes=body.notes,
    )
    if current_user.email:
        from app.integrations.email_provider import email_provider
        from app.services.ota_lifecycle_service import _run_bg

        _run_bg(
            email_provider.send_vendor_bank_slip_submitted_emails,
            vendor_email=current_user.email,
            vendor_name=current_user.company_name or current_user.full_name or current_user.email,
            reference=settlement.reference,
            amount=float(settlement.amount),
            currency=settlement.currency,
            bank_reference=settlement.bank_reference or "Uploaded Slip",
            receipt_url=settlement.receipt_url,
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
    if vendor and vendor.email:
        from app.integrations.email_provider import email_provider
        from app.services.ota_lifecycle_service import _run_bg

        _run_bg(
            email_provider.send_vendor_payout_paid_email,
            vendor_email=vendor.email,
            vendor_name=vendor.company_name or vendor.full_name or vendor.email,
            payout_reference=payout.reference,
            amount=float(payout.amount),
            currency=payout.currency,
            bank_reference=payout.bank_reference,
            receipt_url=payout.receipt_url,
            notes=payout.notes,
        )
    return {"payout": _serialize_payout(payout, vendor)}


@router.post("/admin/payouts/upload-slip", status_code=status.HTTP_201_CREATED)
def upload_outgoing_payout_slip(
    vendor_id: UUID = Form(...),
    file: UploadFile = File(...),
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """Upload an OUTGOING CEFT payout slip (Travel Ready Tours -> vendor bank transfer).

    Stored separately in R2 under `{STORAGE_KEY_PREFIX}/finance-slips/outgoing/{YYYY-MM}/{vendor_id}/`.
    """
    vendor = db.get(User, vendor_id)
    if vendor is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor not found.")

    file_bytes, sha256_hex, filename = _validate_and_hash_slip_upload(file)
    dup_file = (
        db.query(VendorPayout)
        .filter(
            VendorPayout.receipt_sha256 == sha256_hex,
            VendorPayout.status == "paid",
        )
        .first()
    )
    if dup_file is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This exact payout slip file was already recorded on payout {dup_file.reference}.",
        )
    uploaded = _store_slip(file, file_bytes, "outgoing", vendor_id, "payout slip")

    return {
        "receipt_url": uploaded["url"],
        "receipt_sha256": sha256_hex,
        "filename": filename,
        "folder": uploaded["folder"],
        "key": uploaded["key"],
        "direction": "outgoing",
    }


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
        receipt_url=body.receipt_url,
        receipt_sha256=body.receipt_sha256,
        notes=body.notes,
    )
    vendor = db.get(User, payout.vendor_id)
    if vendor and vendor.email:
        from app.integrations.email_provider import email_provider
        from app.services.ota_lifecycle_service import _run_bg

        _run_bg(
            email_provider.send_vendor_payout_paid_email,
            vendor_email=vendor.email,
            vendor_name=vendor.company_name or vendor.full_name or vendor.email,
            payout_reference=payout.reference,
            amount=float(payout.amount),
            currency=payout.currency,
            bank_reference=payout.bank_reference,
            receipt_url=payout.receipt_url,
            notes=payout.notes,
        )
    return {"payout": _serialize_payout(payout, vendor)}


@router.patch("/admin/payouts/{payout_id}/cancel")
def cancel_admin_payout(
    payout_id: UUID,
    body: AdminCancelPayoutBody,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """Cancel a pending/processing payout and unlock the vendor's available balance."""
    payout = finance_svc.cancel_admin_payout(db, payout_id, admin_user, reason=body.reason)
    vendor = db.get(User, payout.vendor_id)
    if vendor and vendor.email:
        from app.integrations.email_provider import email_provider
        from app.services.ota_lifecycle_service import _run_bg

        _run_bg(
            email_provider.send_vendor_payout_paid_email,
            vendor_email=vendor.email,
            vendor_name=vendor.company_name or vendor.full_name or vendor.email,
            payout_reference=payout.reference,
            amount=float(payout.amount),
            currency=payout.currency,
            bank_reference=payout.bank_reference,
            receipt_url=payout.receipt_url,
            notes=payout.notes,
        )
    return {"payout": _serialize_payout(payout, vendor)}


@router.post("/admin/ledger/adjustments", status_code=status.HTTP_201_CREATED)
def create_admin_ledger_adjustment(
    body: AdminLedgerAdjustmentBody,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """Post an audited manual credit (+) or debit (-) ledger adjustment for a vendor."""
    entry = finance_svc.create_manual_ledger_adjustment(
        db,
        vendor_id=body.vendor_id,
        currency=body.currency,
        amount=body.amount,
        reason=body.reason,
        admin_user=admin_user,
        booking_reference=body.booking_reference,
    )
    return {"entry": _serialize_ledger_entry(entry)}


@router.get("/admin/export/ledger.csv", dependencies=[Depends(require_role([UserRole.ADMIN]))])
def export_admin_ledger_csv(
    vendor_id: Optional[UUID] = Query(default=None),
    currency: Optional[str] = Query(default=None),
    date_from: Optional[datetime] = Query(default=None),
    date_to: Optional[datetime] = Query(default=None),
    db: Session = Depends(get_db),
):
    """Export platform vendor ledger entries as CSV for accounting & tax reconciliation."""
    q = db.query(VendorLedgerEntry)
    if vendor_id is not None:
        q = q.filter(VendorLedgerEntry.vendor_id == vendor_id)
    if currency:
        q = q.filter(VendorLedgerEntry.currency == currency.strip().upper())
    if date_from is not None:
        q = q.filter(VendorLedgerEntry.created_at >= date_from)
    if date_to is not None:
        q = q.filter(VendorLedgerEntry.created_at <= date_to)
    rows = q.order_by(VendorLedgerEntry.created_at.desc()).limit(10000).all()
    vids = {r.vendor_id for r in rows}
    umap = {u.id: u for u in db.query(User).filter(User.id.in_(vids)).all()} if vids else {}

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "created_at",
        "vendor_id",
        "vendor_name",
        "vendor_email",
        "booking_reference",
        "entry_type",
        "currency",
        "gross_amount",
        "commission_rate",
        "net_amount",
        "available_at",
        "description",
    ])
    for r in rows:
        u = umap.get(r.vendor_id)
        writer.writerow([
            r.created_at.isoformat() if r.created_at else "",
            str(r.vendor_id),
            (getattr(u, "full_name", None) or "") if u else "",
            (getattr(u, "email", None) or "") if u else "",
            r.booking_reference or "",
            r.entry_type,
            r.currency,
            f"{r.gross_amount:.2f}" if r.gross_amount is not None else "",
            f"{r.commission_rate:.2f}" if r.commission_rate is not None else "",
            f"{r.amount:.2f}",
            r.available_at.isoformat() if r.available_at else "",
            r.description or "",
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=tour-ceylon-ledger.csv"},
    )


@router.get("/admin/payouts/export-ceft.csv", dependencies=[Depends(require_role([UserRole.ADMIN]))])
def export_admin_ceft_payouts_csv(
    status_filter: str = Query(default="pending"),
    db: Session = Depends(get_db),
):
    """Export pending/selected vendor payouts in Sri Lankan CEFT bank-batch CSV format."""
    q = db.query(VendorPayout)
    if status_filter and status_filter != "all":
        q = q.filter(VendorPayout.status == status_filter)
    payouts = q.order_by(VendorPayout.created_at.asc()).limit(1000).all()
    vids = {p.vendor_id for p in payouts}
    umap = {u.id: u for u in db.query(User).filter(User.id.in_(vids)).all()} if vids else {}

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "payout_reference",
        "status",
        "vendor_name",
        "vendor_email",
        "currency",
        "amount",
        "beneficiary_name",
        "bank_name",
        "branch_name",
        "account_number",
        "swift_code",
        "bank_reference",
        "created_at",
    ])
    for p in payouts:
        u = umap.get(p.vendor_id)
        snap = p.bank_snapshot if isinstance(p.bank_snapshot, dict) else {}
        writer.writerow([
            p.reference,
            p.status,
            (getattr(u, "full_name", None) or "") if u else "",
            (getattr(u, "email", None) or "") if u else "",
            p.currency,
            f"{p.amount:.2f}",
            snap.get("account_holder_name", ""),
            snap.get("bank_name", ""),
            snap.get("branch_name", ""),
            snap.get("account_number", ""),
            snap.get("swift_code", ""),
            p.bank_reference or "",
            p.created_at.isoformat() if p.created_at else "",
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=tour-ceylon-ceft-payouts.csv"},
    )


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
        verified_amount=body.verified_amount,
        bank_reference=body.bank_reference,
        notes=body.notes,
    )
    vendor = db.get(User, settlement.vendor_id)
    if vendor and vendor.email:
        from app.integrations.email_provider import email_provider
        from app.services.ota_lifecycle_service import _run_bg

        _run_bg(
            email_provider.send_vendor_bank_slip_reviewed_email,
            vendor_email=vendor.email,
            vendor_name=vendor.company_name or vendor.full_name or vendor.email,
            reference=settlement.reference,
            amount=float(settlement.amount),
            currency=settlement.currency,
            approved=body.approve,
            notes=body.notes,
        )
    return {"settlement": _serialize_settlement(settlement, vendor)}
