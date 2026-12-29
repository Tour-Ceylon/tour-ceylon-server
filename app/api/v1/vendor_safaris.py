import logging
from datetime import date, datetime, timedelta
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.config.database import get_db
from app.models.availabilityCalendar import AvailabilityCalendar
from app.models.enum import UserRole
from app.models.listing import Listing
from app.models.listingBlock import ListingBlock
from app.models.listingVariant import ListingVariant
from app.models.user import User
from app.schemas.safari_schema import (
    SafariBlockCreate,
    SafariBlockListResponse,
    SafariBlockResponse,
    SafariCalendarEntry,
    SafariCalendarResponse,
    SafariVariantCalendar,
)

router = APIRouter()
logger = logging.getLogger("app.vendor_safaris")


def _resolve_safari_variant_capacity(safari_detail, variant: ListingVariant) -> int:
    unit_val = str(getattr(variant.booking_unit, "value", variant.booking_unit) or "").lower()
    ex_det = (getattr(safari_detail, "extra_details", None) or {}) if safari_detail else {}
    if not isinstance(ex_det, dict):
        ex_det = {}

    pkgs = ex_det.get("jeepPackages") or ex_det.get("safariPackages") or []
    v_name = str(variant.name or "").strip().lower()
    matched_pkg = next(
        (
            p
            for p in pkgs
            if isinstance(p, dict)
            and p.get("name")
            and str(p["name"]).strip().lower() == v_name
        ),
        None,
    )
    if matched_pkg is None:
        matched_pkg = next(
            (
                p
                for p in pkgs
                if isinstance(p, dict)
                and p.get("name")
                and str(p["name"]).strip().lower() in v_name
            ),
            None,
        )

    raw_avail = matched_pkg.get("availableUnits") if matched_pkg else ex_det.get("availableUnits")
    try:
        avail_units = int(raw_avail or 0)
    except (ValueError, TypeError):
        avail_units = 0

    if unit_val == "per_person":
        raw_seats = variant.capacity_max or (matched_pkg.get("maxPassengers") if matched_pkg else 0) or 1
        seats_per_jeep = max(1, int(raw_seats))
        if avail_units > 0:
            return avail_units * seats_per_jeep
        return seats_per_jeep

    if avail_units > 0:
        return avail_units
    return max(1, int(variant.capacity_max or 1))


def _block_applies_to_slot(block_slot: Optional[str], requested_slot: Optional[str]) -> bool:
    if not block_slot or not str(block_slot).strip():
        return True
    if not requested_slot or not str(requested_slot).strip():
        return False
    return str(block_slot).strip().lower() == str(requested_slot).strip().lower()


def require_safari_vendor(current_user: User = Depends(get_current_user)) -> User:
    role = current_user.role.value if hasattr(current_user.role, "value") else current_user.role
    if role in {UserRole.ADMIN.value, "ADMIN", "admin"}:
        return current_user
    if role != UserRole.VENDOR.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only vendors or admins can manage safaris")
    if current_user.vendor_status != "approved":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Vendor is not approved")
    return current_user


def ensure_safari_access(db: Session, current_user: User, listing_id: UUID) -> Listing:
    listing = db.query(Listing).filter(Listing.id == listing_id).first()
    if not listing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Safari listing not found")

    role = current_user.role.value if hasattr(current_user.role, "value") else current_user.role
    if role not in {UserRole.ADMIN.value, "ADMIN", "admin"}:
        if listing.vendor_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to manage this safari")
    return listing


@router.get("/{listing_id}/blocks", response_model=SafariBlockListResponse)
def get_safari_blocks(
    listing_id: UUID,
    start_date: date = Query(None, alias="startDate"),
    end_date: date = Query(None, alias="endDate"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_safari_vendor),
):
    ensure_safari_access(db, current_user, listing_id)
    query = db.query(ListingBlock).filter(ListingBlock.listing_id == listing_id)
    if start_date:
        query = query.filter(ListingBlock.end_date >= start_date)
    if end_date:
        query = query.filter(ListingBlock.start_date <= end_date)
    blocks = query.all()
    return SafariBlockListResponse(blocks=blocks)


