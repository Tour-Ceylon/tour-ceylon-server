"""Vendor Finance Service: immutable ledger, 24h post-check-in escrow, on-site collection,
commission settlements (PayHere online + bank deposit receipt), and admin CEFT payouts.
"""
from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.admin_dashboard import AdminSettings
from app.models.booking import Booking
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import InquiryStatus, PaymentMethod, PaymentTransactionStatus
from app.models.listing import Listing
from app.models.stay import StayProperty
from app.models.user import User
from app.models.vendor_finance import (
    VendorBankAccount,
    VendorCommissionSettlement,
    VendorLedgerEntry,
    VendorPayout,
)

logger = logging.getLogger("app.vendor_finance")

TWO_DP = Decimal("0.01")
DEFAULT_COMMISSION_PERCENT = Decimal("15.00")
ESCROW_HOLD_HOURS_AFTER_START = 24


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _money(val: Decimal | float | int | str) -> Decimal:
    return Decimal(str(val)).quantize(TWO_DP, rounding=ROUND_HALF_UP)


def get_platform_fee_percent(db: Session) -> Decimal:
    """Read configured platform commission % from admin_settings (default 15%)."""
    try:
        row = db.query(AdminSettings).filter(AdminSettings.setting_key == "platform_fee_percent").first()
        if row and row.setting_value is not None:
            raw = row.setting_value
            val = raw.get("value", raw) if isinstance(raw, dict) else raw
            pct = _money(val)
            if Decimal("0") <= pct <= Decimal("50"):
                return pct
    except Exception as exc:
        logger.warning("Could not read platform_fee_percent, using default 15%%: %s", exc)
    return DEFAULT_COMMISSION_PERCENT


def resolve_inquiry_vendor_shares(db: Session, inquiry: BookingInquiry, gross_total: Decimal) -> List[tuple[UUID, Decimal]]:
    """Resolve owning vendor(s) for an inquiry and split gross_total proportionally across cart items."""
    cart_items = inquiry.cart_items or []
    weights_by_vendor: dict[UUID, Decimal] = defaultdict(lambda: Decimal("0"))

    for item in cart_items:
        if not isinstance(item, dict):
            continue
        raw_lid = item.get("listing_id") or item.get("listingId")
        if not raw_lid:
            continue
        try:
            lid = UUID(str(raw_lid))
        except ValueError:
            continue

        vendor_id: Optional[UUID] = None
        listing = db.query(Listing.vendor_id).filter(Listing.id == lid).first()
        if listing and listing[0]:
            vendor_id = listing[0]
        else:
            prop = db.query(StayProperty.vendor_id).filter(
                (StayProperty.id == lid) | (StayProperty.listing_id == lid)
            ).first()
            if prop and prop[0]:
                vendor_id = prop[0]

        if vendor_id is None:
            continue

        try:
            line_price = Decimal(str(item.get("price") or 0))
            qty = Decimal(str(item.get("travel_count") or item.get("travelCount") or 1))
            weight = max(Decimal("1"), line_price * qty)
        except Exception:
            weight = Decimal("1")
        weights_by_vendor[vendor_id] += weight

    if not weights_by_vendor:
        return []

    total_weight = sum(weights_by_vendor.values())
    if total_weight <= 0:
        equal = _money(gross_total / len(weights_by_vendor))
        return [(vid, equal) for vid in weights_by_vendor]

    shares: List[tuple[UUID, Decimal]] = []
    allocated = Decimal("0")
    vendor_list = list(weights_by_vendor.items())
    for idx, (vid, weight) in enumerate(vendor_list):
        if idx == len(vendor_list) - 1:
            part = _money(gross_total - allocated)
        else:
            part = _money(gross_total * weight / total_weight)
            allocated += part
        shares.append((vid, part))
    return shares


def _insert_ledger_idempotent(db: Session, entry: VendorLedgerEntry) -> Optional[VendorLedgerEntry]:
    """Insert an immutable ledger entry; silently skip if the exact (vendor, source, entry_type) already exists."""
    existing = (
        db.query(VendorLedgerEntry)
        .filter(
            VendorLedgerEntry.vendor_id == entry.vendor_id,
            VendorLedgerEntry.source_type == entry.source_type,
            VendorLedgerEntry.source_id == entry.source_id,
            VendorLedgerEntry.entry_type == entry.entry_type,
        )
        .first()
    )
    if existing is not None:
        return existing

    try:
        with db.begin_nested():
            db.add(entry)
            db.flush()
        return entry
    except IntegrityError:
        return (
            db.query(VendorLedgerEntry)
            .filter(
                VendorLedgerEntry.vendor_id == entry.vendor_id,
                VendorLedgerEntry.source_type == entry.source_type,
                VendorLedgerEntry.source_id == entry.source_id,
                VendorLedgerEntry.entry_type == entry.entry_type,
            )
            .first()
        )


