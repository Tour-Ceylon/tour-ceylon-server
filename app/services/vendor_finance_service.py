"""Vendor Finance Service: immutable ledger, 24h post-check-in escrow, on-site collection,
commission settlements (PayHere online + bank deposit receipt), and admin CEFT payouts.
"""
from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.admin_dashboard import AdminSettings
from app.models.booking import Booking
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import InquiryStatus, PaymentMethod, PaymentTransactionStatus
from app.models.listing import Listing
from app.models.stay import StayBooking, StayProperty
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
NO_SHOW_REPORT_GRACE_HOURS = 48
SRI_LANKA_UTC_OFFSET = timedelta(hours=5, minutes=30)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _money(val: Decimal | float | int | str) -> Decimal:
    return Decimal(str(val)).quantize(TWO_DP, rounding=ROUND_HALF_UP)


def get_platform_fee_percent(db: Session) -> Decimal:
    """Read configured platform commission % from admin_settings (default 15%)."""
    try:
        row = db.query(AdminSettings).first()
        if row and row.platform_fee_percent is not None:
            pct = _money(row.platform_fee_percent)
            if Decimal("0") <= pct <= Decimal("50"):
                return pct
    except Exception as exc:
        logger.warning("Could not read platform_fee_percent, using default 15%%: %s", exc)
    return DEFAULT_COMMISSION_PERCENT


def _to_settlement_lkr(amount: Decimal, currency: str) -> tuple[Decimal, str, Optional[str]]:
    """Convert USD online amounts into LKR at the configured FX rate so all vendor balances
    (Online earnings + Pay-at-Property commissions) settle in a single LKR ledger and auto-offset.
    """
    cur = (currency or "LKR").strip().upper()
    amt = _money(amount)
    if cur == "LKR":
        return amt, "LKR", None
    if cur == "USD":
        from app.config.settings import settings

        rate = Decimal(int(getattr(settings, "PAYMENT_LKR_PER_USD", 320) or 320))
        if rate > 0:
            return _money(amt * rate), "LKR", f"settled in LKR @ {int(rate)} from USD {amt:.2f}"
    return amt, cur, None


def _extract_pre_tax_amount(inquiry: BookingInquiry, gross_amount: Decimal) -> Decimal:
    """Extract the pre-tax commissionable subtotal from a tax-inclusive gross amount.
    Tour Ceylon retains 100% of government taxes; the 85%/15% vendor/platform split applies to subtotal only.
    """
    gross = _money(gross_amount)
    if gross <= 0:
        return Decimal("0.00")
    inq_sub = _money(getattr(inquiry, "subtotal", 0) or 0)
    inq_tot = _money(getattr(inquiry, "total", 0) or 0)
    if inq_sub > 0 and inq_tot > 0 and inq_sub <= inq_tot:
        return _money(gross * (inq_sub / inq_tot))
    inq_tax = _money(getattr(inquiry, "taxes", 0) or 0)
    if inq_tax > 0 and inq_tot > inq_tax:
        return _money(gross * ((inq_tot - inq_tax) / inq_tot))
    return gross


_FLAT_BOOKING_UNITS = frozenset({"per_vehicle", "per_group", "per_package"})