@router.post("/{listing_id}/blocks", status_code=status.HTTP_201_CREATED)
def create_safari_block(
    listing_id: UUID,
    payload: SafariBlockCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_safari_vendor),
):
    ensure_safari_access(db, current_user, listing_id)

    start_d = datetime.strptime(payload.startDate, "%Y-%m-%d").date()
    end_d = datetime.strptime(payload.endDate, "%Y-%m-%d").date()
    if end_d < start_d:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="endDate must be on or after startDate",
        )

    clean_time_slot = (
        payload.time_slot.strip()[:60]
        if isinstance(payload.time_slot, str) and payload.time_slot.strip()
        else None
    )

    # If no variants are provided, block the whole listing (or listing + slot)
    if not payload.variantIds:
        block = ListingBlock(
            listing_id=listing_id,
            variant_id=None,
            start_date=start_d,
            end_date=end_d,
            time_slot=clean_time_slot,
            reason=payload.reason,
            block_type=payload.blockType,
        )
        db.add(block)
        db.commit()
        db.refresh(block)
        return SafariBlockResponse.model_validate(block)

    created_blocks = []
    for var_id in payload.variantIds:
        block = ListingBlock(
            listing_id=listing_id,
            variant_id=UUID(var_id),
            start_date=start_d,
            end_date=end_d,
            time_slot=clean_time_slot,
            reason=payload.reason,
            block_type=payload.blockType,
        )
        db.add(block)
        created_blocks.append(block)

    db.commit()
    for block in created_blocks:
        db.refresh(block)
    return {
        "message": "Blocks created",
        "count": len(created_blocks),
        "blocks": [SafariBlockResponse.model_validate(b) for b in created_blocks],
    }


@router.delete("/{listing_id}/blocks/{block_id}", status_code=status.HTTP_204_NO_CONTENT)
def release_safari_block(
    listing_id: UUID,
    block_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_safari_vendor),
):
    ensure_safari_access(db, current_user, listing_id)
    block = db.query(ListingBlock).filter(ListingBlock.id == block_id, ListingBlock.listing_id == listing_id).first()
    if not block:
        raise HTTPException(status_code=404, detail="Block not found")

    db.delete(block)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{listing_id}/calendar", response_model=SafariCalendarResponse)
def get_safari_calendar(
    listing_id: UUID,
    start_date: date = Query(..., alias="startDate"),
    end_date: date = Query(..., alias="endDate"),
    time_slot: Optional[str] = Query(None, alias="timeSlot"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_safari_vendor),
):
    listing = ensure_safari_access(db, current_user, listing_id)
    if end_date < start_date:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="endDate must be on or after startDate")

    clean_slot = time_slot.strip() if isinstance(time_slot, str) and time_slot.strip() else None

    variants = db.query(ListingVariant).filter(
        ListingVariant.listing_id == listing_id,
        ListingVariant.is_active == True,
    ).all()

    blocks = db.query(ListingBlock).filter(
        ListingBlock.listing_id == listing_id,
        ListingBlock.end_date >= start_date,
        ListingBlock.start_date <= end_date,
    ).all()

    variant_ids = [v.id for v in variants]
    cal_by_variant_day: dict[tuple[UUID, date], list[AvailabilityCalendar]] = {}
    if variant_ids:
        cal_rows = (
            db.query(AvailabilityCalendar)
            .filter(
                AvailabilityCalendar.variant_id.in_(variant_ids),
                func.date(AvailabilityCalendar.service_date) >= start_date,
                func.date(AvailabilityCalendar.service_date) <= end_date,
            )
            .all()
        )
        for row in cal_rows:
            row_date = (
                row.service_date.date()
                if isinstance(row.service_date, datetime)
                else row.service_date
            )
            if row_date is not None:
                cal_by_variant_day.setdefault((row.variant_id, row_date), []).append(row)

    safari_detail = getattr(listing, "safari_detail", None)

    days: list[date] = []
    cur = start_date
    while cur <= end_date:
        days.append(cur)
        cur += timedelta(days=1)

    entries = []
    for v in variants:
        base_total_units = _resolve_safari_variant_capacity(safari_detail, v)
        variant_blocks = [b for b in blocks if b.variant_id is None or b.variant_id == v.id]
        variant_entries = []
        for day in days:
            day_blocks = [b for b in variant_blocks if b.start_date <= day <= b.end_date]
            blocked_slots = sorted({
                b.time_slot.strip()
                for b in day_blocks
                if isinstance(b.time_slot, str) and b.time_slot.strip()
            })
            is_blocked = any(
                _block_applies_to_slot(getattr(b, "time_slot", None), clean_slot)
                for b in day_blocks
            )

            day_cals = cal_by_variant_day.get((v.id, day), [])
            if clean_slot is not None:
                matching_cals = [
                    r for r in day_cals
                    if isinstance(r.time_slot, str)
                    and r.time_slot.strip().lower() == clean_slot.lower()
                ]
            else:
                matching_cals = day_cals

            booked_units = sum(max(0, int(r.reserved_capacity or 0)) for r in matching_cals)
            total_units = base_total_units

            if is_blocked:
                blocked_units = max(0, total_units - booked_units) if booked_units > 0 else total_units
                available_units = 0
            else:
                blocked_units = 0
                available_units = max(0, total_units - booked_units)

            variant_entries.append(
                SafariCalendarEntry(
                    date=day.isoformat(),
                    available=available_units > 0,
                    total_units=total_units,
                    booked_units=booked_units,
                    blocked_units=blocked_units,
                    available_units=available_units,
                    blocked_slots=blocked_slots,
                )
            )
        entries.append(
            SafariVariantCalendar(
                id=v.id,
                name=v.name,
                entries=variant_entries,
            )
        )

    return SafariCalendarResponse(entries=entries)