def record_online_booking_earning(
    db: Session,
    inquiry: BookingInquiry,
    gross_amount: Decimal,
    currency: str,
    service_start_at: Optional[datetime] = None,
) -> List[VendorLedgerEntry]:
    """Called when a PayHere online payment is captured: credits +85% to each vendor in Pending Escrow."""
    fee_pct = get_platform_fee_percent(db)
    vendor_ratio = (Decimal("100") - fee_pct) / Decimal("100")
    now = _now()
    if service_start_at is not None:
        start_utc = service_start_at if service_start_at.tzinfo else service_start_at.replace(tzinfo=timezone.utc)
        available_at = max(now, start_utc + timedelta(hours=ESCROW_HOLD_HOURS_AFTER_START))
    else:
        available_at = now + timedelta(hours=ESCROW_HOLD_HOURS_AFTER_START)

    created: List[VendorLedgerEntry] = []
    for vendor_id, vendor_gross in resolve_inquiry_vendor_shares(db, inquiry, _money(gross_amount)):
        net_earning = _money(vendor_gross * vendor_ratio)
        entry = VendorLedgerEntry(
            vendor_id=vendor_id,
            currency=currency.upper(),
            entry_type="online_earning",
            amount=net_earning,
            gross_amount=vendor_gross,
            commission_rate=fee_pct,
            source_type="booking_inquiry",
            source_id=inquiry.id,
            booking_reference=inquiry.reference,
            available_at=available_at,
            description=f"Online booking {inquiry.reference} ({100 - fee_pct:.0f}% vendor payout)",
        )
        row = _insert_ledger_idempotent(db, entry)
        if row is not None:
            created.append(row)
    return created


def record_online_booking_refund(
    db: Session,
    inquiry: BookingInquiry,
    refunded_gross_amount: Decimal,
    currency: str,
) -> List[VendorLedgerEntry]:
    """Called when a captured online booking is refunded (100% or 50%): reverses vendor's 85% share."""
    fee_pct = get_platform_fee_percent(db)
    vendor_ratio = (Decimal("100") - fee_pct) / Decimal("100")
    now = _now()

    created: List[VendorLedgerEntry] = []
    for vendor_id, vendor_refund_gross in resolve_inquiry_vendor_shares(db, inquiry, _money(refunded_gross_amount)):
        reversal = -_money(vendor_refund_gross * vendor_ratio)
        entry = VendorLedgerEntry(
            vendor_id=vendor_id,
            currency=currency.upper(),
            entry_type="refund_reversal",
            amount=reversal,
            gross_amount=vendor_refund_gross,
            commission_rate=fee_pct,
            source_type="booking_inquiry",
            source_id=inquiry.id,
            booking_reference=inquiry.reference,
            available_at=now,
            description=f"Refund reversal for booking {inquiry.reference}",
        )
        row = _insert_ledger_idempotent(db, entry)
        if row is not None:
            created.append(row)
    return created