def _compute_cart_item_line_total(item: dict) -> Decimal:
    """Compute real line total for a cart item dict (stay nights, flat booking units, jeeps, children, add-ons)."""
    from app.payments.pricing import nights_between

    line_price = Decimal(str(item.get("price") or 0))
    addons_raw = item.get("selected_add_ons") or item.get("selectedAddOns") or []
    addons_total = Decimal("0")
    if isinstance(addons_raw, list):
        for a in addons_raw:
            if isinstance(a, dict):
                try:
                    a_price = Decimal(str(a.get("price") or a.get("unit_price") or a.get("unitPrice") or 0))
                    a_qty = max(1, int(Decimal(str(a.get("qty") or a.get("quantity") or 1))))
                    if a_price > 0:
                        addons_total += a_price * a_qty
                except Exception:
                    pass

    if line_price <= 0:
        return _money(addons_total)
    raw_unit = item.get("booking_unit") or item.get("bookingUnit")
    unit_val = str(getattr(raw_unit, "value", raw_unit) or "").lower()
    if unit_val in _FLAT_BOOKING_UNITS:
        if unit_val == "per_vehicle":
            jeeps = max(1, int(Decimal(str(item.get("jeep_count") or item.get("jeepCount") or 1))))
            return _money(line_price * jeeps + addons_total)
        return _money(line_price + addons_total)
    is_stay = bool(
        item.get("selected_rooms")
        or item.get("selectedRooms")
        or item.get("travel_date_end")
        or item.get("travelDateEnd")
        or item.get("check_out_date")
        or item.get("checkOutDate")
    )
    if is_stay:
        start = (
            item.get("travel_date")
            or item.get("travelDate")
            or item.get("check_in_date")
            or item.get("checkInDate")
        )
        end = (
            item.get("travel_date_end")
            or item.get("travelDateEnd")
            or item.get("check_out_date")
            or item.get("checkOutDate")
        )
        nights = nights_between(start, end)
        return _money(line_price * nights + addons_total)

    child_count = max(0, int(Decimal(str(item.get("child_count") or item.get("childCount") or 0))))
    child_price_raw = item.get("child_price") or item.get("childPrice")
    if child_count > 0 and child_price_raw is not None:
        try:
            cp = Decimal(str(child_price_raw))
            adult_raw = item.get("adult_count") if item.get("adult_count") is not None else item.get("adultCount")
            total_qty = max(int(Decimal(str(item.get("travel_count") or item.get("travelCount") or 1))), 1)
            adults = max(0, int(Decimal(str(adult_raw)))) if adult_raw is not None else max(0, total_qty - child_count)
            return _money(line_price * adults + cp * child_count + addons_total)
        except Exception:
            pass

    qty = max(int(Decimal(str(item.get("travel_count") or item.get("travelCount") or 1))), 1)
    return _money(line_price * qty + addons_total)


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
            computed_line = _compute_cart_item_line_total(item)
            weight = computed_line if computed_line > 0 else Decimal("1")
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
    """Called when a PayHere online payment is captured: credits +85% of pre-tax subtotal
    in LKR (converted from USD at configured FX rate) into Pending Escrow.
    """
    fee_pct = get_platform_fee_percent(db)
    vendor_ratio = (Decimal("100") - fee_pct) / Decimal("100")
    now = _now()
    if service_start_at is not None:
        start_utc = service_start_at if service_start_at.tzinfo else service_start_at.replace(tzinfo=timezone.utc)
        available_at = max(now, start_utc + timedelta(hours=ESCROW_HOLD_HOURS_AFTER_START))
    else:
        available_at = now + timedelta(hours=ESCROW_HOLD_HOURS_AFTER_START)

    settled_gross, settled_currency, fx_note = _to_settlement_lkr(gross_amount, currency)
    commissionable_total = _extract_pre_tax_amount(inquiry, settled_gross)
    fx_suffix = f"; {fx_note}" if fx_note else ""

    created: List[VendorLedgerEntry] = []
    for vendor_id, vendor_subtotal in resolve_inquiry_vendor_shares(db, inquiry, commissionable_total):
        net_earning = _money(vendor_subtotal * vendor_ratio)
        entry = VendorLedgerEntry(
            vendor_id=vendor_id,
            currency=settled_currency,
            entry_type="online_earning",
            amount=net_earning,
            gross_amount=vendor_subtotal,
            commission_rate=fee_pct,
            source_type="booking_inquiry",
            source_id=inquiry.id,
            booking_reference=inquiry.reference,
            available_at=available_at,
            description=f"Online booking {inquiry.reference} ({100 - fee_pct:.0f}% of pre-tax subtotal{fx_suffix})"[:300],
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
    *,
    entry_type: str = "refund_reversal",
    source_override_id: Optional[UUID] = None,
    description_override: Optional[str] = None,
) -> List[VendorLedgerEntry]:
    """Called when a captured online booking is refunded or charged back: reverses vendor's 85%
    pre-tax share in the same settlement currency (LKR) as the original online_earning entry.
    """
    fee_pct = get_platform_fee_percent(db)
    now = _now()

    settled_refund_gross, settled_currency, fx_note = _to_settlement_lkr(refunded_gross_amount, currency)
    commissionable_refund = _extract_pre_tax_amount(inquiry, settled_refund_gross)
    fx_suffix = f" ({fx_note})" if fx_note else ""

    created: List[VendorLedgerEntry] = []
    for vendor_id, vendor_refund_subtotal in resolve_inquiry_vendor_shares(db, inquiry, commissionable_refund):
        orig = (
            db.query(VendorLedgerEntry)
            .filter(
                VendorLedgerEntry.vendor_id == vendor_id,
                VendorLedgerEntry.source_type == "booking_inquiry",
                VendorLedgerEntry.source_id == inquiry.id,
                VendorLedgerEntry.entry_type == "online_earning",
            )
            .first()
        )
        effective_fee_pct = (
            _money(orig.commission_rate)
            if orig is not None and orig.commission_rate is not None
            else fee_pct
        )
        effective_vendor_ratio = (Decimal("100") - effective_fee_pct) / Decimal("100")
        target_currency = orig.currency.upper() if orig is not None and orig.currency else settled_currency

        # If legacy original earning was stored in USD while new refund settles in LKR, align currency with orig.
        if orig is not None and orig.currency and orig.currency.upper() == currency.upper() and target_currency != settled_currency:
            vendor_refund_subtotal = _extract_pre_tax_amount(inquiry, _money(refunded_gross_amount))
            # Re-proportion across vendors if needed
            shares_orig = dict(resolve_inquiry_vendor_shares(db, inquiry, vendor_refund_subtotal))
            vendor_refund_subtotal = shares_orig.get(vendor_id, vendor_refund_subtotal)

        reversal = -_money(vendor_refund_subtotal * effective_vendor_ratio)
        reversal_available_at = now
        if orig is not None and orig.available_at is not None:
            orig_avail = (
                orig.available_at
                if orig.available_at.tzinfo
                else orig.available_at.replace(tzinfo=timezone.utc)
            )
            if orig_avail > now:
                reversal_available_at = orig.available_at

        default_desc = (
            f"Chargeback reversal for booking {inquiry.reference}{fx_suffix}"
            if entry_type == "chargeback_reversal"
            else f"Refund reversal for booking {inquiry.reference}{fx_suffix}"
        )
        entry = VendorLedgerEntry(
            vendor_id=vendor_id,
            currency=target_currency,
            entry_type=entry_type,
            amount=reversal,
            gross_amount=vendor_refund_subtotal,
            commission_rate=effective_fee_pct,
            source_type="booking_inquiry",
            source_id=source_override_id or inquiry.id,
            booking_reference=inquiry.reference,
            available_at=reversal_available_at,
            description=(description_override or default_desc)[:300],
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
    auto_billed: bool = False,
) -> List[VendorLedgerEntry]:
    """Vendor/Admin marks a confirmed Pay-at-Property booking as Paid On Site
    (or the 48h post-checkout auto-billing sweep records it automatically).

    Debits -15% commission on the pre-tax subtotal in LKR (auto-offsetting online earnings).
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

    if collected_amount is not None:
        raw_gross = _money(collected_amount)
        pre_tax_raw = _extract_pre_tax_amount(inquiry, raw_gross)
    else:
        inq_sub = _money(getattr(inquiry, "subtotal", 0) or 0)
        pre_tax_raw = inq_sub if inq_sub > 0 else _extract_pre_tax_amount(inquiry, _money(inquiry.total))

    if pre_tax_raw <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Collected amount must be positive.")

    raw_currency = str(getattr(inquiry.currency, "value", inquiry.currency) or "LKR").upper()
    settled_subtotal, settled_currency, fx_note = _to_settlement_lkr(pre_tax_raw, raw_currency)
    fee_pct = get_platform_fee_percent(db)
    commission_ratio = fee_pct / Decimal("100")
    now = _now()

    shares = resolve_inquiry_vendor_shares(db, inquiry, settled_subtotal)
    if not shares:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not identify the listing vendor for this booking.",
        )

    fx_suffix = f"; {fx_note}" if fx_note else ""
    desc = (
        f"Auto-billed Pay-at-Property commission for {inquiry.reference} ({fee_pct:.0f}% pre-tax — 48h post-checkout window elapsed{fx_suffix})"
        if auto_billed
        else f"On-site payment collected for {inquiry.reference} ({fee_pct:.0f}% pre-tax platform commission{fx_suffix})"
    )[:300]

    created: List[VendorLedgerEntry] = []
    for vendor_id, vendor_subtotal in shares:
        commission_due = -_money(vendor_subtotal * commission_ratio)
        entry = VendorLedgerEntry(
            vendor_id=vendor_id,
            currency=settled_currency,
            entry_type="onsite_commission_due",
            amount=commission_due,
            gross_amount=vendor_subtotal,
            commission_rate=fee_pct,
            source_type="booking_inquiry",
            source_id=inquiry.id,
            booking_reference=inquiry.reference,
            available_at=now,
            description=desc,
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
    if created:
        try:
            from app.services.ota_lifecycle_service import notify_vendor_commission_billed
            notify_vendor_commission_billed(db, inquiry, created)
        except Exception as exc:
            logger.warning("Failed to send commission billed notice for %s: %s", inquiry.reference, exc)
    return created


def _parse_date_value(raw: Any) -> Optional[date]:
    """Parse date, datetime, or ISO date string (e.g. '2026-12-18' or '2026-12-18T00:00:00Z') to date."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    # Handle ISO prefixes like '2026-12-18' or '2026-12-18T10:30:00'
    prefix = text[:10]
    try:
        return date.fromisoformat(prefix)
    except ValueError:
        return None


