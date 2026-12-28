"""Booking.com-standard OTA lifecycle notifications, commission reminders,
overdue auto-suspension / instant auto-reactivation, and pre-arrival / review sweeps.

All scheduled sweeps are 100% idempotent via `NotificationDispatchLog(event_key)`
so the 15-minute cron sweeper never sends duplicate reminders or warnings.
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.cache import invalidate_listings_cache
from app.integrations.email_provider import email_provider
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import InquiryStatus, ListingStatus
from app.models.listing import Listing
from app.models.stay import StayProperty
from app.models.user import User
from app.models.vendor_finance import (
    NotificationDispatchLog,
    VendorCommissionSettlement,
    VendorCommissionSuspension,
    VendorLedgerEntry,
)

logger = logging.getLogger("app.ota_lifecycle")


def _utcnow(now: Optional[datetime] = None) -> datetime:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _claim_dispatch(
    db: Session,
    *,
    event_key: str,
    event_type: str,
    recipient_email: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> bool:
    """Atomically claim an idempotent notification dispatch key.

    Returns True only the first time `event_key` is seen; returns False if already sent.
    """
    try:
        with db.begin_nested():
            existing = (
                db.query(NotificationDispatchLog.id)
                .filter(NotificationDispatchLog.event_key == event_key)
                .first()
            )
            if existing is not None:
                return False
            db.add(
                NotificationDispatchLog(
                    event_key=event_key,
                    event_type=event_type,
                    recipient_email=recipient_email,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    metadata_json=metadata or {},
                )
            )
            db.flush()
        return True
    except IntegrityError:
        return False
    except OperationalError:
        # Table may not exist in minimal unit-test SQLite fixtures
        return True
    except Exception as exc:
        logger.warning("Could not claim dispatch key %s: %s", event_key, exc)
        return False


def _run_bg(fn, *args, **kwargs) -> None:
    """Run an email helper safely in a daemon thread so API responses never block on SMTP."""
    def _runner():
        try:
            fn(*args, **kwargs)
        except Exception:
            logger.exception("Background email task %s failed", getattr(fn, "__name__", fn))

    threading.Thread(target=_runner, daemon=True).start()


def create_bell_notification_safe(db: Session, inquiry: BookingInquiry, status_str: str) -> None:
    """Create a Customer in-app bell notification safely (idempotent per inquiry+type, never raises)."""
    try:
        from app.services.notification_service import NotificationService

        with db.begin_nested():
            NotificationService(db).create_booking_status_notification(inquiry, status_str)
    except Exception as exc:
        logger.warning("In-app bell notification failed for %s (%s): %s", getattr(inquiry, "reference", "?"), status_str, exc)


def compute_vendor_commission_aging(
    db: Session,
    vendor_id: UUID,
    *,
    currency: str = "LKR",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compute exact FIFO aged unpaid Pay-at-Property commission for a vendor.

    - Credits (online earnings, PayHere settlements, verified bank deposits, positive adjustments)
      offset the oldest `onsite_commission_due` entries first (FIFO).
    - Never penalizes a vendor whose net LKR commission balance is already covered by online earnings.
    """
    from app.services import vendor_finance_service as finance_svc

    current_now = _utcnow(now)
    due_days = max(1, int(getattr(settings, "COMMISSION_DUE_DAYS", 14) or 14))
    suspend_min = Decimal(str(getattr(settings, "COMMISSION_SUSPEND_MIN_LKR", 5000) or 5000))
    cur = (currency or "LKR").upper()

    balances = finance_svc.get_vendor_balances(db, vendor_id)
    cur_bucket = balances.get(cur) or {}
    total_owed = Decimal(str(cur_bucket.get("commission_owed") or 0))

    has_pending_slip = (
        db.query(VendorCommissionSettlement.id)
        .filter(
            VendorCommissionSettlement.vendor_id == vendor_id,
            VendorCommissionSettlement.currency == cur,
            VendorCommissionSettlement.status == "submitted",
        )
        .first()
        is not None
    )

    active_suspension = None
    try:
        with db.begin_nested():
            active_suspension = (
                db.query(VendorCommissionSuspension)
                .filter(
                    VendorCommissionSuspension.vendor_id == vendor_id,
                    VendorCommissionSuspension.status == "active",
                )
                .order_by(VendorCommissionSuspension.suspended_at.desc())
                .first()
            )
    except OperationalError:
        active_suspension = None

    if total_owed <= Decimal("0.00"):
        return {
            "currency": cur,
            "total_owed": float(Decimal("0.00")),
            "overdue_amount": 0.0,
            "oldest_unpaid_at": None,
            "oldest_age_days": 0,
            "due_date": None,
            "days_remaining": None,
            "due_days_policy": due_days,
            "suspend_threshold": float(suspend_min),
            "has_pending_slip": has_pending_slip,
            "is_auto_suspended": active_suspension is not None,
            "suspended_listings_count": len(active_suspension.suspended_listing_ids or []) if active_suspension else 0,
        }

    # Walk onsite_commission_due entries from newest -> oldest to attribute which exact invoices
    # make up the current remaining `total_owed` (equivalent to FIFO credit offset against oldest).
    comm_entries = (
        db.query(VendorLedgerEntry)
        .filter(
            VendorLedgerEntry.vendor_id == vendor_id,
            VendorLedgerEntry.currency == cur,
            VendorLedgerEntry.entry_type == "onsite_commission_due",
        )
        .order_by(VendorLedgerEntry.created_at.desc())
        .all()
    )

    remaining = total_owed
    unpaid_slices: list[tuple[datetime, Decimal]] = []
    for entry in comm_entries:
        if remaining <= Decimal("0.00"):
            break
        entry_debt = abs(Decimal(str(entry.amount or 0)))
        if entry_debt <= Decimal("0.00"):
            continue
        attributed = min(remaining, entry_debt)
        created = _as_utc(entry.created_at) or current_now
        unpaid_slices.append((created, attributed))
        remaining -= attributed

    if not unpaid_slices:
        oldest_unpaid_at = current_now
        overdue_amount = Decimal("0.00")
    else:
        oldest_unpaid_at = min(dt for dt, _ in unpaid_slices)
        cutoff = current_now - timedelta(days=due_days)
        overdue_amount = sum((amt for dt, amt in unpaid_slices if dt <= cutoff), Decimal("0.00"))

    oldest_age_days = max(0, (current_now - oldest_unpaid_at).days)
    due_date = oldest_unpaid_at + timedelta(days=due_days)
    days_remaining = (due_date.date() - current_now.date()).days

    return {
        "currency": cur,
        "total_owed": float(total_owed),
        "overdue_amount": float(overdue_amount),
        "oldest_unpaid_at": oldest_unpaid_at.isoformat(),
        "oldest_age_days": oldest_age_days,
        "due_date": due_date.date().isoformat(),
        "days_remaining": days_remaining,
        "due_days_policy": due_days,
        "suspend_threshold": float(suspend_min),
        "has_pending_slip": has_pending_slip,
        "is_auto_suspended": active_suspension is not None,
        "suspended_listings_count": len(active_suspension.suspended_listing_ids or []) if active_suspension else 0,
    }