def record_onsite_collection(
    db: Session,
    inquiry: BookingInquiry,
    *,
    collected_amount: Optional[Decimal] = None,
) -> List[VendorLedgerEntry]:
    """Vendor/Admin marks a confirmed Pay-at-Property booking as Paid On Site.

    Debits -15% commission from the vendor's ledger (available immediately, so it
    auto-offsets against online payouts or shows as Commission Owed).
    """
    if inquiry.status not in (InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only confirmed bookings can be marked as paid on site.",
        )

    pm_val = getattr(inquiry.payment_method, "value", inquiry.payment_method) or ""
    if str(pm_val).lower() == "online":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking is set to Online Card Payment, not Pay at Property.",
        )

    gross = _money(collected_amount if collected_amount is not None else inquiry.total)
    if gross <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Collected amount must be positive.")

    currency = str(getattr(inquiry.currency, "value", inquiry.currency) or "USD").upper()
    fee_pct = get_platform_fee_percent(db)
    commission_ratio = fee_pct / Decimal("100")
    now = _now()

    shares = resolve_inquiry_vendor_shares(db, inquiry, gross)
    if not shares:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not identify the listing vendor for this booking.",
        )

    created: List[VendorLedgerEntry] = []
    for vendor_id, vendor_gross in shares:
        commission_due = -_money(vendor_gross * commission_ratio)
        entry = VendorLedgerEntry(
            vendor_id=vendor_id,
            currency=currency,
            entry_type="onsite_commission_due",
            amount=commission_due,
            gross_amount=vendor_gross,
            commission_rate=fee_pct,
            source_type="booking_inquiry",
            source_id=inquiry.id,
            booking_reference=inquiry.reference,
            available_at=now,
            description=f"On-site payment collected for {inquiry.reference} ({fee_pct:.0f}% platform commission)",
        )
        row = _insert_ledger_idempotent(db, entry)
        if row is not None:
            created.append(row)

    # Mark linked stay booking as paid if provisioned.
    if getattr(inquiry, "booking_id", None):
        booking = db.get(Booking, inquiry.booking_id)
        if booking is not None:
            booking.payment_method = PaymentMethod.PAY_AT_PROPERTY
            booking.payment_status = PaymentTransactionStatus.SUCCEEDED

    db.commit()
    return created


def get_vendor_balances(db: Session, vendor_id: UUID) -> Dict[str, Dict[str, Any]]:
    """Compute real-time per-currency balance buckets for a vendor from immutable ledger rows."""
    now = _now()
    rows = (
        db.query(VendorLedgerEntry)
        .filter(VendorLedgerEntry.vendor_id == vendor_id)
        .order_by(VendorLedgerEntry.created_at.desc())
        .all()
    )
    by_currency: dict[str, list[VendorLedgerEntry]] = defaultdict(list)
    for r in rows:
        by_currency[r.currency.upper()].append(r)

    result: Dict[str, Dict[str, Any]] = {}
    for cur, entries in by_currency.items():
        pending_escrow = Decimal("0")
        available_raw = Decimal("0")
        total_paid_out = Decimal("0")
        total_gross = Decimal("0")
        total_commission = Decimal("0")
        total_settled = Decimal("0")

        for e in entries:
            amt = _money(e.amount)
            avail_ts = e.available_at if e.available_at.tzinfo else e.available_at.replace(tzinfo=timezone.utc)
            if e.entry_type == "online_earning" and avail_ts > now:
                pending_escrow += amt
            else:
                available_raw += amt

            if e.entry_type == "payout_debit":
                total_paid_out += abs(amt)
            elif e.entry_type in ("commission_settlement_payhere", "commission_settlement_bank"):
                total_settled += amt
            elif e.entry_type == "online_earning" and e.gross_amount is not None:
                g = _money(e.gross_amount)
                total_gross += g
                total_commission += _money(g - amt)
            elif e.entry_type == "onsite_commission_due":
                if e.gross_amount is not None:
                    total_gross += _money(e.gross_amount)
                total_commission += abs(amt)

        available_for_payout = max(Decimal("0"), _money(available_raw))
        commission_owed = max(Decimal("0"), _money(-available_raw))

        result[cur] = {
            "currency": cur,
            "pending_escrow": float(_money(pending_escrow)),
            "available_for_payout": float(available_for_payout),
            "commission_owed": float(commission_owed),
            "net_balance": float(_money(pending_escrow + available_raw)),
            "total_paid_out": float(_money(total_paid_out)),
            "total_gross_bookings": float(_money(total_gross)),
            "total_commission": float(_money(total_commission)),
            "total_settled": float(_money(total_settled)),
        }

    return result


def get_vendor_bank_account(db: Session, vendor_id: UUID) -> Optional[VendorBankAccount]:
    return db.query(VendorBankAccount).filter(VendorBankAccount.vendor_id == vendor_id).first()