def get_inquiry_service_window(db: Session, inquiry: BookingInquiry) -> tuple[Optional[date], Optional[date]]:
    """Resolve the authoritative (start_date, end_date) for a booking inquiry.

    Prefers linked StayBooking dates when present (so vendor date changes are respected),
    otherwise extracts dates from inquiry.cart_items. Single-day services default end_date = start_date.
    """
    starts: List[date] = []
    ends: List[date] = []

    if getattr(inquiry, "booking_id", None):
        try:
            stay_rows = (
                db.query(StayBooking.check_in_date, StayBooking.check_out_date)
                .filter(StayBooking.booking_id == inquiry.booking_id)
                .all()
            )
            for ci, co in stay_rows:
                if ci:
                    starts.append(ci)
                if co:
                    ends.append(co)
        except Exception as exc:
            logger.debug("StayBooking date lookup skipped for inquiry %s: %s", inquiry.id, exc)

    if not starts:
        for item in inquiry.cart_items or []:
            if not isinstance(item, dict):
                continue
            item_start = (
                _parse_date_value(item.get("check_in_date"))
                or _parse_date_value(item.get("checkInDate"))
                or _parse_date_value(item.get("travel_date"))
                or _parse_date_value(item.get("travelDate"))
            )
            item_end = (
                _parse_date_value(item.get("check_out_date"))
                or _parse_date_value(item.get("checkOutDate"))
                or _parse_date_value(item.get("travel_date_end"))
                or _parse_date_value(item.get("travelDateEnd"))
            )
            raw_range = item.get("travel_date_raw") or item.get("travelDateRaw")
            if isinstance(raw_range, str) and (item_start is None or item_end is None):
                for sep in (" to ", " - "):
                    if sep in raw_range:
                        parts = [p.strip() for p in raw_range.split(sep, 1)]
                        if item_start is None:
                            item_start = _parse_date_value(parts[0])
                        if item_end is None and len(parts) > 1:
                            item_end = _parse_date_value(parts[1])
                        break
                if item_start is None:
                    item_start = _parse_date_value(raw_range)

            if item_start is not None:
                starts.append(item_start)
                ends.append(item_end if item_end is not None and item_end >= item_start else item_start)

    if not starts:
        return None, None
    start_date = min(starts)
    end_date = max(ends) if ends else start_date
    if end_date < start_date:
        end_date = start_date
    return start_date, end_date