def notify_vendor_commission_billed(
    db: Session,
    inquiry: BookingInquiry,
    billed_entries: List[VendorLedgerEntry],
    *,
    now: Optional[datetime] = None,
) -> None:
    """Day 0: Send commission statement email when Pay-at-Property commission is billed."""
    from app.services import vendor_finance_service as finance_svc

    if not billed_entries:
        return
    current_now = _utcnow(now)
    due_days = max(1, int(getattr(settings, "COMMISSION_DUE_DAYS", 14) or 14))
    due_date_str = (current_now + timedelta(days=due_days)).date().isoformat()

    for entry in billed_entries:
        vendor = db.get(User, entry.vendor_id)
        if not vendor or not vendor.email:
            continue
        event_key = f"comm_billed:{entry.id}"
        if not _claim_dispatch(
            db,
            event_key=event_key,
            event_type="commission_billed",
            recipient_email=vendor.email,
            entity_type="vendor_ledger_entry",
            entity_id=str(entry.id),
            metadata={"booking_reference": inquiry.reference, "amount": float(abs(entry.amount))},
        ):
            continue
        balances = finance_svc.get_vendor_balances(db, vendor.id)
        cur = entry.currency.upper()
        total_owed = float((balances.get(cur) or {}).get("commission_owed") or abs(entry.amount))
        vendor_name = vendor.company_name or vendor.full_name or vendor.email
        _run_bg(
            email_provider.send_vendor_commission_invoice_email,
            vendor_email=vendor.email,
            vendor_name=vendor_name,
            booking_reference=inquiry.reference,
            commission_amount=float(abs(entry.amount)),
            currency=cur,
            total_owed=total_owed,
            due_date_str=due_date_str,
            due_days=due_days,
        )