def upsert_vendor_bank_account(db: Session, vendor_id: UUID, data: Dict[str, Any]) -> VendorBankAccount:
    acct = get_vendor_bank_account(db, vendor_id)
    if acct is None:
        acct = VendorBankAccount(
            vendor_id=vendor_id,
            bank_name=data["bank_name"].strip(),
            branch_name=data["branch_name"].strip(),
            account_holder_name=data["account_holder_name"].strip(),
            account_number=data["account_number"].strip(),
            swift_code=(data.get("swift_code") or "").strip() or None,
            notes=(data.get("notes") or "").strip() or None,
        )
        db.add(acct)
    else:
        acct.bank_name = data["bank_name"].strip()
        acct.branch_name = data["branch_name"].strip()
        acct.account_holder_name = data["account_holder_name"].strip()
        acct.account_number = data["account_number"].strip()
        acct.swift_code = (data.get("swift_code") or "").strip() or None
        acct.notes = (data.get("notes") or "").strip() or None
        acct.updated_at = _now()
    db.commit()
    db.refresh(acct)
    return acct


def create_payhere_commission_settlement(
    db: Session,
    vendor: User,
    currency: str,
    amount: Optional[Decimal] = None,
) -> VendorCommissionSettlement:
    """Create a pending PayHere commission settlement for a vendor's negative balance."""
    cur = currency.upper()
    balances = get_vendor_balances(db, vendor.id)
    owed = _money(balances.get(cur, {}).get("commission_owed", 0))
    if owed <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"You have no commission owed in {cur}.",
        )

    pay_amount = _money(amount) if amount is not None else owed
    if pay_amount <= 0 or pay_amount > owed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Settlement amount must be between 0.01 and {owed:.2f} {cur}.",
        )

    settlement = VendorCommissionSettlement(
        reference=f"SET-{uuid.uuid4().hex[:8].upper()}",
        vendor_id=vendor.id,
        currency=cur,
        amount=pay_amount,
        method="payhere",
        status="pending",
    )
    db.add(settlement)
    db.commit()
    db.refresh(settlement)
    return settlement


def submit_bank_deposit_settlement(
    db: Session,
    vendor: User,
    *,
    currency: str,
    amount: Decimal,
    bank_reference: str,
    receipt_url: Optional[str] = None,
    notes: Optional[str] = None,
) -> VendorCommissionSettlement:
    """Vendor submits a bank deposit reference / receipt for staff verification."""
    cur = currency.upper()
    pay_amount = _money(amount)
    if pay_amount <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Deposit amount must be greater than zero.")
    if not bank_reference or not bank_reference.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Bank transfer reference is required.")

    clean_receipt_url: Optional[str] = None
    if receipt_url and receipt_url.strip():
        candidate = receipt_url.strip()[:500]
        if not candidate.lower().startswith(("https://", "http://")):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Receipt URL must start with https:// or http://.",
            )
        clean_receipt_url = candidate

    settlement = VendorCommissionSettlement(
        reference=f"DEP-{uuid.uuid4().hex[:8].upper()}",
        vendor_id=vendor.id,
        currency=cur,
        amount=pay_amount,
        method="bank_deposit",
        status="submitted",
        bank_reference=bank_reference.strip()[:120],
        receipt_url=clean_receipt_url,
        notes=(notes or "").strip()[:1000] or None,
    )
    db.add(settlement)
    db.commit()
    db.refresh(settlement)
    return settlement


def mark_payhere_settlement_paid(db: Session, settlement: VendorCommissionSettlement) -> None:
    """Called by PayHere webhook when a vendor's online commission payment succeeds."""
    if settlement.status == "paid":
        return
    now = _now()
    settlement.status = "paid"
    settlement.paid_at = now
    settlement.updated_at = now

    entry = VendorLedgerEntry(
        vendor_id=settlement.vendor_id,
        currency=settlement.currency.upper(),
        entry_type="commission_settlement_payhere",
        amount=_money(settlement.amount),
        gross_amount=_money(settlement.amount),
        source_type="vendor_settlement",
        source_id=settlement.id,
        booking_reference=settlement.reference,
        available_at=now,
        description=f"Commission paid online via PayHere ({settlement.reference})",
    )
    _insert_ledger_idempotent(db, entry)