def get_no_show_window(
    db: Session,
    inquiry: BookingInquiry,
    *,
    grace_hours: int = NO_SHOW_REPORT_GRACE_HOURS,
) -> tuple[Optional[date], Optional[date], Optional[datetime]]:
    """Return (start_date, end_date, deadline_utc) for reporting a Pay-at-Property No-Show.

    The No-Show window opens on start_date (Sri Lanka local date) and closes 48 hours after
    the end of end_date (end_date + 1 day + grace_hours UTC).
    """
    start_date, end_date = get_inquiry_service_window(db, inquiry)
    if end_date is None:
        return start_date, None, None
    end_of_checkout_day_utc = datetime(end_date.year, end_date.month, end_date.day, tzinfo=timezone.utc) + timedelta(days=1)
    deadline_utc = end_of_checkout_day_utc + timedelta(hours=grace_hours)
    return start_date, end_date, deadline_utc


def has_onsite_commission_billed(db: Session, inquiry_id: UUID) -> bool:
    """Return True if an onsite_commission_due ledger entry already exists for this inquiry."""
    row = (
        db.query(VendorLedgerEntry.id)
        .filter(
            VendorLedgerEntry.source_type == "booking_inquiry",
            VendorLedgerEntry.source_id == inquiry_id,
            VendorLedgerEntry.entry_type == "onsite_commission_due",
        )
        .first()
    )
    return row is not None