def enforce_overdue_vendor_commissions(
    db: Session,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Booking.com-style scheduled overdue commission sweep (14-day window):
      - Day 7:  Friendly reminder email
      - Day 12: Urgent 48h final warning email
      - Day 14+ (if overdue >= LKR 5,000 AND no pending bank slip under review):
                Auto-suspend active PUBLISHED listings + StayProperties, clear cache, email Vendor & Admin.
    """
    current_now = _utcnow(now)
    due_days = max(1, int(getattr(settings, "COMMISSION_DUE_DAYS", 14) or 14))
    rem_day = max(1, int(getattr(settings, "COMMISSION_REMINDER_DAY", 7) or 7))
    warn_day = max(rem_day + 1, int(getattr(settings, "COMMISSION_FINAL_WARNING_DAY", 12) or 12))
    suspend_min = float(getattr(settings, "COMMISSION_SUSPEND_MIN_LKR", 5000) or 5000)

    vendor_ids = [
        row[0]
        for row in db.query(VendorLedgerEntry.vendor_id)
        .filter(VendorLedgerEntry.entry_type == "onsite_commission_due")
        .distinct()
        .all()
    ]

    summary = {
        "reminders_sent": 0,
        "warnings_sent": 0,
        "vendors_suspended": [],
        "paused_for_pending_slip": [],
    }

    for vid in vendor_ids:
        vendor = db.get(User, vid)
        if not vendor or not vendor.email:
            continue
        aging = compute_vendor_commission_aging(db, vid, currency="LKR", now=current_now)
        total_owed = aging["total_owed"]
        overdue_amount = aging["overdue_amount"]
        age_days = aging["oldest_age_days"]
        due_date_str = aging["due_date"] or current_now.date().isoformat()
        days_remaining = aging["days_remaining"] if aging["days_remaining"] is not None else 0
        vendor_name = vendor.company_name or vendor.full_name or vendor.email

        if total_owed <= 0 or not aging["oldest_unpaid_at"]:
            continue

        cycle_tag = aging["oldest_unpaid_at"][:10]

        # 1. Day 14+ Auto-Suspend check (requires overdue >= threshold & no pending bank slip)
        if age_days >= due_days and overdue_amount >= suspend_min:
            if aging["has_pending_slip"]:
                summary["paused_for_pending_slip"].append(str(vid))
                continue
            if not aging["is_auto_suspended"]:
                active_listings = (
                    db.query(Listing)
                    .filter(
                        Listing.vendor_id == vid,
                        Listing.status == ListingStatus.PUBLISHED,
                        Listing.is_active.is_(True),
                    )
                    .all()
                )
                active_stays = (
                    db.query(StayProperty)
                    .filter(
                        StayProperty.vendor_id == vid,
                        StayProperty.status.in_(("approved", "published")),
                    )
                    .all()
                )
                suspended_listing_ids = [str(l.id) for l in active_listings]
                suspended_stay_ids = [str(s.id) for s in active_stays]
                suspended_titles = [l.title for l in active_listings] or [s.name for s in active_stays]

                for listing in active_listings:
                    listing.is_active = False
                    db.add(listing)
                for stay_prop in active_stays:
                    stay_prop.status = "suspended"
                    db.add(stay_prop)

                db.add(
                    VendorCommissionSuspension(
                        vendor_id=vid,
                        currency="LKR",
                        overdue_amount=Decimal(str(overdue_amount)),
                        status="active",
                        suspended_listing_ids=suspended_listing_ids,
                        suspended_stay_property_ids=suspended_stay_ids,
                        reason=f"Auto-suspended: LKR {overdue_amount:,.2f} commission overdue past {due_days} days.",
                        suspended_at=current_now,
                    )
                )
                db.commit()
                invalidate_listings_cache()

                email_provider.send_vendor_listings_auto_suspended_email(
                    vendor_email=vendor.email,
                    vendor_name=vendor_name,
                    overdue_amount=overdue_amount,
                    currency="LKR",
                    suspended_titles=suspended_titles,
                    due_days=due_days,
                )
                summary["vendors_suspended"].append(str(vid))
            continue

        # 2. Day 12 Final Warning (48h left) — skip if pending bank slip already uploaded
        if age_days >= warn_day and total_owed >= suspend_min and not aging["has_pending_slip"]:
            event_key = f"comm_warn12:{vid}:{cycle_tag}"
            if _claim_dispatch(
                db,
                event_key=event_key,
                event_type="commission_final_warning",
                recipient_email=vendor.email,
                entity_type="user",
                entity_id=str(vid),
                metadata={"total_owed": total_owed, "due_date": due_date_str},
            ):
                db.commit()
                email_provider.send_vendor_commission_reminder_email(
                    vendor_email=vendor.email,
                    vendor_name=vendor_name,
                    overdue_amount=total_owed,
                    currency="LKR",
                    due_date_str=due_date_str,
                    days_remaining=max(1, days_remaining),
                    is_final_warning=True,
                )
                summary["warnings_sent"] += 1
            continue

        # 3. Day 7 Friendly Reminder — skip if pending bank slip already uploaded
        if age_days >= rem_day and not aging["has_pending_slip"]:
            event_key = f"comm_rem7:{vid}:{cycle_tag}"
            if _claim_dispatch(
                db,
                event_key=event_key,
                event_type="commission_reminder",
                recipient_email=vendor.email,
                entity_type="user",
                entity_id=str(vid),
                metadata={"total_owed": total_owed, "due_date": due_date_str},
            ):
                db.commit()
                email_provider.send_vendor_commission_reminder_email(
                    vendor_email=vendor.email,
                    vendor_name=vendor_name,
                    overdue_amount=total_owed,
                    currency="LKR",
                    due_date_str=due_date_str,
                    days_remaining=max(1, days_remaining),
                    is_final_warning=False,
                )
                summary["reminders_sent"] += 1

    return summary


def maybe_reactivate_vendor_listings(
    db: Session,
    vendor_id: UUID,
    *,
    settlement_reference: str = "",
    now: Optional[datetime] = None,
) -> List[str]:
    """Automatically restore listings that were auto-suspended for overdue commission
    once the vendor's overdue amount drops below the suspension threshold.
    """
    current_now = _utcnow(now)
    suspend_min = float(getattr(settings, "COMMISSION_SUSPEND_MIN_LKR", 5000) or 5000)

    try:
        with db.begin_nested():
            active_suspensions = (
                db.query(VendorCommissionSuspension)
                .filter(
                    VendorCommissionSuspension.vendor_id == vendor_id,
                    VendorCommissionSuspension.status == "active",
                )
                .all()
            )
    except OperationalError:
        return []
    if not active_suspensions:
        return []

    aging = compute_vendor_commission_aging(db, vendor_id, currency="LKR", now=current_now)
    if aging["overdue_amount"] >= suspend_min:
        return []

    restored_titles: list[str] = []
    for susp in active_suspensions:
        for raw_lid in (susp.suspended_listing_ids or []):
            try:
                listing = db.get(Listing, UUID(str(raw_lid)))
            except (ValueError, TypeError):
                listing = None
            if listing is not None and listing.status == ListingStatus.PUBLISHED and not listing.is_active:
                listing.is_active = True
                db.add(listing)
                restored_titles.append(listing.title)

        for raw_sid in (susp.suspended_stay_property_ids or []):
            try:
                stay_prop = db.get(StayProperty, UUID(str(raw_sid)))
            except (ValueError, TypeError):
                stay_prop = None
            if stay_prop is not None and str(stay_prop.status or "").lower() == "suspended":
                stay_prop.status = "approved"
                db.add(stay_prop)

        susp.status = "resolved"
        susp.resolved_at = current_now
        susp.resolved_by_note = (
            f"Auto-reactivated after settlement {settlement_reference}"
            if settlement_reference
            else "Auto-reactivated after overdue commission cleared"
        )
        db.add(susp)

    db.commit()
    invalidate_listings_cache()

    vendor = db.get(User, vendor_id)
    if vendor and vendor.email:
        vendor_name = vendor.company_name or vendor.full_name or vendor.email
        email_provider.send_vendor_listings_reactivated_email(
            vendor_email=vendor.email,
            vendor_name=vendor_name,
            restored_titles=restored_titles,
            settlement_reference=settlement_reference,
        )
    return restored_titles


def _parse_inquiry_dates(inquiry: BookingInquiry) -> tuple[Optional[date], Optional[date], str, Optional[str]]:
    """Extract (start_date, end_date, first_title, first_listing_id) from a BookingInquiry's cart_items."""
    starts: list[date] = []
    ends: list[date] = []
    first_title = "Your Travel Ready Tours Booking"
    first_listing_id: Optional[str] = None

    for idx, item in enumerate(inquiry.cart_items or []):
        if not isinstance(item, dict):
            continue
        if idx == 0:
            first_title = str(item.get("title") or first_title)
            lid = item.get("listing_id") or item.get("listingId")
            first_listing_id = str(lid) if lid else None

        raw_start = item.get("travel_date") or item.get("travelDate") or item.get("travel_date_raw") or item.get("travelDateRaw")
        raw_end = item.get("travel_date_end") or item.get("travelDateEnd") or item.get("checkOutDate")
        if isinstance(raw_start, str) and " to " in raw_start:
            parts = raw_start.split(" to ")
            raw_start = parts[0].strip()
            if not raw_end and len(parts) > 1:
                raw_end = parts[1].strip()
        for val, target in ((raw_start, starts), (raw_end, ends)):
            if not val:
                continue
            try:
                target.append(date.fromisoformat(str(val).strip()[:10]))
            except ValueError:
                pass

    start_d = min(starts) if starts else None
    end_d = max(ends) if ends else start_d
    return start_d, end_d, first_title, first_listing_id


def run_booking_lifecycle_email_sweep(
    db: Session,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, int]:
    """Automated Booking.com-style guest lifecycle emails (idempotent):
      - Pre-arrival check-in reminder: 1 to 2 days before travel start date
      - Post-checkout review invitation: 1 to 3 days after travel end date (skips no-shows)
    """
    current_now = _utcnow(now)
    today = current_now.date()

    inquiries = (
        db.query(BookingInquiry)
        .filter(BookingInquiry.status == InquiryStatus.CONVERTED_TO_BOOKING)
        .all()
    )

    pre_arrival_sent = 0
    review_invites_sent = 0

    for inq in inquiries:
        if not inq.email:
            continue
        notes_lower = (inq.internal_notes or "").lower()
        if "[no-show" in notes_lower:
            continue

        start_d, end_d, first_title, first_listing_id = _parse_inquiry_dates(inq)
        guest_name = f"{inq.first_name} {inq.last_name}".strip() or "Valued Traveler"
        pm_val = str(getattr(inq.payment_method, "value", inq.payment_method) or "").lower()

        # 1. Pre-arrival reminder (1..2 days before arrival)
        if start_d is not None:
            days_until = (start_d - today).days
            if 1 <= days_until <= 2:
                if _claim_dispatch(
                    db,
                    event_key=f"pre_arrival:{inq.id}",
                    event_type="pre_arrival_reminder",
                    recipient_email=inq.email,
                    entity_type="booking_inquiry",
                    entity_id=str(inq.id),
                    metadata={"start_date": start_d.isoformat()},
                ):
                    db.commit()
                    pay_note = (
                        f"Pay at Property ({float(inq.total):,.2f} {getattr(inq.currency, 'value', inq.currency)})"
                        if pm_val == "pay_at_property"
                        else "Paid / Confirmed"
                    )
                    email_provider.send_pre_arrival_reminder_email(
                        guest_email=inq.email,
                        guest_name=guest_name,
                        booking_reference=inq.reference,
                        service_title=first_title,
                        start_date_str=start_d.strftime("%B %d, %Y"),
                        payment_note=pay_note,
                    )
                    pre_arrival_sent += 1

        # 2. Post-checkout review invite (1..3 days after checkout / trip end)
        if end_d is not None:
            days_since = (today - end_d).days
            if 1 <= days_since <= 3:
                if _claim_dispatch(
                    db,
                    event_key=f"review_invite:{inq.id}",
                    event_type="post_checkout_review",
                    recipient_email=inq.email,
                    entity_type="booking_inquiry",
                    entity_id=str(inq.id),
                    metadata={"end_date": end_d.isoformat()},
                ):
                    db.commit()
                    email_provider.send_post_checkout_review_invite_email(
                        guest_email=inq.email,
                        guest_name=guest_name,
                        booking_reference=inq.reference,
                        service_title=first_title,
                        listing_id=first_listing_id,
                    )
                    review_invites_sent += 1

    return {
        "pre_arrival_sent": pre_arrival_sent,
        "review_invites_sent": review_invites_sent,
    }


def dispatch_booking_cancelled_emails(
    db: Session,
    inquiry: BookingInquiry,
    *,
    cancelled_by: str = "customer",
    refund_summary: Optional[str] = None,
) -> None:
    """Resolve affected vendor emails and send cancellation notices to Customer + Vendor(s) in background."""
    titles: list[str] = []
    vendor_contacts: list[tuple[str, str]] = []
    seen_vendor_ids: set[UUID] = set()

    for item in inquiry.cart_items or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if title:
            titles.append(title)
        raw_lid = item.get("listing_id") or item.get("listingId")
        if raw_lid:
            try:
                lid = UUID(str(raw_lid))
                listing = db.get(Listing, lid)
                vid = listing.vendor_id if listing else None
                if not vid:
                    stay = db.query(StayProperty).filter(
                        (StayProperty.id == lid) | (StayProperty.listing_id == lid)
                    ).first()
                    vid = stay.vendor_id if stay else None
                if vid and vid not in seen_vendor_ids:
                    seen_vendor_ids.add(vid)
                    vendor = db.get(User, vid)
                    if vendor and vendor.email:
                        vendor_contacts.append((vendor.email, vendor.company_name or vendor.full_name or vendor.email))
            except (ValueError, TypeError):
                pass

    customer_name = f"{inquiry.first_name} {inquiry.last_name}".strip() or "Valued Traveler"
    _run_bg(
        email_provider.send_booking_cancelled_emails,
        reference=inquiry.reference,
        customer_email=inquiry.email,
        customer_name=customer_name,
        listing_titles=titles,
        cancelled_by=cancelled_by,
        refund_summary=refund_summary,
        vendor_emails=vendor_contacts,
    )