def review_bank_deposit_settlement(
    db: Session,
    settlement_id: UUID,
    admin_user: User,
    *,
    approve: bool,
    notes: Optional[str] = None,
) -> VendorCommissionSettlement:
    """Admin verifies (or rejects) a vendor's bank deposit commission receipt."""
    settlement = (
        db.query(VendorCommissionSettlement)
        .filter(VendorCommissionSettlement.id == settlement_id)
        .with_for_update()
        .first()
    )
    if settlement is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Settlement not found.")
    if settlement.status not in ("submitted", "pending"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Settlement is already '{settlement.status}'.",
        )

    now = _now()
    settlement.reviewed_by = admin_user.id
    settlement.reviewed_at = now
    settlement.updated_at = now
    if notes:
        settlement.notes = (f"{settlement.notes}\n[Admin] {notes}" if settlement.notes else f"[Admin] {notes}")[:1000]

    if approve:
        settlement.status = "verified"
        settlement.paid_at = now
        entry = VendorLedgerEntry(
            vendor_id=settlement.vendor_id,
            currency=settlement.currency.upper(),
            entry_type="commission_settlement_bank",
            amount=_money(settlement.amount),
            gross_amount=_money(settlement.amount),
            source_type="vendor_settlement",
            source_id=settlement.id,
            booking_reference=settlement.reference,
            available_at=now,
            description=f"Bank deposit verified ({settlement.reference}, ref: {settlement.bank_reference or 'N/A'})",
        )
        _insert_ledger_idempotent(db, entry)
    else:
        settlement.status = "rejected"

    db.commit()
    db.refresh(settlement)
    return settlement


def create_admin_payout(
    db: Session,
    *,
    vendor_id: UUID,
    currency: str,
    amount: Optional[Decimal] = None,
    notes: Optional[str] = None,
) -> VendorPayout:
    """Admin creates a payout record for a vendor's available balance (serialized per vendor)."""
    cur = currency.upper()
    # Serialize concurrent payouts for the same vendor to prevent double-payout races.
    vendor_row = db.query(User).filter(User.id == vendor_id).with_for_update().first()
    if vendor_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor not found.")

    balances = get_vendor_balances(db, vendor_id)
    available = _money(balances.get(cur, {}).get("available_for_payout", 0))
    pending_payouts = (
        db.query(VendorPayout)
        .filter(
            VendorPayout.vendor_id == vendor_id,
            VendorPayout.currency == cur,
            VendorPayout.status.in_(("pending", "processing")),
        )
        .all()
    )
    reserved = sum((_money(p.amount) for p in pending_payouts), Decimal("0"))
    available = max(Decimal("0"), _money(available - reserved))
    if available <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Vendor has no available balance in {cur} to pay out.",
        )

    payout_amt = _money(amount) if amount is not None else available
    if payout_amt <= 0 or payout_amt > available:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Payout amount must be between 0.01 and {available:.2f} {cur}.",
        )

    bank = get_vendor_bank_account(db, vendor_id)
    bank_snapshot = (
        {
            "bank_name": bank.bank_name,
            "branch_name": bank.branch_name,
            "account_holder_name": bank.account_holder_name,
            "account_number": bank.account_number,
            "swift_code": bank.swift_code,
        }
        if bank
        else None
    )

    payout = VendorPayout(
        reference=f"PAY-{uuid.uuid4().hex[:8].upper()}",
        vendor_id=vendor_id,
        currency=cur,
        amount=payout_amt,
        status="pending",
        bank_snapshot=bank_snapshot,
        notes=(notes or "").strip()[:1000] or None,
    )
    db.add(payout)
    db.commit()
    db.refresh(payout)
    return payout


def mark_payout_paid(
    db: Session,
    payout_id: UUID,
    admin_user: User,
    *,
    bank_reference: str,
    notes: Optional[str] = None,
) -> VendorPayout:
    """Admin marks a payout as paid via CEFT bank transfer and debits the vendor's ledger."""
    payout = (
        db.query(VendorPayout)
        .filter(VendorPayout.id == payout_id)
        .with_for_update()
        .first()
    )
    if payout is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payout not found.")
    if payout.status == "paid":
        return payout

    if not bank_reference or not bank_reference.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Bank transfer reference is required.")

    now = _now()
    payout.status = "paid"
    payout.bank_reference = bank_reference.strip()[:120]
    payout.paid_by = admin_user.id
    payout.paid_at = now
    payout.updated_at = now
    if notes:
        payout.notes = notes.strip()[:1000]

    entry = VendorLedgerEntry(
        vendor_id=payout.vendor_id,
        currency=payout.currency.upper(),
        entry_type="payout_debit",
        amount=-_money(payout.amount),
        gross_amount=_money(payout.amount),
        source_type="vendor_payout",
        source_id=payout.id,
        booking_reference=payout.reference,
        available_at=now,
        description=f"Bank payout {payout.reference} (CEFT ref: {payout.bank_reference})",
    )
    _insert_ledger_idempotent(db, entry)
    db.commit()
    db.refresh(payout)
    return payout