def auto_bill_completed_pay_at_property_bookings(
    db: Session,
    *,
    grace_hours: int = NO_SHOW_REPORT_GRACE_HOURS,
    now: Optional[datetime] = None,
) -> List[str]:
    """Booking.com-style automatic commission billing sweep.

    Any confirmed Pay-at-Property booking whose service end date + 48h grace window has passed
    without being marked No-Show or Paid On Site is treated as completed and automatically
    billed the platform commission (-15%) on the vendor ledger (idempotently).
    """
    current_now = now if now is not None else _now()
    if current_now.tzinfo is None:
        current_now = current_now.replace(tzinfo=timezone.utc)

    candidates = (
        db.query(BookingInquiry)
        .filter(
            BookingInquiry.status.in_([InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING]),
            func.lower(BookingInquiry.payment_method) == "pay_at_property",
        )
        .all()
    )
    if not candidates:
        return []

    candidate_ids = [inq.id for inq in candidates]
    already_billed_ids = {
        row[0]
        for row in db.query(VendorLedgerEntry.source_id)
        .filter(
            VendorLedgerEntry.source_type == "booking_inquiry",
            VendorLedgerEntry.entry_type == "onsite_commission_due",
            VendorLedgerEntry.source_id.in_(candidate_ids),
        )
        .all()
    }

    billed_refs: List[str] = []
    for inq in candidates:
        if inq.id in already_billed_ids:
            continue
        _, _, deadline_utc = get_no_show_window(db, inq, grace_hours=grace_hours)
        if deadline_utc is None or current_now < deadline_utc:
            continue
        try:
            entries = record_onsite_collection(db, inq, auto_billed=True)
            if entries:
                stamp = current_now.strftime("%Y-%m-%d %H:%M UTC")
                audit_line = f"[AUTO-BILLED commission on {stamp}: {grace_hours}h post-checkout No-Show window elapsed]"
                existing_notes = (inq.internal_notes or "").strip()
                if audit_line not in existing_notes:
                    inq.internal_notes = f"{existing_notes}\n{audit_line}".strip() if existing_notes else audit_line
                    db.commit()
                billed_refs.append(inq.reference)
        except Exception as exc:
            db.rollback()
            logger.warning("Auto-bill Pay-at-Property failed for %s: %s", inq.reference, exc)

    return billed_refs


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
            if e.entry_type in ("online_earning", "refund_reversal", "online_refund_reversal", "chargeback_reversal") and avail_ts > now:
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
            elif e.entry_type in ("refund_reversal", "online_refund_reversal", "chargeback_reversal") and e.gross_amount is not None:
                g = _money(e.gross_amount)
                total_gross -= g
                total_commission -= _money(g - abs(amt))
            elif e.entry_type == "onsite_commission_due":
                if e.gross_amount is not None:
                    total_gross += _money(e.gross_amount)
                total_commission += abs(amt)

        pending_escrow = max(Decimal("0"), _money(pending_escrow))
        total_gross = max(Decimal("0"), _money(total_gross))
        total_commission = max(Decimal("0"), _money(total_commission))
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
    bank_reference: Optional[str] = None,
    transfer_date: Optional[str] = None,
    receipt_url: Optional[str] = None,
    receipt_sha256: Optional[str] = None,
    notes: Optional[str] = None,
) -> VendorCommissionSettlement:
    """Vendor submits a bank deposit slip / optional reference for staff verification.

    Guards against reusing old slips via both `receipt_sha256` file fingerprint uniqueness
    and (when provided) case-insensitive `bank_reference` uniqueness across active/verified receipts.
    """
    from sqlalchemy import func

    cur = currency.upper()
    pay_amount = _money(amount)
    if pay_amount <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Deposit amount must be greater than zero.")

    clean_ref = (bank_reference or "").strip()[:120] or None
    if not clean_ref and not (receipt_url and receipt_url.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please upload your bank deposit slip (or provide a bank transfer reference).",
        )

    # Guard 1: reject duplicate bank reference already pending or verified (when provided)
    if clean_ref:
        dup_ref = (
            db.query(VendorCommissionSettlement)
            .filter(
                func.lower(VendorCommissionSettlement.bank_reference) == clean_ref.lower(),
                VendorCommissionSettlement.status.in_(("submitted", "verified", "paid")),
            )
            .first()
        )
        if dup_ref is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Bank transfer reference '{clean_ref}' was already submitted ({dup_ref.reference}). Please check your transfer reference.",
            )

    clean_sha256 = (receipt_sha256 or "").strip().lower()[:64] or None
    if clean_sha256:
        # Guard 2: reject exact duplicate slip image/PDF already submitted or verified
        dup_file = (
            db.query(VendorCommissionSettlement)
            .filter(
                VendorCommissionSettlement.receipt_sha256 == clean_sha256,
                VendorCommissionSettlement.status.in_(("submitted", "verified", "paid")),
            )
            .first()
        )
        if dup_file is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"This exact bank slip file was already submitted under {dup_file.reference}. Please upload the slip for a new deposit.",
            )

    clean_transfer_date: Optional[str] = None
    if transfer_date and transfer_date.strip():
        raw_td = transfer_date.strip()[:16]
        try:
            parsed_td = datetime.strptime(raw_td, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Transfer date must be in YYYY-MM-DD format.",
            )
        if parsed_td > _now().date() + timedelta(days=1):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Transfer date cannot be in the future.",
            )
        clean_transfer_date = raw_td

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
        bank_reference=clean_ref,
        transfer_date=clean_transfer_date,
        receipt_url=clean_receipt_url,
        receipt_sha256=clean_sha256,
        notes=(notes or "").strip()[:1000] or None,
    )
    db.add(settlement)
    db.commit()
    db.refresh(settlement)
    return settlement


