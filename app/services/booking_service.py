from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, List, Tuple, Any
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.logging import logger
from app.integrations.email_provider import email_provider
from app.models.booking import Booking
from app.models.bookingItem import BookingItem
from app.models.bookingTraveler import BookingTraveler
from app.models.bookingStatusHistory import BookingStatusHistory
from app.models.paymentTransactionHistory import PaymentTransaction
from app.models.enum import (
    AvailabilityStatus,
    BookingStatus,
    CurrencyCode,
    PaymentMethod,
    PaymentTransactionStatus,
    PaymentProvider,
    ListingType,
    ChangedByType,
)
from app.models.listing import Listing
from app.models.listingBlock import ListingBlock
from app.models.listingVariant import ListingVariant
from app.models.availabilityCalendar import AvailabilityCalendar
from app.models.stay import (
    StayBooking,
    StayBookingRoom,
    StayProperty,
    StayRoomType,
    StayRoomTypeCalendar,
    StayRoomUnit,
)
from app.schemas.booking_schema import (
    BookingCreate,
    BookingReceiptCreate,
    BookingResponse,
    ListingAvailabilityResponse,
    NightlyAvailability,
)


class BookingService:
    """Service class encapsulating business logic for booking, availability, and payment reconciliation."""

    def __init__(self, db: Session):
        self.db = db

    def _generate_booking_reference(self, listing_type: ListingType) -> str:
        base = uuid4().hex[:8].upper()
        if listing_type in (ListingType.HOTEL, ListingType.STAY):
            return f"BK-STY-{base}"
        elif listing_type == ListingType.SAFARI:
            return f"BK-SAF-{base}"
        elif listing_type in (ListingType.EXPERIENCE, ListingType.ACTIVITY):
            return f"BK-EXP-{base}"
        return f"TC-BKG-{base}"

    def _resolve_variant_daily_capacity(
        self,
        listing: Listing,
        variant: ListingVariant,
        *,
        detail_extra: Optional[dict[str, Any]] = None,
    ) -> int:
        from sqlalchemy.exc import OperationalError

        unit_val = str(getattr(variant.booking_unit, "value", variant.booking_unit) or "").lower()
        cap = variant.capacity_max or 10
        try:
            if listing.listing_type == ListingType.TOUR:
                tour_extra = detail_extra
                if tour_extra is None:
                    with self.db.begin_nested():
                        tour_det = getattr(listing, "tour_detail", None)
                    tour_extra = getattr(tour_det, "extra_details", None) if tour_det else None
                max_deps = int((tour_extra or {}).get("maxDeparturesPerDate") or 0) if isinstance(tour_extra, dict) else 0
                if unit_val == "per_package" or max_deps > 0:
                    return max_deps if max_deps > 0 else 20
            elif listing.listing_type == ListingType.SAFARI:
                ex_det = detail_extra
                if ex_det is None:
                    with self.db.begin_nested():
                        saf_det = getattr(listing, "safari_detail", None)
                    ex_det = (getattr(saf_det, "extra_details", None) or {}) if saf_det else {}
                pkgs = ex_det.get("jeepPackages") or ex_det.get("safariPackages") or []
                matched_pkg = next(
                    (
                        p
                        for p in pkgs
                        if isinstance(p, dict)
                        and p.get("name")
                        and str(p["name"]).lower() in str(variant.name or "").lower()
                    ),
                    None,
                )
                avail_units = int(matched_pkg.get("availableUnits") or 0) if matched_pkg else 0
                if unit_val == "per_person":
                    seats_per_jeep = max(1, int(variant.capacity_max or (matched_pkg.get("maxPassengers") if matched_pkg else 0) or 1))
                    if avail_units > 0:
                        return avail_units * seats_per_jeep
                elif avail_units > 0:
                    return avail_units
            elif listing.listing_type in (ListingType.EXPERIENCE, ListingType.ACTIVITY):
                ex_det = detail_extra
                if ex_det is None:
                    with self.db.begin_nested():
                        act_det = getattr(listing, "activity_detail", None)
                    ex_det = (getattr(act_det, "extra_details", None) or {}) if act_det else {}
                pkgs = (ex_det.get("packages") or []) if isinstance(ex_det, dict) else []
                matched_pkg = next(
                    (
                        p
                        for p in pkgs
                        if isinstance(p, dict)
                        and p.get("name")
                        and str(p["name"]).lower() == str(variant.name or "").lower()
                    ),
                    None,
                )
                if matched_pkg and int(matched_pkg.get("availableUnits") or 0) > 0:
                    return int(matched_pkg["availableUnits"])
        except OperationalError:
            pass
        except Exception:
            pass
        return max(1, int(cap))

    @staticmethod
    def _block_applies_to_slot(block_slot: Optional[str], requested_slot: Optional[str]) -> bool:
        if not block_slot or not str(block_slot).strip():
            return True
        if not requested_slot or not str(requested_slot).strip():
            return False
        return str(block_slot).strip().lower() == str(requested_slot).strip().lower()

    def get_listing_availability(
        self,
        listing_id: UUID,
        start_date: date,
        end_date: date,
        variant_id: Optional[UUID] = None,
        time_slot: Optional[str] = None,
    ) -> ListingAvailabilityResponse:
        """Query real-time per-night/per-day availability for a listing between start_date and end_date."""
        if end_date < start_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="end_date cannot be before start_date",
            )
        if end_date == start_date:
            # Single-day bookings (Safaris, Experiences, Day Tours) query a 1-day window
            end_date = start_date + timedelta(days=1)

        listing = self.db.query(Listing).filter(Listing.id == listing_id).first()
        if not listing:
            raise HTTPException(status_code=404, detail="Listing not found")

        clean_slot = time_slot.strip() if isinstance(time_slot, str) and time_slot.strip() else None
        nights_list: List[NightlyAvailability] = []
        variant_availability: Optional[dict[str, Any]] = None

        if listing.listing_type in (ListingType.HOTEL, ListingType.STAY):
            from collections import defaultdict
            from app.services.stay_inventory_service import StayInventoryService

            prop_row = (
                self.db.query(StayProperty.id)
                .filter((StayProperty.id == listing_id) | (StayProperty.listing_id == listing_id))
                .first()
            )
            property_id = prop_row[0] if prop_row else None
            stay_cal_by_date: dict[date, list[StayRoomTypeCalendar]] = defaultdict(list)

            if property_id:
                # Single batch query for the entire date window (avoids joining all historical stay bookings).
                cal_rows = (
                    self.db.query(StayRoomTypeCalendar)
                    .filter(
                        StayRoomTypeCalendar.property_id == property_id,
                        StayRoomTypeCalendar.stay_date >= start_date,
                        StayRoomTypeCalendar.stay_date < end_date,
                    )
                    .all()
                )
                for row in cal_rows:
                    stay_cal_by_date[row.stay_date].append(row)

                # Only query room_types + trigger calendar backfill when rows are actually missing.
                expected_nights = (end_date - start_date).days
                if len(stay_cal_by_date) < expected_nights:
                    rt_rows = (
                        self.db.query(StayRoomType.id)
                        .filter(StayRoomType.property_id == property_id)
                        .all()
                    )
                    room_type_ids = {r[0] for r in rt_rows}
                    if room_type_ids:
                        inv_service = StayInventoryService(self.db)
                        inv_service.refresh_calendar(
                            property_id, room_type_ids, start_date, end_date - timedelta(days=1)
                        )
                        stay_cal_by_date.clear()
                        cal_rows = (
                            self.db.query(StayRoomTypeCalendar)
                            .filter(
                                StayRoomTypeCalendar.property_id == property_id,
                                StayRoomTypeCalendar.stay_date >= start_date,
                                StayRoomTypeCalendar.stay_date < end_date,
                            )
                            .all()
                        )
                        for row in cal_rows:
                            stay_cal_by_date[row.stay_date].append(row)

            current = start_date
            while current < end_date:
                calendar_entries = stay_cal_by_date.get(current, [])
                if calendar_entries:
                    total = sum(e.total_units for e in calendar_entries)
                    booked = sum(e.booked_units for e in calendar_entries)
                    blocked = sum(e.blocked_units for e in calendar_entries)
                    avail = max(sum(e.available_units for e in calendar_entries), 0)
                else:
                    total, booked, blocked, avail = 1, 0, 0, 1

                day_status = "OPEN" if avail > 0 else "SOLD_OUT"
                nights_list.append(
                    NightlyAvailability(
                        date=current,
                        available_units=avail,
                        total_units=total,
                        booked_units=booked,
                        blocked_units=blocked,
                        price=None,
                        status=day_status,
                    )
                )
                current += timedelta(days=1)
        else:
            from sqlalchemy.exc import OperationalError

            v_query = self.db.query(ListingVariant).filter(
                ListingVariant.listing_id == listing_id,
                ListingVariant.is_active.isnot(False),
            )
            if variant_id is not None:
                v_query = v_query.filter(ListingVariant.id == variant_id)
            variants = v_query.all()

            blocks = self.db.query(ListingBlock).filter(
                ListingBlock.listing_id == listing_id,
                ListingBlock.start_date <= end_date,
                ListingBlock.end_date >= start_date,
            ).all()

            # Load category extra_details ONCE instead of once per variant (eliminates N SAVEPOINTs).
            detail_extra: dict[str, Any] = {}
            try:
                if listing.listing_type == ListingType.TOUR:
                    with self.db.begin_nested():
                        det = getattr(listing, "tour_detail", None)
                    detail_extra = (getattr(det, "extra_details", None) or {}) if det else {}
                elif listing.listing_type == ListingType.SAFARI:
                    with self.db.begin_nested():
                        det = getattr(listing, "safari_detail", None)
                    detail_extra = (getattr(det, "extra_details", None) or {}) if det else {}
                elif listing.listing_type in (ListingType.EXPERIENCE, ListingType.ACTIVITY):
                    with self.db.begin_nested():
                        det = getattr(listing, "activity_detail", None)
                    detail_extra = (getattr(det, "extra_details", None) or {}) if det else {}
            except OperationalError:
                detail_extra = {}

            variant_caps = {
                v.id: self._resolve_variant_daily_capacity(listing, v, detail_extra=detail_extra)
                for v in variants
            }
            variant_availability = {
                str(v.id): {
                    "variantId": str(v.id),
                    "name": v.name,
                    "bookingUnit": getattr(v.booking_unit, "value", str(v.booking_unit)),
                    "dailyCapacity": variant_caps[v.id],
                    "dates": {},
                }
                for v in variants
            }

            # Single batch query for ALL (variant, date) AvailabilityCalendar rows (eliminates N*M queries!).
            cal_map: dict[tuple[UUID, date], AvailabilityCalendar] = {}
            if variants:
                v_ids = [v.id for v in variants]
                cal_q = self.db.query(AvailabilityCalendar).filter(
                    AvailabilityCalendar.variant_id.in_(v_ids),
                    func.date(AvailabilityCalendar.service_date) >= start_date,
                    func.date(AvailabilityCalendar.service_date) < end_date,
                )
                if clean_slot is not None:
                    cal_q = cal_q.filter(AvailabilityCalendar.time_slot == clean_slot)
                else:
                    cal_q = cal_q.filter(AvailabilityCalendar.time_slot.is_(None))
                for cal_row in cal_q.all():
                    svc_d = cal_row.service_date.date() if isinstance(cal_row.service_date, datetime) else cal_row.service_date
                    cal_map[(cal_row.variant_id, svc_d)] = cal_row

            current = start_date
            while current < end_date:
                date_key = current.isoformat()
                listing_blocked = any(
                    b.start_date <= current <= b.end_date
                    and not b.variant_id
                    and self._block_applies_to_slot(getattr(b, "time_slot", None), clean_slot)
                    for b in blocks
                )
                if listing_blocked:
                    listing_cap = sum(variant_caps.values()) if variants else 1
                    total, booked, blocked, avail = listing_cap, 0, listing_cap, 0
                    for v in variants:
                        vcap = variant_caps[v.id]
                        variant_availability[str(v.id)]["dates"][date_key] = {
                            "total": vcap,
                            "booked": 0,
                            "blocked": vcap,
                            "available": 0,
                            "status": "BLOCKED",
                        }
                else:
                    if not variants:
                        total, booked, blocked, avail = 1, 0, 0, 1
                    else:
                        total, booked, blocked, avail = 0, 0, 0, 0
                        for variant in variants:
                            vcap = variant_caps[variant.id]
                            v_is_blocked = any(
                                b.start_date <= current <= b.end_date
                                and b.variant_id == variant.id
                                and self._block_applies_to_slot(getattr(b, "time_slot", None), clean_slot)
                                for b in blocks
                            )
                            if v_is_blocked:
                                blocked += vcap
                                total += vcap
                                variant_availability[str(variant.id)]["dates"][date_key] = {
                                    "total": vcap,
                                    "booked": 0,
                                    "blocked": vcap,
                                    "available": 0,
                                    "status": "BLOCKED",
                                }
                                continue

                            avail_cal = cal_map.get((variant.id, current))
                            if avail_cal:
                                v_total = avail_cal.total_capacity
                                v_booked = avail_cal.reserved_capacity
                                v_avail = max(0, avail_cal.available_capacity)
                            else:
                                v_total = vcap
                                v_booked = 0
                                v_avail = vcap

                            total += v_total
                            booked += v_booked
                            avail += v_avail
                            variant_availability[str(variant.id)]["dates"][date_key] = {
                                "total": v_total,
                                "booked": v_booked,
                                "blocked": 0,
                                "available": v_avail,
                                "status": "OPEN" if v_avail > 0 else "SOLD_OUT",
                            }

                day_status = "OPEN" if avail > 0 else "SOLD_OUT"
                nights_list.append(
                    NightlyAvailability(
                        date=current,
                        available_units=avail,
                        total_units=total,
                        booked_units=booked,
                        blocked_units=blocked,
                        price=None,
                        status=day_status,
                    )
                )
                current += timedelta(days=1)

        return ListingAvailabilityResponse(
            listing_id=listing_id,
            start_date=start_date,
            end_date=end_date,
            nights=nights_list,
            variant_availability=variant_availability,
        )

    @staticmethod
    def _extract_from_price(listing: Listing) -> Decimal:
        raw = getattr(listing, "from_price", None)
        if isinstance(raw, dict):
            raw = raw.get("amount")
        try:
            return Decimal(str(raw if raw is not None else 0))
        except Exception:
            return Decimal("0")

    def _resolve_item_pricing(
        self,
        item: Any,
        check_in: date,
        check_out: date,
        listing: Listing,
    ) -> Tuple[Decimal, Decimal]:
        """
        Derives legitimate server-side unit_price and total_price for a booking item.
        Ignores client-provided price tampering.
        """
        nights = Decimal(str(max(1, (check_out - check_in).days))) if listing.listing_type in (ListingType.HOTEL, ListingType.STAY) else Decimal("1")
        quantity = Decimal(str(max(1, getattr(item, "quantity", 1) or 1)))
        fallback_from_price = self._extract_from_price(listing)

        if listing.listing_type in (ListingType.HOTEL, ListingType.STAY):
            property_record = self.db.query(StayProperty).filter(StayProperty.listing_id == item.listing_id).first()
            if property_record and property_record.room_types:
                selected_rooms = getattr(item, "selected_rooms", None) or []
                if selected_rooms:
                    total_stay_price = Decimal("0")
                    total_stay_qty = Decimal("0")
                    for sr in selected_rooms:
                        qty = Decimal(str(sr.get("qty") or 1))
                        r_id = sr.get("roomId")
                        rt = None
                        if r_id:
                            try:
                                rt = self.db.query(StayRoomType).filter(
                                    StayRoomType.property_id == property_record.id,
                                    (StayRoomType.id == UUID(r_id)) | (StayRoomType.metadata_json['sourceVariantId'].astext == str(r_id))
                                ).first()
                            except (ValueError, TypeError):
                                pass
                        if not rt and sr.get("roomName"):
                            rt = self.db.query(StayRoomType).filter(
                                StayRoomType.property_id == property_record.id,
                                StayRoomType.name.ilike(f"%{sr.get('roomName').strip()}%")
                            ).first()
                        if not rt:
                            rt = property_record.room_types[0]
                        rate = Decimal(str(rt.base_price)) if rt.base_price is not None else fallback_from_price
                        total_stay_price += rate * qty * nights
                        total_stay_qty += qty
                    unit_price = (total_stay_price / total_stay_qty / nights).quantize(Decimal("0.01")) if total_stay_qty > 0 else fallback_from_price
                    total_price = total_stay_price.quantize(Decimal("0.01"))
                    return unit_price, total_price
                else:
                    rt = None
                    if getattr(item, "variant_id", None):
                        try:
                            rt = self.db.query(StayRoomType).filter(
                                StayRoomType.property_id == property_record.id,
                                (StayRoomType.id == item.variant_id) | (StayRoomType.metadata_json['sourceVariantId'].astext == str(item.variant_id))
                            ).first()
                        except (ValueError, TypeError):
                            pass
                    if not rt:
                        rt = property_record.room_types[0]
                    raw_rate = Decimal(str(rt.base_price)) if rt.base_price is not None else fallback_from_price
                    unit_price = raw_rate.quantize(Decimal("0.01"))
                    total_price = (unit_price * quantity * nights).quantize(Decimal("0.01"))
                    return unit_price, total_price
            else:
                unit_price = fallback_from_price.quantize(Decimal("0.01"))
                total_price = (unit_price * quantity * nights).quantize(Decimal("0.01"))
                return unit_price, total_price
        else:
            # Tour / Safari / Experience
            variant_id = getattr(item, "variant_id", None)
            if variant_id:
                variant = self.db.query(ListingVariant).filter(ListingVariant.id == variant_id).first()
                if variant and variant.pricing_rules:
                    rule = next((r for r in variant.pricing_rules if getattr(r, 'is_active', True)), None)
                    unit_price = Decimal(str(rule.amount)) if rule else fallback_from_price
                else:
                    unit_price = fallback_from_price
            else:
                unit_price = fallback_from_price

            unit_price = unit_price.quantize(Decimal("0.01"))
            total_price = (unit_price * quantity).quantize(Decimal("0.01"))
            return unit_price, total_price

    def create_booking(
        self,
        payload: BookingCreate,
        user_id: UUID,
        background_tasks: Optional[Any] = None,
    ) -> Booking:
        """
        Create a new booking with per-night availability locking and dual payment handling.

        The owner (user_id) comes from the authenticated token, never from the payload.
        """
        # Reject ONLINE payment method (reserved for future gateway)
        if payload.payment_method == PaymentMethod.ONLINE:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Online payment gateway is not configured yet. Please choose PAY_AT_PROPERTY or BANK_TRANSFER.",
            )

        if not payload.booking_items:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Booking must contain at least one item.",
            )

        first_item = payload.booking_items[0]
        check_in = payload.check_in_date or first_item.travel_date
        check_out = payload.check_out_date or (check_in + timedelta(days=1))
        if check_out <= check_in:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Check-out date must be after check-in date.",
            )

        listing = self.db.query(Listing).filter(Listing.id == first_item.listing_id).first()
        if not listing:
            raise HTTPException(status_code=404, detail="Listing not found")

        ref = self._generate_booking_reference(listing.listing_type)

        if payload.payment_method == PaymentMethod.PAY_AT_PROPERTY:
            booking_status = BookingStatus.CONFIRMED
            payment_status = PaymentTransactionStatus.PENDING
        else:  # BANK_TRANSFER
            booking_status = BookingStatus.PENDING
            payment_status = PaymentTransactionStatus.PENDING

        # Resolve prices server-side
        calculated_subtotal = Decimal("0")
        resolved_items = []
        for item in payload.booking_items:
            item_listing = self.db.query(Listing).filter(Listing.id == item.listing_id).first()
            if not item_listing:
                raise HTTPException(status_code=404, detail=f"Listing not found: {item.listing_id}")
            u_price, t_price = self._resolve_item_pricing(item, check_in, check_out, item_listing)
            calculated_subtotal += t_price
            resolved_items.append((item, u_price, t_price))

        tax_amount = (calculated_subtotal * Decimal("0.12")).quantize(Decimal("0.01"))
        total_amount = calculated_subtotal + tax_amount

        booking = Booking(
            booking_reference=ref,
            user_id=user_id,
            status=booking_status,
            total_amount=total_amount,
            currency=CurrencyCode.USD,
            payment_method=payload.payment_method,
            payment_status=payment_status,
            booked_at=datetime.now(timezone.utc),
        )
        self.db.add(booking)
        self.db.flush()

        # Audit history for booking creation
        status_hist = BookingStatusHistory(
            booking_id=booking.id,
            old_status=None,
            new_status=booking_status,
            changed_by_type=ChangedByType.USER,
            changed_by_user_id=user_id,
            changed_at=datetime.now(timezone.utc),
        )
        self.db.add(status_hist)

        for item_data, u_price, t_price in resolved_items:
            item_dict = item_data.model_dump()
            travelers_data = item_dict.pop("travelers", [])
            item_dict.pop("selected_rooms", None)
            item_dict.pop("selectedRooms", None)
            booking_item = BookingItem(
                booking_id=booking.id,
                listing_id=item_dict.get("listing_id"),
                variant_id=item_dict.get("variant_id"),
                travel_date=item_dict.get("travel_date"),
                quantity=item_dict.get("quantity"),
                unit_price=float(u_price),
                total_price=float(t_price),
            )
            self.db.add(booking_item)
            self.db.flush()

            for traveler_data in travelers_data:
                traveler = BookingTraveler(booking_item_id=booking_item.id, **traveler_data)
                self.db.add(traveler)
                
        check_in = payload.check_in_date or first_item.travel_date
        check_out = payload.check_out_date or (check_in + timedelta(days=1))

        if listing.listing_type in (ListingType.HOTEL, ListingType.STAY):
            self._process_stay_booking(booking, payload, first_item, check_in, check_out)
        else:
            self._process_variant_booking(booking, payload, listing, check_in, check_out)

        self.db.commit()

        # 5. Trigger Email Notifications asynchronously/background
        booking_data = {
            "booking_reference": ref,
            "guest_name": payload.guest_name or "Valued Guest",
            "guest_email": payload.guest_email,
            "guest_phone": payload.guest_phone,
            "special_requests": payload.special_requests,
            "total_amount": float(total_amount),
            "currency": "USD",
            "payment_method": payload.payment_method.value,
            "status": booking_status.value,
        }

        def _send_emails():
            try:
                if payload.payment_method == PaymentMethod.PAY_AT_PROPERTY:
                    email_provider.send_booking_confirmation_pay_at_property(booking_data)
                else:
                    email_provider.send_booking_bank_transfer_instructions(booking_data)
                email_provider.send_vendor_new_booking_alert(booking_data)
            except Exception as e:
                logger.error("Error dispatching booking notification emails: %s", str(e))

        if background_tasks:
            background_tasks.add_task(_send_emails)
        else:
            import threading
            threading.Thread(target=_send_emails, daemon=True).start()

        return self.get_booking_by_id(booking.id)


    def _process_stay_booking(self, booking, payload, first_item, check_in, check_out):
        property_record = (
            self.db.query(StayProperty)
            .filter(StayProperty.listing_id == first_item.listing_id)
            .first()
        )
        if not property_record:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Stay property record not found for this listing.",
            )
        if not property_record.room_types:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This stay property has no active room types available.",
            )

        from app.services.stay_inventory_service import StayInventoryService
        inv_service = StayInventoryService(self.db)

        # 1. Resolve target room types first
        rooms_to_book = []
        selected_rooms = first_item.selected_rooms or []
        if selected_rooms:
            for sr in selected_rooms:
                qty = int(sr.get("qty") or 1)
                r_id = sr.get("roomId")
                rt = None
                if r_id:
                    try:
                        rt = self.db.query(StayRoomType).filter(
                            StayRoomType.property_id == property_record.id,
                            (StayRoomType.id == UUID(r_id)) | (StayRoomType.metadata_json['sourceVariantId'].astext == str(r_id))
                        ).first()
                    except (ValueError, TypeError):
                        pass
                if not rt:
                    r_name = sr.get("roomName")
                    if r_name:
                        rt = self.db.query(StayRoomType).filter(
                            StayRoomType.property_id == property_record.id,
                            StayRoomType.name.ilike(f"%{r_name.strip()}%")
                        ).first()
                if not rt and property_record.room_types:
                    rt = property_record.room_types[0]
                if rt:
                    rooms_to_book.append({"room_type": rt, "qty": qty})
        else:
            rt = None
            if first_item.variant_id:
                try:
                    rt = self.db.query(StayRoomType).filter(
                        StayRoomType.property_id == property_record.id,
                        (StayRoomType.id == first_item.variant_id) | (StayRoomType.metadata_json['sourceVariantId'].astext == str(first_item.variant_id))
                    ).first()
                except (ValueError, TypeError):
                    pass
            if not rt and property_record.room_types:
                rt = property_record.room_types[0]
            if rt:
                rooms_to_book.append({"room_type": rt, "qty": first_item.quantity})

        if not rooms_to_book:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No valid rooms selected for this stay booking.",
            )

        # 2. Lock & decrement calendar for EACH resolved room type (SRV-PRC-06)
        night_dates = []
        curr = check_in
        while curr < check_out:
            night_dates.append(curr)
            curr += timedelta(days=1)
        night_dates.sort()

        for rb in rooms_to_book:
            room_type = rb["room_type"]
            needed_qty = rb["qty"]
            for night_date in night_dates:
                calendar_row = (
                    self.db.query(StayRoomTypeCalendar)
                    .filter(
                        StayRoomTypeCalendar.property_id == property_record.id,
                        StayRoomTypeCalendar.room_type_id == room_type.id,
                        StayRoomTypeCalendar.stay_date == night_date,
                    )
                    .with_for_update()
                    .first()
                )
                if not calendar_row:
                    total_units = len(room_type.room_units or []) or 1
                    calendar_row = StayRoomTypeCalendar(
                        property_id=property_record.id,
                        room_type_id=room_type.id,
                        stay_date=night_date,
                        total_units=total_units,
                        booked_units=0,
                        blocked_units=0,
                        available_units=total_units,
                    )
                    self.db.add(calendar_row)
                    self.db.flush()

                if calendar_row.available_units < needed_qty:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Selected room '{room_type.name}' is sold out on {night_date}.",
                    )

                calendar_row.available_units -= needed_qty
                calendar_row.booked_units += needed_qty

        stay_booking = StayBooking(
            booking_id=booking.id,
            property_id=property_record.id,
            status=booking.status,
            check_in_date=check_in,
            check_out_date=check_out,
            guest_name=payload.guest_name or "Guest",
            guest_email=payload.guest_email or "guest@tourceylon.com",
            guest_phone=payload.guest_phone,
            special_requests=payload.special_requests,
            metadata_json={},
        )
        self.db.add(stay_booking)
        self.db.flush()

        total_qty = sum(rb["qty"] for rb in rooms_to_book)
        per_unit_rate = Decimal(str(first_item.unit_price)) / Decimal(str(max(1, total_qty))) if total_qty > 0 else Decimal(0)
        if not first_item.unit_price:
            per_unit_rate = None

        # 3. Allocate physical room units; propagate conflicts (SRV-PRC-07)
        for rb in rooms_to_book:
            target_room_type = rb["room_type"]
            try:
                allocated_units = inv_service._allocate_room_units(
                    property_id=property_record.id,
                    room_type_id=target_room_type.id,
                    requested_count=rb["qty"],
                    check_in_date=check_in,
                    check_out_date=check_out,
                )
            except Exception as alloc_err:
                logger.error(f"Failed to allocate physical room units: {alloc_err}")
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Unable to allocate room units for '{target_room_type.name}': {alloc_err}",
                )

            if len(allocated_units) < rb["qty"]:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Only {len(allocated_units)} of {rb['qty']} requested rooms available for '{target_room_type.name}'.",
                )

            nightly_rate = per_unit_rate if per_unit_rate is not None else Decimal(str(target_room_type.base_price or 0))
            for unit in allocated_units:
                stay_booking_room = StayBookingRoom(
                    stay_booking_id=stay_booking.id,
                    room_unit_id=unit.id,
                    room_type_id=target_room_type.id,
                    check_in_date=check_in,
                    check_out_date=check_out,
                    nightly_rate=nightly_rate,
                    guests=1,
                    metadata_json={},
                )
                self.db.add(stay_booking_room)
            self.db.flush()

        try:
            room_type_ids = {rt.id for rt in (property_record.room_types or [])}
            if room_type_ids:
                inv_service.refresh_calendar(property_record.id, room_type_ids, check_in, check_out - timedelta(days=1))
        except Exception as cal_err:
            logger.warning(f"Could not refresh calendar after booking creation: {cal_err}")

    def _process_variant_booking(self, booking, payload, listing, check_in, check_out):
        night_dates = []
        curr = check_in
        while curr < check_out:
            night_dates.append(curr)
            curr += timedelta(days=1)
        night_dates.sort()

        for item in payload.booking_items:
            blocks = self.db.query(ListingBlock).filter(
                ListingBlock.listing_id == item.listing_id,
                ListingBlock.start_date <= check_out,
                ListingBlock.end_date >= check_in
            ).all()

            for night_date in night_dates:
                if any(b.start_date <= night_date <= b.end_date for b in blocks if not b.variant_id):
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Listing is blocked on {night_date}.")

                if item.variant_id:
                    if any(b.start_date <= night_date <= b.end_date for b in blocks if b.variant_id == item.variant_id):
                        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Selected variant is blocked on {night_date}.")

                    # Lock the parent ListingVariant row first to serialize first-booking calendar row creation.
                    variant_query = self.db.query(ListingVariant).filter(ListingVariant.id == item.variant_id)
                    try:
                        variant_query = variant_query.with_for_update()
                    except Exception:
                        pass
                    variant = variant_query.first()

                    avail_cal = self.db.query(AvailabilityCalendar).filter(
                        AvailabilityCalendar.variant_id == item.variant_id,
                        func.date(AvailabilityCalendar.service_date) == night_date
                    ).with_for_update().first()

                    if not avail_cal:
                        cap = variant.capacity_max or 1 if variant else 1
                        if cap < item.quantity:
                            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Insufficient capacity on {night_date}.")
                        avail_cal = AvailabilityCalendar(
                            variant_id=item.variant_id,
                            service_date=night_date,
                            total_capacity=cap,
                            reserved_capacity=item.quantity,
                            available_capacity=cap - item.quantity,
                            available_status=(
                                AvailabilityStatus.OPEN.value
                                if (cap - item.quantity) > 0
                                else AvailabilityStatus.SOLD_OUT.value
                            ),
                        )
                        self.db.add(avail_cal)
                        self.db.flush()
                    else:
                        if avail_cal.available_capacity < item.quantity:
                            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Insufficient capacity on {night_date}.")
                        avail_cal.available_capacity -= item.quantity
                        avail_cal.reserved_capacity += item.quantity
                        if avail_cal.available_capacity == 0:
                            avail_cal.available_status = AvailabilityStatus.SOLD_OUT.value
                else:
                    # Item without variant_id: check listing capacity if configured
                    listing_cap = getattr(listing, "capacity_max", None)
                    if listing_cap and listing_cap < item.quantity:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=f"Requested quantity ({item.quantity}) exceeds listing max capacity ({listing_cap}).",
                        )

    def get_booking_by_id(self, booking_id: UUID) -> Optional[Booking]:
        return (
            self.db.query(Booking)
            .options(joinedload(Booking.booking_items).joinedload(BookingItem.travelers))
            .filter(Booking.id == booking_id)
            .first()
        )

    def mark_as_paid(self, booking_id: UUID, changed_by_user_id: Optional[UUID] = None) -> Booking:
        """Mark a pending bank transfer booking as PAID / SUCCEEDED with pessimistic locking."""
        booking = (
            self.db.query(Booking)
            .filter(Booking.id == booking_id)
            .with_for_update()
            .first()
        )
        if not booking:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")

        if booking.status in (BookingStatus.EXPIRED, BookingStatus.CANCELLED):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot mark {booking.status.value} booking as paid.",
            )

        old_status = booking.status
        booking.payment_status = PaymentTransactionStatus.SUCCEEDED
        booking.status = BookingStatus.CONFIRMED

        # Audit trail
        history = BookingStatusHistory(
            booking_id=booking.id,
            old_status=old_status,
            new_status=BookingStatus.CONFIRMED,
            changed_by_type=ChangedByType.ADMIN if changed_by_user_id else ChangedByType.SYSTEM,
            changed_by_user_id=changed_by_user_id,
            changed_at=datetime.now(timezone.utc),
        )
        self.db.add(history)

        # Record immutable payment transaction ledger entry (SRV-PAY-01 / SRV-PAY-02)
        ref_id = f"MANUAL-{str(changed_by_user_id)[:8] if changed_by_user_id else 'SYSTEM'}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
        payment_tx = PaymentTransaction(
            booking_id=booking.id,
            provider=PaymentProvider.MANUAL,
            amount=float(booking.total_amount),
            currency=booking.currency,
            status=PaymentTransactionStatus.SUCCEEDED,
            external_reference=ref_id,
            created_at=datetime.now(timezone.utc),
        )
        self.db.add(payment_tx)

        stay_booking = (
            self.db.query(StayBooking)
            .filter(StayBooking.booking_id == booking.id)
            .first()
        )
        if stay_booking:
            stay_booking.status = BookingStatus.CONFIRMED

        self.db.commit()
        self.db.refresh(booking)
        return booking

    def submit_receipt(self, booking_id: UUID, payload: BookingReceiptCreate) -> Booking:
        """Submit bank transfer receipt reference and alert vendor."""
        booking = self.get_booking_by_id(booking_id)
        if not booking:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")

        booking_data = {
            "booking_reference": booking.booking_reference,
            "guest_name": "Customer",
            "guest_email": "customer@tourceylon.com",
            "total_amount": float(booking.total_amount),
            "currency": booking.currency.value,
        }

        try:
            email_provider.send_vendor_receipt_submission_alert(
                booking_data, payload.receipt_reference
            )
        except Exception as e:
            logger.error("Error sending receipt submission alert: %s", str(e))

        return booking

    def release_expired_bank_transfer_holds(self) -> int:
        """Auto-expire bank transfer holds older than 24h and re-increment per-night calendar availability."""
        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=24)
        expired_bookings = (
            self.db.query(Booking)
            .filter(
                Booking.payment_method == PaymentMethod.BANK_TRANSFER,
                Booking.status == BookingStatus.PENDING,
                Booking.created_at <= cutoff_time,
            )
            .with_for_update()
            .all()
        )

        released_count = 0
        for booking in expired_bookings:
            old_status = booking.status
            booking.status = BookingStatus.EXPIRED
            booking.payment_status = PaymentTransactionStatus.FAILED

            # Audit trail
            history = BookingStatusHistory(
                booking_id=booking.id,
                old_status=old_status,
                new_status=BookingStatus.EXPIRED,
                changed_by_type=ChangedByType.SYSTEM,
                changed_by_user_id=None,
                changed_at=datetime.now(timezone.utc),
            )
            self.db.add(history)

            for item in booking.booking_items:
                listing = self.db.query(Listing).filter(Listing.id == item.listing_id).first()
                if not listing: continue

                if listing.listing_type in (ListingType.HOTEL, ListingType.STAY):
                    stay_booking = self.db.query(StayBooking).filter(StayBooking.booking_id == booking.id).first()
                    if stay_booking:
                        curr = stay_booking.check_in_date
                        check_out = stay_booking.check_out_date
                        property_record = self.db.query(StayProperty).filter(StayProperty.listing_id == item.listing_id).first()
                        if property_record and property_record.room_types:
                            room_type = property_record.room_types[0]
                            while curr < check_out:
                                calendar_row = self.db.query(StayRoomTypeCalendar).filter(
                                    StayRoomTypeCalendar.property_id == property_record.id,
                                    StayRoomTypeCalendar.room_type_id == room_type.id,
                                    StayRoomTypeCalendar.stay_date == curr,
                                ).with_for_update().first()
                                if calendar_row:
                                    calendar_row.booked_units = max(0, calendar_row.booked_units - item.quantity)
                                    calendar_row.available_units = min(
                                        calendar_row.total_units,
                                        calendar_row.available_units + item.quantity,
                                    )
                                curr += timedelta(days=1)
                else:
                    if item.variant_id:
                        avail_cal = self.db.query(AvailabilityCalendar).filter(
                            AvailabilityCalendar.variant_id == item.variant_id,
                            func.date(AvailabilityCalendar.service_date) == item.travel_date
                        ).with_for_update().first()
                        if avail_cal:
                            avail_cal.reserved_capacity = max(0, avail_cal.reserved_capacity - item.quantity)
                            avail_cal.available_capacity = min(avail_cal.total_capacity, avail_cal.available_capacity + item.quantity)
                            if avail_cal.available_capacity > 0:
                                avail_cal.available_status = AvailabilityStatus.OPEN.value

            released_count += 1

        if released_count > 0:
            self.db.commit()
            logger.info("Released %d expired bank transfer booking holds.", released_count)

        return released_count


def get_booking_service(db: Session) -> BookingService:
    return BookingService(db)