def get_admin_finance_overview(db: Session) -> Dict[str, Any]:
    """Aggregate platform-wide financial KPIs and per-vendor balances across all currencies."""
    now = _now()
    entries = db.query(VendorLedgerEntry).order_by(VendorLedgerEntry.created_at.desc()).all()

    vendor_ids = {e.vendor_id for e in entries}
    users = (
        db.query(User).filter(User.id.in_(vendor_ids)).all()
        if vendor_ids
        else []
    )
    user_map = {u.id: u for u in users}
    bank_rows = (
        db.query(VendorBankAccount).filter(VendorBankAccount.vendor_id.in_(vendor_ids)).all()
        if vendor_ids
        else []
    )
    bank_map = {b.vendor_id: b for b in bank_rows}

    # Aggregate per (vendor_id, currency)
    vc_buckets: dict[tuple[UUID, str], dict[str, Decimal]] = defaultdict(
        lambda: {
            "pending_escrow": Decimal("0"),
            "available_raw": Decimal("0"),
            "total_paid_out": Decimal("0"),
            "gross": Decimal("0"),
            "commission": Decimal("0"),
        }
    )
    for e in entries:
        key = (e.vendor_id, e.currency.upper())
        b = vc_buckets[key]
        amt = _money(e.amount)
        avail_ts = e.available_at if e.available_at.tzinfo else e.available_at.replace(tzinfo=timezone.utc)
        if e.entry_type == "online_earning" and avail_ts > now:
            b["pending_escrow"] += amt
        else:
            b["available_raw"] += amt

        if e.entry_type == "payout_debit":
            b["total_paid_out"] += abs(amt)
        elif e.entry_type == "online_earning" and e.gross_amount is not None:
            g = _money(e.gross_amount)
            b["gross"] += g
            b["commission"] += _money(g - amt)
        elif e.entry_type == "onsite_commission_due":
            if e.gross_amount is not None:
                b["gross"] += _money(e.gross_amount)
            b["commission"] += abs(amt)

    totals_by_currency: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: {
            "gmv": Decimal("0"),
            "platform_commission": Decimal("0"),
            "escrow_held": Decimal("0"),
            "payable_to_vendors": Decimal("0"),
            "commission_owed_by_vendors": Decimal("0"),
            "total_paid_out": Decimal("0"),
        }
    )

    vendor_summaries: List[Dict[str, Any]] = []
    for (vid, cur), b in vc_buckets.items():
        avail = max(Decimal("0"), _money(b["available_raw"]))
        owed = max(Decimal("0"), _money(-b["available_raw"]))
        t = totals_by_currency[cur]
        t["gmv"] += b["gross"]
        t["platform_commission"] += b["commission"]
        t["escrow_held"] += b["pending_escrow"]
        t["payable_to_vendors"] += avail
        t["commission_owed_by_vendors"] += owed
        t["total_paid_out"] += b["total_paid_out"]

        u = user_map.get(vid)
        bank = bank_map.get(vid)
        vendor_summaries.append(
            {
                "vendor_id": str(vid),
                "vendor_name": (getattr(u, "full_name", None) or getattr(u, "email", "Vendor")) if u else "Vendor",
                "vendor_email": getattr(u, "email", None) if u else None,
                "currency": cur,
                "gross_bookings": float(_money(b["gross"])),
                "platform_commission": float(_money(b["commission"])),
                "pending_escrow": float(_money(b["pending_escrow"])),
                "available_for_payout": float(avail),
                "commission_owed": float(owed),
                "total_paid_out": float(_money(b["total_paid_out"])),
                "has_bank_account": bank is not None,
                "bank_summary": f"{bank.bank_name} ••••{bank.account_number[-4:]}" if bank and len(bank.account_number) >= 4 else (bank.bank_name if bank else None),
            }
        )

    pending_settlements_count = (
        db.query(VendorCommissionSettlement)
        .filter(VendorCommissionSettlement.status == "submitted")
        .count()
    )

    return {
        "totals_by_currency": {
            cur: {k: float(_money(v)) for k, v in vals.items()}
            for cur, vals in totals_by_currency.items()
        },
        "vendor_summaries": vendor_summaries,
        "pending_bank_settlements_count": pending_settlements_count,
    }