def mark_payhere_settlement_paid(db: Session, settlement: VendorCommissionSettlement) -> None:
    """Called by PayHere webhook when a vendor's online commission payment succeeds."""
    if settlement.status in ("paid", "verified"):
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
    verified_amount: Optional[Decimal] = None,
    bank_reference: Optional[str] = None,
    notes: Optional[str] = None,
) -> VendorCommissionSettlement:
    """Admin verifies (or rejects) a vendor's bank deposit commission receipt.

    Guards strictly against double-crediting PayHere settlements: only `method='bank_deposit'`
    in `status='submitted'` can be reviewed here.
    """
    from sqlalchemy import func

    settlement = (
        db.query(VendorCommissionSettlement)
        .filter(VendorCommissionSettlement.id == settlement_id)
        .with_for_update()
        .first()
    )
    if settlement is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Settlement not found.")
    if (settlement.method or "").lower() != "bank_deposit":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only bank deposit settlements can be reviewed manually. PayHere settlements verify automatically via webhook.",
        )
    if settlement.status != "submitted":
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
        if bank_reference is not None and bank_reference.strip():
            clean_admin_ref = bank_reference.strip()[:120]
            dup_ref = (
                db.query(VendorCommissionSettlement)
                .filter(
                    VendorCommissionSettlement.id != settlement.id,
                    func.lower(VendorCommissionSettlement.bank_reference) == clean_admin_ref.lower(),
                    VendorCommissionSettlement.status.in_(("submitted", "verified", "paid")),
                )
                .first()
            )
            if dup_ref is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Bank statement reference '{clean_admin_ref}' is already recorded on {dup_ref.reference}. This may be an old/duplicate slip.",
                )
            settlement.bank_reference = clean_admin_ref

        credit_amount = _money(settlement.amount)
        if verified_amount is not None:
            adjusted = _money(verified_amount)
            if adjusted <= 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Verified bank amount must be greater than zero.",
                )
            if adjusted != credit_amount:
                diff_note = f"[Adjusted from {credit_amount:.2f} to verified bank amount {adjusted:.2f}]"
                settlement.notes = (f"{settlement.notes}\n{diff_note}" if settlement.notes else diff_note)[:1000]
                settlement.amount = adjusted
                credit_amount = adjusted

        settlement.status = "verified"
        settlement.paid_at = now
        entry = VendorLedgerEntry(
            vendor_id=settlement.vendor_id,
            currency=settlement.currency.upper(),
            entry_type="commission_settlement_bank",
            amount=credit_amount,
            gross_amount=credit_amount,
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
    if approve:
        try:
            from app.services.ota_lifecycle_service import maybe_reactivate_vendor_listings
            maybe_reactivate_vendor_listings(db, settlement.vendor_id, settlement_reference=settlement.reference)
        except Exception as exc:
            logger.warning("Auto-reactivation check failed after bank slip approval %s: %s", settlement.reference, exc)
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


def cancel_admin_payout(
    db: Session,
    payout_id: UUID,
    admin_user: User,
    *,
    reason: Optional[str] = None,
) -> VendorPayout:
    """Cancel a pending/processing payout so its reserved funds immediately return to available_for_payout."""
    payout = (
        db.query(VendorPayout)
        .filter(VendorPayout.id == payout_id)
        .with_for_update()
        .first()
    )
    if payout is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payout not found.")
    if payout.status not in ("pending", "processing"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only pending or processing payouts can be cancelled (current status: '{payout.status}').",
        )

    now = _now()
    payout.status = "cancelled"
    payout.updated_at = now
    clean_reason = (reason or "Cancelled by admin").strip()[:400]
    audit = f"[Cancelled by {admin_user.email} on {now.strftime('%Y-%m-%d %H:%M UTC')}: {clean_reason}]"
    payout.notes = (f"{payout.notes}\n{audit}" if payout.notes else audit)[:1000]
    db.commit()
    db.refresh(payout)
    return payout


def mark_payout_paid(
    db: Session,
    payout_id: UUID,
    admin_user: User,
    *,
    bank_reference: str,
    receipt_url: Optional[str] = None,
    receipt_sha256: Optional[str] = None,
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
    if payout.status not in ("pending", "processing"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot mark payout '{payout.status}' as paid.",
        )

    if not bank_reference or not bank_reference.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Bank transfer reference is required.")

    clean_ref = bank_reference.strip()[:120]
    dup_ref = (
        db.query(VendorPayout)
        .filter(
            VendorPayout.id != payout.id,
            func.lower(VendorPayout.bank_reference) == clean_ref.lower(),
            VendorPayout.status == "paid",
        )
        .first()
    )
    if dup_ref is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Bank reference '{clean_ref}' was already used on payout {dup_ref.reference}.",
        )

    clean_sha256 = (receipt_sha256 or "").strip().lower()[:64] or None
    if clean_sha256:
        dup_file = (
            db.query(VendorPayout)
            .filter(
                VendorPayout.id != payout.id,
                VendorPayout.receipt_sha256 == clean_sha256,
                VendorPayout.status == "paid",
            )
            .first()
        )
        if dup_file is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"This exact payout slip file was already recorded on payout {dup_file.reference}.",
            )

    # Re-validate available balance against refunds/chargebacks that may have landed since creation.
    cur = payout.currency.upper()
    balances = get_vendor_balances(db, payout.vendor_id)
    available_total = _money(balances.get(cur, {}).get("available_for_payout", 0))
    other_pending = (
        db.query(VendorPayout)
        .filter(
            VendorPayout.vendor_id == payout.vendor_id,
            VendorPayout.currency == cur,
            VendorPayout.id != payout.id,
            VendorPayout.status.in_(("pending", "processing")),
        )
        .all()
    )
    other_reserved = sum((_money(p.amount) for p in other_pending), Decimal("0"))
    if _money(payout.amount) > max(Decimal("0"), _money(available_total - other_reserved)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Vendor's available balance in {cur} has dropped below {payout.amount:.2f} "
                f"(likely due to a refund or chargeback). Cancel this payout and create a new one for the updated balance."
            ),
        )

    clean_receipt_url: Optional[str] = None
    if receipt_url and receipt_url.strip():
        candidate = receipt_url.strip()[:500]
        if not candidate.lower().startswith(("https://", "http://")):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payout slip URL must start with https:// or http://.",
            )
        clean_receipt_url = candidate

    now = _now()
    payout.status = "paid"
    payout.bank_reference = clean_ref
    if clean_receipt_url:
        payout.receipt_url = clean_receipt_url
    if clean_sha256:
        payout.receipt_sha256 = clean_sha256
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


def create_manual_ledger_adjustment(
    db: Session,
    *,
    vendor_id: UUID,
    currency: str,
    amount: Decimal,
    reason: str,
    admin_user: User,
    booking_reference: Optional[str] = None,
) -> VendorLedgerEntry:
    """Post an audited manual credit (+) or debit (-) adjustment to a vendor's ledger."""
    vendor = db.get(User, vendor_id)
    if vendor is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vendor not found.")
    amt = _money(amount)
    if amt == Decimal("0.00"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Adjustment amount cannot be zero.")
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 3:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A clear adjustment reason is required.")

    now = _now()
    entry = VendorLedgerEntry(
        vendor_id=vendor_id,
        currency=currency.strip().upper()[:3],
        entry_type="manual_adjustment",
        amount=amt,
        gross_amount=abs(amt),
        source_type="manual_adjustment",
        source_id=uuid.uuid4(),
        booking_reference=(booking_reference or "").strip()[:64] or None,
        available_at=now,
        description=f"[Admin {admin_user.email}] {clean_reason}"[:300],
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    if amt > Decimal("0.00"):
        try:
            from app.services.ota_lifecycle_service import maybe_reactivate_vendor_listings
            maybe_reactivate_vendor_listings(db, vendor_id, settlement_reference=entry.booking_reference or "ADMIN-ADJ")
        except Exception as exc:
            logger.warning("Auto-reactivation check failed after manual credit for vendor %s: %s", vendor_id, exc)
    return entry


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
        if e.entry_type in ("online_earning", "refund_reversal", "online_refund_reversal", "chargeback_reversal") and avail_ts > now:
            b["pending_escrow"] += amt
        else:
            b["available_raw"] += amt

        if e.entry_type == "payout_debit":
            b["total_paid_out"] += abs(amt)
        elif e.entry_type == "online_earning" and e.gross_amount is not None:
            g = _money(e.gross_amount)
            b["gross"] += g
            b["commission"] += _money(g - amt)
        elif e.entry_type in ("refund_reversal", "online_refund_reversal", "chargeback_reversal") and e.gross_amount is not None:
            g = _money(e.gross_amount)
            b["gross"] -= g
            b["commission"] -= _money(g - abs(amt))
        elif e.entry_type == "onsite_commission_due":
            if e.gross_amount is not None:
                b["gross"] += _money(e.gross_amount)
            b["commission"] += abs(amt)

    pending_payout_rows = (
        db.query(VendorPayout)
        .filter(VendorPayout.status.in_(("pending", "processing")))
        .all()
    )
    reserved_by_vc: dict[tuple[UUID, str], Decimal] = defaultdict(lambda: Decimal("0"))
    for p in pending_payout_rows:
        reserved_by_vc[(p.vendor_id, (p.currency or "").upper())] += _money(p.amount)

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
        reserved = reserved_by_vc.get((vid, cur), Decimal("0"))
        pending_escrow_val = max(Decimal("0"), _money(b["pending_escrow"]))
        gross_val = max(Decimal("0"), _money(b["gross"]))
        commission_val = max(Decimal("0"), _money(b["commission"]))
        avail = max(Decimal("0"), _money(b["available_raw"] - reserved))
        owed = max(Decimal("0"), _money(-b["available_raw"]))
        t = totals_by_currency[cur]
        t["gmv"] += gross_val
        t["platform_commission"] += commission_val
        t["escrow_held"] += pending_escrow_val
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
                "gross_bookings": float(gross_val),
                "platform_commission": float(commission_val),
                "pending_escrow": float(pending_escrow_val),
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
        "commission_rate_percent": float(get_platform_fee_percent(db)),
        "totals_by_currency": {
            cur: {k: float(_money(v)) for k, v in vals.items()}
            for cur, vals in totals_by_currency.items()
        },
        "vendor_summaries": vendor_summaries,
        "pending_bank_settlements_count": pending_settlements_count,
    }
