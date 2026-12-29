from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging
import time
from uuid import UUID, uuid4

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.models.booking import Booking
from app.models.bookingItem import BookingItem
from app.models.enum import BookingStatus, CurrencyCode, PaymentTransactionStatus, StayBookingStatus, StayRoomBlockStatus
from app.models.listingVariant import ListingVariant
from app.models.stay import (
    StayBooking,
    StayBookingRoom,
    StayProperty,
    StayRoomBlock,
    StayRoomType,
    StayRoomTypeCalendar,
    StayRoomUnit,
)
from app.models.user import User
from app.schemas.stay_schema import (
    StayAvailabilityNightResponse,
    StayAvailabilityRoomTypeResponse,
    StayAvailabilitySearchRequest,
    StayAvailabilitySearchResponse,
    StayBookingCreate,
    StayBookingListResponse,
    StayBookingResponse,
    StayCalendarResponse,
    StayInventoryResponse,
    StayRoomBlockListResponse,
    StayRoomBlockCreate,
    StayRoomBlockResponse,
    StayRoomTypeCreate,
    StayRoomTypeInventoryResponse,
    StayRoomTypeUpdate,
    StayRoomUnitCreate,
    StayRoomUnitResponse,
    StayRoomUnitUpdate,
)
from app.services.stay_pricing import (
    compute_effective_stay_room_price,
    parse_non_refundable_discount_percent,
)


SRI_LANKA_TZ = timezone(timedelta(hours=5, minutes=30))


def _today_colombo() -> date:
    return datetime.now(SRI_LANKA_TZ).date()


ACTIVE_PARENT_BOOKING_STATUSES = {
    BookingStatus.PENDING,
    BookingStatus.CONFIRMED,
    BookingStatus.COMPLETED,
}


INACTIVE_UNIT_STATUSES = {"maintenance", "blocked", "inactive", "out_of_service"}
logger = logging.getLogger("app.stay_inventory")


class StayInventoryService:
    def __init__(self, db: Session):
        self.db = db

    def get_property(self, property_id: UUID) -> StayProperty | None:
        prop = (
            self.db.query(StayProperty)
            .options(
                joinedload(StayProperty.room_types).joinedload(StayRoomType.room_units),
                joinedload(StayProperty.stay_bookings).joinedload(StayBooking.rooms),
            )
            .filter((StayProperty.id == property_id) | (StayProperty.listing_id == property_id))
            .first()
        )
        if prop is None:
            from app.repositories.stay_repo import StayRepository
            repo = StayRepository(self.db)
            prop = repo.get_by_id(property_id)
            if prop:
                prop = (
                    self.db.query(StayProperty)
                    .options(
                        joinedload(StayProperty.room_types).joinedload(StayRoomType.room_units),
                        joinedload(StayProperty.stay_bookings).joinedload(StayBooking.rooms),
                    )
                    .filter(StayProperty.id == prop.id)
                    .first()
                )
        return prop

    def list_inventory(self, property_id: UUID) -> StayInventoryResponse:
        property_record = self._require_property(property_id)
        room_types = [
            StayRoomTypeInventoryResponse.model_validate(
                {
                    **self._room_type_payload(room_type),
                    "totalUnits": len(room_type.room_units or []),
                }
            )
            for room_type in sorted(property_record.room_types or [], key=lambda item: item.name.lower())
        ]
        room_units = [
            StayRoomUnitResponse.model_validate(room_unit)
            for room_unit in sorted(property_record.room_units or [], key=lambda item: item.room_number)
        ]
        return StayInventoryResponse(propertyId=property_record.id, roomTypes=room_types, roomUnits=room_units)

    def _upload_room_images(self, property_record, images: list[dict] | None) -> list[dict]:
        """Uploads any data-URL photos to the image store; already-hosted URLs pass through unchanged."""
        from app.repositories.stay_repo import StayRepository

        return StayRepository(self.db)._normalize_media_payload(images or [], vendor_id=property_record.vendor_id)

    def _sync_after_inventory_change(
        self,
        property_id: UUID,
        *,
        refresh_room_type_ids: set[UUID] | None = None,
    ) -> None:
        from app.core.cache import invalidate_listings_cache
        from app.repositories.stay_repo import StayRepository

        self.db.flush()
        cached_prop = self.db.get(StayProperty, property_id)
        if cached_prop is not None:
            self.db.expire(cached_prop)
        fresh_prop = self.get_property(property_id)
        if fresh_prop is not None:
            StayRepository(self.db)._ensure_listing_projection(fresh_prop)
            if refresh_room_type_ids:
                today = _today_colombo()
                self.refresh_calendar(
                    fresh_prop.id,
                    set(refresh_room_type_ids),
                    today,
                    today + timedelta(days=90),
                )
        self.db.commit()
        invalidate_listings_cache()

    def create_room_type(self, property_id: UUID, payload: StayRoomTypeCreate) -> StayRoomType:
        property_record = self._require_property(property_id)
        metadata = dict(payload.metadata or {})
        if payload.smoking is not None:
            metadata["smoking"] = payload.smoking
        if payload.guest_access is not None:
            metadata["guest_access"] = payload.guest_access
        room_type = StayRoomType(
            property_id=property_record.id,
            name=payload.name.strip(),
            description=payload.description,
            size=payload.size,
            size_unit=payload.size_unit,
            max_guests=str(payload.max_guests) if payload.max_guests is not None else None,
            base_price=payload.base_price,
            currency=payload.currency,
            bed_configuration=payload.bed_configuration,
            bathroom=payload.bathroom,
            discounts=payload.discounts,
            images=self._upload_room_images(property_record, payload.images),
            metadata_json=metadata,
        )
        self.db.add(room_type)
        self._sync_after_inventory_change(property_record.id)
        self.db.refresh(room_type)
        return room_type

    def update_room_type(self, property_id: UUID, room_type_id: UUID, payload: StayRoomTypeUpdate) -> StayRoomType:
        from sqlalchemy.orm.attributes import flag_modified

        room_type = self._require_room_type(property_id, room_type_id)
        real_property_id = room_type.property_id
        updates = payload.model_dump(by_alias=False, exclude_unset=True)
        metadata_dirty = False
        merged_metadata = dict(room_type.metadata_json or {})
        if "metadata" in updates and updates["metadata"] is not None:
            merged_metadata.update(updates.pop("metadata"))
            metadata_dirty = True
        else:
            updates.pop("metadata", None)
        for flag_key in ("smoking", "guest_access"):
            if flag_key in updates:
                flag_val = updates.pop(flag_key)
                if flag_val is not None:
                    merged_metadata[flag_key] = flag_val
                    metadata_dirty = True

        for field, value in updates.items():
            if field == "max_guests" and value is not None:
                value = str(value)
            if field == "images":
                if value is None:
                    continue
                value = self._upload_room_images(room_type.property, value)
            setattr(room_type, field, value)

        if metadata_dirty:
            room_type.metadata_json = merged_metadata
            flag_modified(room_type, "metadata_json")

        self.db.add(room_type)
        self._sync_after_inventory_change(real_property_id)
        self.db.refresh(room_type)
        return room_type

    def delete_room_type(self, property_id: UUID, room_type_id: UUID) -> None:
        room_type = self._require_room_type(property_id, room_type_id)
        if room_type.booking_rooms:
            raise ValueError("Cannot delete a room type that has booking history")
        real_property_id = room_type.property_id
        self.db.delete(room_type)
        self._sync_after_inventory_change(real_property_id)

    def create_room_unit(self, property_id: UUID, payload: StayRoomUnitCreate) -> StayRoomUnit:
        property_record = self._require_property(property_id)
        self._require_room_type(property_record.id, payload.room_type_id)
        room_unit = StayRoomUnit(
            property_id=property_record.id,
            room_type_id=payload.room_type_id,
            room_number=payload.room_number.strip(),
            floor=payload.floor,
            room_name=payload.room_name,
            status=payload.status,
            metadata_json=payload.metadata,
        )
        self.db.add(room_unit)
        self._sync_after_inventory_change(
            property_record.id,
            refresh_room_type_ids={payload.room_type_id},
        )
        self.db.refresh(room_unit)
        return room_unit

    def update_room_unit(self, property_id: UUID, room_unit_id: UUID, payload: StayRoomUnitUpdate) -> StayRoomUnit:
        room_unit = self._require_room_unit(property_id, room_unit_id)
        real_property_id = room_unit.property_id
        old_room_type_id = room_unit.room_type_id
        if payload.room_type_id is not None:
            self._require_room_type(real_property_id, payload.room_type_id)
        for field, value in payload.model_dump(by_alias=False, exclude_unset=True).items():
            if field == "metadata":
                field = "metadata_json"
            setattr(room_unit, field, value)
        self.db.add(room_unit)
        self._sync_after_inventory_change(
            real_property_id,
            refresh_room_type_ids={old_room_type_id, room_unit.room_type_id},
        )
        self.db.refresh(room_unit)
        return room_unit

    def delete_room_unit(self, property_id: UUID, room_unit_id: UUID) -> None:
        room_unit = self._require_room_unit(property_id, room_unit_id)
        if room_unit.booking_rooms:
            raise ValueError("Cannot delete a room unit that has booking history")
        real_property_id = room_unit.property_id
        room_type_id = room_unit.room_type_id
        self.db.delete(room_unit)
        self._sync_after_inventory_change(
            real_property_id,
            refresh_room_type_ids={room_type_id},
        )

    def create_room_block(self, property_id: UUID, actor: User, payload: StayRoomBlockCreate) -> StayRoomBlock:
        started_at = time.perf_counter()
        property_record = self._require_property(property_id)
        real_property_id = property_record.id

        if payload.room_unit_id is None:
            unit = self.db.query(StayRoomUnit).filter(StayRoomUnit.property_id == real_property_id).first()
            if unit is None:
                raise ValueError("No room units found for this property to block")
            payload.room_unit_id = unit.id

        room_unit = self._require_room_unit(real_property_id, payload.room_unit_id)
        if room_unit.status.lower() in INACTIVE_UNIT_STATUSES:
            raise ValueError("Cannot block an inactive room unit")

        overlapping_booking_exists = (
            self.db.query(StayBookingRoom.id)
            .join(StayBooking, StayBookingRoom.stay_booking_id == StayBooking.id)
            .join(Booking, StayBooking.booking_id == Booking.id)
            .filter(
                StayBookingRoom.room_unit_id == payload.room_unit_id,
                Booking.status.in_(list(ACTIVE_PARENT_BOOKING_STATUSES)),
                StayBooking.status != StayBookingStatus.CANCELLED,
                StayBookingRoom.check_in_date < payload.end_date,
                StayBookingRoom.check_out_date > payload.start_date,
            )
            .first()
            is not None
        )
        if overlapping_booking_exists:
            raise ValueError("Cannot block a room that is already booked in that date range")

        block = StayRoomBlock(
            property_id=real_property_id,
            room_unit_id=payload.room_unit_id,
            start_date=payload.start_date,
            end_date=payload.end_date,
            block_type=payload.block_type,
            status=StayRoomBlockStatus.ACTIVE,
            reason=payload.reason,
            blocked_by_user_id=actor.id,
            metadata_json=payload.metadata,
        )
        self.db.add(block)
        self.db.flush()
        self.refresh_calendar(real_property_id, {room_unit.room_type_id}, payload.start_date, payload.end_date - timedelta(days=1))
        self.db.commit()
        self.db.refresh(block)
        logger.info(
            "stay_inventory.create_room_block_timing property_id=%s room_type_id=%s room_unit_id=%s start_date=%s end_date=%s elapsed_ms=%.2f",
            real_property_id,
            room_unit.room_type_id,
            payload.room_unit_id,
            payload.start_date,
            payload.end_date,
            (time.perf_counter() - started_at) * 1000,
        )
        return block

    def release_room_block(self, property_id: UUID, block_id: UUID) -> StayRoomBlock:
        started_at = time.perf_counter()
        property_record = self._require_property(property_id)
        real_property_id = property_record.id

        block = (
            self.db.query(StayRoomBlock)
            .filter(StayRoomBlock.id == block_id, StayRoomBlock.property_id == real_property_id)
            .first()
        )
        if block is None:
            raise ValueError("Room block not found")
        block.status = StayRoomBlockStatus.RELEASED
        room_unit = self._require_room_unit(real_property_id, block.room_unit_id)
        self.refresh_calendar(real_property_id, {room_unit.room_type_id}, block.start_date, block.end_date - timedelta(days=1))
        self.db.commit()
        self.db.refresh(block)
        logger.info(
            "stay_inventory.release_room_block_timing property_id=%s room_type_id=%s block_id=%s start_date=%s end_date=%s elapsed_ms=%.2f",
            real_property_id,
            room_unit.room_type_id,
            block_id,
            block.start_date,
            block.end_date,
            (time.perf_counter() - started_at) * 1000,
        )
        return block

    def get_calendar(
        self,
        property_id: UUID,
        start_date: date,
        end_date: date,
        room_type_id: UUID | None = None,
    ) -> StayCalendarResponse:
        started_at = time.perf_counter()
        property_record = self._require_property(property_id)
        real_property_id = property_record.id

        room_type_ids = {room_type.id for room_type in property_record.room_types or []}
        if room_type_id is not None:
            self._require_room_type(real_property_id, room_type_id)
            room_type_ids = {room_type_id}
        if not room_type_ids:
            return StayCalendarResponse(propertyId=real_property_id, entries=[])

        entries_by_type = self._load_calendar_entries(real_property_id, room_type_ids, start_date, end_date)
        missing_spans = self._find_missing_calendar_spans(room_type_ids, start_date, end_date, entries_by_type)
        for missing_room_type_id, spans in missing_spans.items():
            for span_start, span_end in spans:
                self.refresh_calendar(real_property_id, {missing_room_type_id}, span_start, span_end)

        if missing_spans:
            self.db.commit()
            entries_by_type = self._load_calendar_entries(real_property_id, room_type_ids, start_date, end_date)

        entries = [
            StayAvailabilityNightResponse(
                date=entry.stay_date,
                totalUnits=entry.total_units,
                bookedUnits=entry.booked_units,
                blockedUnits=entry.blocked_units,
                availableUnits=entry.available_units,
                nightlyPrice=None,
            )
            for room_entries in entries_by_type.values()
            for entry in room_entries
        ]
        logger.info(
            "stay_inventory.get_calendar_timing property_id=%s room_type_count=%s start_date=%s end_date=%s missing_span_count=%s result_count=%s elapsed_ms=%.2f",
            real_property_id,
            len(room_type_ids),
            start_date,
            end_date,
            sum(len(spans) for spans in missing_spans.values()),
            len(entries),
            (time.perf_counter() - started_at) * 1000,
        )
        return StayCalendarResponse(propertyId=real_property_id, entries=entries)

    def search_availability(self, payload: StayAvailabilitySearchRequest) -> StayAvailabilitySearchResponse:
        property_record = self._require_property(payload.property_id)
        real_property_id = property_record.id

        room_types = sorted(property_record.room_types or [], key=lambda item: item.name.lower())
        if payload.room_type_id is not None:
            room_types = [room_type for room_type in room_types if room_type.id == payload.room_type_id]

        end_date = payload.check_out_date if payload.check_out_date > payload.check_in_date else payload.check_in_date + timedelta(days=1)
        nights = max(1, (end_date - payload.check_in_date).days)
        stay_end_inclusive = end_date - timedelta(days=1)

        room_type_ids = {room_type.id for room_type in room_types}
        grouped_entries: dict[UUID, list[StayRoomTypeCalendar]] = defaultdict(list)

        if room_type_ids:
            avail_map = self._compute_nightly_availability(real_property_id, room_type_ids, payload.check_in_date, stay_end_inclusive)
            for (rt_id, stay_d), entry in sorted(avail_map.items(), key=lambda x: x[0][1]):
                grouped_entries[rt_id].append(entry)

        nr_pct = parse_non_refundable_discount_percent(property_record.policies)
        results: list[StayAvailabilityRoomTypeResponse] = []
        total_available_units = 0
        total_available_guest_capacity = 0

        for room_type in room_types:
            max_guests = self._safe_int(room_type.max_guests)
            effective_max_guests = max_guests if max_guests is not None and max_guests > 0 else 2

            effective_rate, _, _ = compute_effective_stay_room_price(
                room_type.base_price,
                discounts=room_type.discounts,
                rate_plan="standard",
                policies=property_record.policies,
            )
            nr_available = nr_pct > Decimal("0") and effective_rate > Decimal("0")
            nr_rate: Decimal | None = None
            if nr_available:
                nr_rate, _, _ = compute_effective_stay_room_price(
                    room_type.base_price,
                    discounts=room_type.discounts,
                    rate_plan="non_refundable",
                    policies=property_record.policies,
                )

            nightly_rate = effective_rate
            room_entries = grouped_entries.get(room_type.id, [])
            total_listed_units = len(room_type.room_units) if room_type.room_units else 0
            available_count = min([entry.available_units for entry in room_entries], default=total_listed_units) if room_entries else total_listed_units
            available_count = max(0, int(available_count))

            total_available_units += available_count
            total_available_guest_capacity += available_count * effective_max_guests

            nightly_prices = [
                StayAvailabilityNightResponse(
                    date=entry.stay_date,
                    totalUnits=entry.total_units,
                    bookedUnits=entry.booked_units,
                    blockedUnits=entry.blocked_units,
                    availableUnits=entry.available_units,
                    nightlyPrice=nightly_rate,
                )
                for entry in room_entries
            ]
            total_price = nightly_rate * nights
            results.append(
                StayAvailabilityRoomTypeResponse(
                    roomTypeId=room_type.id,
                    roomTypeName=room_type.name,
                    availableCount=available_count,
                    nightlyPrices=nightly_prices,
                    totalPrice=total_price,
                    cancellationInfo=(property_record.policies or {}).get("ratePlans"),
                    maxGuests=effective_max_guests,
                    effectiveNightlyRate=effective_rate,
                    discounts=list(room_type.discounts or []),
                    nonRefundableAvailable=nr_available,
                    nonRefundableDiscountPercent=nr_pct if nr_available else None,
                    nonRefundableNightlyRate=nr_rate,
                )
            )

        return StayAvailabilitySearchResponse(
            propertyId=payload.property_id,
            checkInDate=payload.check_in_date,
            checkOutDate=payload.check_out_date,
            requestedGuests=payload.guests,
            totalAvailableUnits=total_available_units,
            totalAvailableGuestCapacity=total_available_guest_capacity,
            canAccommodateGuests=(total_available_units > 0 and total_available_guest_capacity >= payload.guests),
            roomTypes=results,
        )

    @staticmethod
    def _can_allocate_rooms_and_guests(
        room_capacities_and_counts: list[tuple[int | None, int]],
        requested_rooms: int,
        total_guests: int | None,
    ) -> bool:
        total_units = sum(count for _, count in room_capacities_and_counts if count > 0)
        if total_units < requested_rooms:
            return False
        if not total_guests or total_guests <= 0:
            return True

        # Treat None max_guests as unbounded capacity (sufficient for any guest count).
        slots: list[int] = []
        for cap, count in room_capacities_and_counts:
            if count <= 0:
                continue
            slot_cap = total_guests if cap is None else cap
            slots.extend([slot_cap] * min(count, requested_rooms))

        slots.sort(reverse=True)
        return sum(slots[:requested_rooms]) >= total_guests

    def get_available_stay_property_ids(
        self,
        start_date: date,
        end_date: date,
        rooms: int = 1,
        total_guests: int | None = None,
    ) -> set[UUID]:
        """
        Returns a set of StayProperty.id and StayProperty.listing_id that have at least
        `rooms` room units contiguously available (per room type across every night) in
        [start_date, end_date), and total capacity across `rooms` >= `total_guests` when specified.
        Properties with 0 room types are never returned as available.
        """
        nights = (end_date - start_date).days
        if nights <= 0:
            return set()

        requested_rooms = max(1, int(rooms or 1))
        stay_end_inclusive = end_date - timedelta(days=1)
        expected_nights = self._night_dates(start_date, end_date)

        properties = self.db.query(StayProperty).options(
            joinedload(StayProperty.room_types)
        ).all()

        available_listing_ids: set[UUID] = set()
        for prop in properties:
            room_types = list(prop.room_types or [])
            if not room_types:
                continue

            room_type_ids = {rt.id for rt in room_types}
            avail_map = self._compute_nightly_availability(prop.id, room_type_ids, start_date, stay_end_inclusive)

            room_capacities_and_counts: list[tuple[int | None, int]] = []
            for rt in room_types:
                min_avail = min(
                    (
                        avail_map[(rt.id, night)].available_units
                        if (rt.id, night) in avail_map
                        else 0
                    )
                    for night in expected_nights
                )
                if min_avail > 0:
                    room_capacities_and_counts.append((self._safe_int(rt.max_guests), min_avail))

            if self._can_allocate_rooms_and_guests(room_capacities_and_counts, requested_rooms, total_guests):
                if prop.listing_id:
                    available_listing_ids.add(prop.listing_id)
                available_listing_ids.add(prop.id)

        return available_listing_ids

    def get_capacity_matching_stay_property_ids(
        self,
        rooms: int = 1,
        total_guests: int | None = None,
    ) -> set[UUID]:
        """
        Returns StayProperty.id and StayProperty.listing_id that have at least `rooms`
        active room units and total capacity across `rooms` >= `total_guests` (for date-less browse searches).
        """
        requested_rooms = max(1, int(rooms or 1))
        properties = self.db.query(StayProperty).options(
            joinedload(StayProperty.room_types).joinedload(StayRoomType.room_units)
        ).all()

        matching_ids: set[UUID] = set()
        for prop in properties:
            room_types = list(prop.room_types or [])
            if not room_types:
                continue

            room_capacities_and_counts: list[tuple[int | None, int]] = []
            for rt in room_types:
                active_units = sum(
                    1
                    for u in (rt.room_units or [])
                    if (u.status or "").lower() not in INACTIVE_UNIT_STATUSES
                )
                if active_units > 0:
                    room_capacities_and_counts.append((self._safe_int(rt.max_guests), active_units))

            if self._can_allocate_rooms_and_guests(room_capacities_and_counts, requested_rooms, total_guests):
                if prop.listing_id:
                    matching_ids.add(prop.listing_id)
                matching_ids.add(prop.id)

        return matching_ids

    def create_booking(
        self, payload: StayBookingCreate, *, user_id: UUID | None = None, confirm: bool = False
    ) -> StayBooking:
        property_record = self._require_property(payload.property_id)
        real_property_id = property_record.id
        if payload.check_in_date < _today_colombo():
            raise ValueError(f"Check-in date ({payload.check_in_date.isoformat()}) cannot be in the past")
        if payload.check_out_date <= payload.check_in_date:
            raise ValueError("check-out date must be after check-in date")

        effective_user_id = user_id or payload.user_id
        if effective_user_id is None:
            raise ValueError("Booking user not found")
        user = self.db.get(User, effective_user_id)
        if user is None:
            raise ValueError("Booking user not found")

        room_type_map = {room_type.id: room_type for room_type in property_record.room_types or []}
        requested_room_type_ids = {item.room_type_id for item in payload.items}
        missing_room_type_ids = requested_room_type_ids - set(room_type_map.keys())
        if missing_room_type_ids:
            raise ValueError("One or more requested room types do not belong to the property")

        nights = (payload.check_out_date - payload.check_in_date).days
        if nights <= 0:
            raise ValueError("Booking must include at least one night")

        self.refresh_calendar(real_property_id, requested_room_type_ids, payload.check_in_date, payload.check_out_date - timedelta(days=1))

        booking_currency = CurrencyCode.LKR
        first_room_type = room_type_map.get(payload.items[0].room_type_id) if payload.items else None
        raw_currency = getattr(first_room_type, "currency", None)
        if raw_currency:
            try:
                booking_currency = CurrencyCode(str(raw_currency).upper())
            except ValueError:
                booking_currency = CurrencyCode.LKR

        booking_reference = self._generate_booking_reference()
        booking_status = BookingStatus.CONFIRMED if confirm else BookingStatus.PENDING
        stay_status = StayBookingStatus.CONFIRMED if confirm else StayBookingStatus.PENDING
        total_amount = Decimal("0")
        booking = Booking(
            booking_reference=booking_reference,
            user_id=user.id,
            status=booking_status,
            total_amount=Decimal("0"),
            currency=booking_currency,
            payment_status=PaymentTransactionStatus.PENDING,
            booked_at=datetime.utcnow(),
        )
        self.db.add(booking)
        self.db.flush()

        stay_booking = StayBooking(
            booking_id=booking.id,
            property_id=real_property_id,
            status=stay_status,
            check_in_date=payload.check_in_date,
            check_out_date=payload.check_out_date,
            guest_name=payload.guest_name,
            guest_email=payload.guest_email,
            guest_phone=payload.guest_phone,
            special_requests=payload.special_requests,
            metadata_json={},
        )
        self.db.add(stay_booking)
        self.db.flush()

        for item in payload.items:
            room_type = room_type_map[item.room_type_id]
            max_guests = self._safe_int(room_type.max_guests)
            per_room_max = max_guests if max_guests is not None and max_guests > 0 else 2
            total_item_max_guests = per_room_max * max(1, int(item.room_count))
            if item.guests > total_item_max_guests:
                raise ValueError(
                    f"Requested guests ({item.guests}) exceed max guest capacity ({total_item_max_guests}) "
                    f"for {item.room_count}x {room_type.name} ({per_room_max} max guests/room)"
                )

            nightly_rate, _, _ = compute_effective_stay_room_price(
                room_type.base_price,
                discounts=room_type.discounts,
                rate_plan="standard",
                policies=property_record.policies,
            )
            selected_units = self._allocate_room_units(
                property_id=real_property_id,
                room_type_id=item.room_type_id,
                requested_count=item.room_count,
                check_in_date=payload.check_in_date,
                check_out_date=payload.check_out_date,
            )

            line_total = nightly_rate * nights * item.room_count
            total_amount += line_total

            booking_item = self._build_booking_item(
                booking=booking,
                property_record=property_record,
                room_type=room_type,
                quantity=item.room_count,
                travel_date=payload.check_in_date,
                unit_price=float(nightly_rate),
                total_price=float(line_total),
            )
            if booking_item is not None:
                self.db.add(booking_item)

            # Distribute total item.guests across allocated room units without exceeding per_room_max
            remaining_guests = max(1, int(item.guests))
            unit_count = len(selected_units)
            for idx, room_unit in enumerate(selected_units):
                rooms_left = unit_count - idx
                assigned = min(per_room_max, max(1, (remaining_guests + rooms_left - 1) // rooms_left)) if remaining_guests > 0 else 1
                remaining_guests = max(0, remaining_guests - assigned)
                self.db.add(
                    StayBookingRoom(
                        stay_booking_id=stay_booking.id,
                        room_unit_id=room_unit.id,
                        room_type_id=room_type.id,
                        check_in_date=payload.check_in_date,
                        check_out_date=payload.check_out_date,
                        nightly_rate=nightly_rate,
                        guests=assigned,
                        metadata_json={"travelers": item.travelers},
                    )
                )

        booking.total_amount = total_amount
        self.db.flush()
        self.refresh_calendar(real_property_id, requested_room_type_ids, payload.check_in_date, payload.check_out_date - timedelta(days=1))
        self.db.commit()
        return self.get_booking(stay_booking.id)

    def list_property_bookings(self, property_id: UUID) -> StayBookingListResponse:
        self._require_property(property_id)
        bookings = (
            self.db.query(StayBooking)
            .options(joinedload(StayBooking.rooms))
            .filter(StayBooking.property_id == property_id)
            .order_by(StayBooking.created_at.desc())
            .all()
        )
        return StayBookingListResponse(
            bookings=[self.build_booking_response(booking) for booking in bookings],
            total=len(bookings),
        )

    def _find_inquiry(self, stay_booking: StayBooking):
        from app.models.bookingInquiry import BookingInquiry

        reference = (stay_booking.metadata_json or {}).get("inquiry_reference")
        if not reference and stay_booking.booking is not None:
            reference = stay_booking.booking.booking_reference
        if not reference:
            return None
        return self.db.query(BookingInquiry).filter(BookingInquiry.reference == reference).first()

    @staticmethod
    def _item_matches_property(item: dict, property_record: StayProperty) -> bool:
        lid = str(item.get("listing_id") or item.get("listingId") or "")
        return lid in {str(property_record.id), str(property_record.listing_id or "")}

    def build_booking_response(self, stay_booking: StayBooking) -> StayBookingResponse:
        """Stay booking plus request details (price, guests, room names, date history)."""
        response = StayBookingResponse.model_validate(stay_booking)
        metadata = stay_booking.metadata_json or {}
        inquiry = self._find_inquiry(stay_booking)
        parent = stay_booking.booking

        response.reference = metadata.get("inquiry_reference") or (parent.booking_reference if parent else None)
        if inquiry is not None:
            response.inquiry_id = inquiry.id
            pm_raw = getattr(inquiry.payment_method, "value", inquiry.payment_method)
            response.payment_method = str(pm_raw).lower() if pm_raw else None
        elif parent is not None and getattr(parent, "payment_method", None):
            pm_raw = getattr(parent.payment_method, "value", parent.payment_method)
            response.payment_method = str(pm_raw).lower() if pm_raw else None

        parent_pay = getattr(parent, "payment_status", None) if parent is not None else None
        parent_pay_val = str(getattr(parent_pay, "value", parent_pay) or "").lower()
        if parent_pay_val == "succeeded":
            response.payment_status = "paid"
        elif parent_pay_val:
            response.payment_status = parent_pay_val
        else:
            response.payment_status = "pending"

        # Calculate stay room subtotal over nights
        room_subtotal = Decimal("0")
        if stay_booking.rooms:
            room_subtotal = sum(
                (Decimal(str(r.nightly_rate or 0)) * Decimal(str(max(1, (r.check_out_date - r.check_in_date).days))))
                for r in stay_booking.rooms
            )

        date_changes = list(metadata.get("date_changes") or [])
        dates_were_changed = len(date_changes) > 0

        if dates_were_changed and room_subtotal > 0:
            # Rescheduled booking: re-derive amount from current room allocations and dates + 12% tax
            response.total_amount = (room_subtotal * Decimal("1.12")).quantize(Decimal("0.01"))
            if inquiry is not None:
                response.currency = getattr(inquiry.currency, "value", str(inquiry.currency))
                response.number_of_guests = inquiry.number_of_travelers
                response.nationality = inquiry.nationality
            elif parent is not None:
                response.currency = getattr(parent.currency, "value", str(parent.currency))
        elif inquiry is not None:
            property_record = stay_booking.property or self.get_property(stay_booking.property_id)
            cart_items = inquiry.cart_items or []

            # If inquiry only contains this stay, use the full inquiry total directly
            if len(cart_items) <= 1:
                response.total_amount = inquiry.total or inquiry.subtotal
            else:
                nights = max(1, (stay_booking.check_out_date - stay_booking.check_in_date).days)
                matched_subtotal = Decimal("0")
                matched = False
                for item in cart_items:
                    if property_record is not None and self._item_matches_property(item, property_record):
                        nightly_price = Decimal(str(item.get("price") or 0))
                        matched_subtotal += nightly_price * Decimal(str(nights))
                        matched = True
                if not matched and room_subtotal > 0:
                    matched_subtotal = room_subtotal
                    matched = True

                if matched:
                    response.total_amount = (matched_subtotal * Decimal("1.12")).quantize(Decimal("0.01"))
                else:
                    response.total_amount = inquiry.total or inquiry.subtotal

            response.currency = getattr(inquiry.currency, "value", str(inquiry.currency))
            response.number_of_guests = inquiry.number_of_travelers
            response.nationality = inquiry.nationality
        elif parent is not None:
            response.total_amount = parent.total_amount
            response.currency = getattr(parent.currency, "value", str(parent.currency))
        elif room_subtotal > 0:
            response.total_amount = (room_subtotal * Decimal("1.12")).quantize(Decimal("0.01"))

        rooms_by_type: dict[UUID, dict] = {}
        for room in stay_booking.rooms:
            entry = rooms_by_type.setdefault(
                room.room_type_id,
                {
                    "roomTypeName": room.room_type.name if room.room_type else "Room",
                    "quantity": 0,
                    "roomNumbers": [],
                },
            )
            entry["quantity"] += 1
            if room.room_unit is not None:
                entry["roomNumbers"].append(room.room_unit.room_number)
        response.room_summary = list(rooms_by_type.values())

        original_in = metadata.get("original_check_in_date")
        original_out = metadata.get("original_check_out_date")
        response.original_check_in_date = date.fromisoformat(original_in) if original_in else None
        response.original_check_out_date = date.fromisoformat(original_out) if original_out else None
        response.date_changes = list(metadata.get("date_changes") or [])
        return response

    def reschedule_booking(
        self,
        stay_booking: StayBooking,
        new_check_in: date,
        new_check_out: date,
        *,
        actor: User,
        note: str | None = None,
    ) -> StayBooking:
        """Move a stay booking to new dates, re-allocating room units if needed.

        All-or-nothing: raises ValueError (and changes nothing) when any room cannot be
        placed on the new dates.
        """
        from sqlalchemy.orm.attributes import flag_modified

        if stay_booking.status == StayBookingStatus.CANCELLED:
            raise ValueError("Cancelled bookings cannot be rescheduled")

        old_check_in, old_check_out = stay_booking.check_in_date, stay_booking.check_out_date
        if (old_check_in, old_check_out) == (new_check_in, new_check_out):
            raise ValueError("New dates are the same as the current dates")

        rooms = list(stay_booking.rooms)
        used_unit_ids: set[UUID] = set()
        assignments: list[tuple[StayBookingRoom, StayRoomUnit]] = []

        def unit_is_free(unit: StayRoomUnit) -> bool:
            if (unit.status or "").lower() in INACTIVE_UNIT_STATUSES:
                return False
            has_booking = (
                self.db.query(StayBookingRoom.id)
                .join(StayBooking, StayBookingRoom.stay_booking_id == StayBooking.id)
                .join(Booking, StayBooking.booking_id == Booking.id)
                .filter(
                    StayBookingRoom.room_unit_id == unit.id,
                    StayBookingRoom.stay_booking_id != stay_booking.id,
                    StayBookingRoom.check_in_date < new_check_out,
                    StayBookingRoom.check_out_date > new_check_in,
                    StayBooking.status != StayBookingStatus.CANCELLED,
                    Booking.status.in_(list(ACTIVE_PARENT_BOOKING_STATUSES)),
                )
                .first()
                is not None
            )
            if has_booking:
                return False
            return (
                self.db.query(StayRoomBlock.id)
                .filter(
                    StayRoomBlock.room_unit_id == unit.id,
                    StayRoomBlock.status == StayRoomBlockStatus.ACTIVE,
                    StayRoomBlock.start_date < new_check_out,
                    StayRoomBlock.end_date > new_check_in,
                )
                .first()
                is None
            )

        for room in rooms:
            candidates = [room.room_unit] if room.room_unit is not None else []
            candidates += (
                self.db.query(StayRoomUnit)
                .filter(
                    StayRoomUnit.property_id == stay_booking.property_id,
                    StayRoomUnit.room_type_id == room.room_type_id,
                    StayRoomUnit.id != room.room_unit_id,
                )
                .all()
            )
            chosen = next((unit for unit in candidates if unit.id not in used_unit_ids and unit_is_free(unit)), None)
            if chosen is None:
                type_name = room.room_type.name if room.room_type else "the selected room type"
                raise ValueError(
                    f"No {type_name} available from {new_check_in} to {new_check_out}. Try different dates."
                )
            used_unit_ids.add(chosen.id)
            assignments.append((room, chosen))

        for room, unit in assignments:
            room.room_unit_id = unit.id
            room.check_in_date = new_check_in
            room.check_out_date = new_check_out
        stay_booking.check_in_date = new_check_in
        stay_booking.check_out_date = new_check_out

        actor_role = getattr(actor.role, "value", str(actor.role))
        metadata = dict(stay_booking.metadata_json or {})
        metadata.setdefault("original_check_in_date", old_check_in.isoformat())
        metadata.setdefault("original_check_out_date", old_check_out.isoformat())
        changes = list(metadata.get("date_changes") or [])
        changes.append(
            {
                "from": {"checkIn": old_check_in.isoformat(), "checkOut": old_check_out.isoformat()},
                "to": {"checkIn": new_check_in.isoformat(), "checkOut": new_check_out.isoformat()},
                "changedBy": actor.full_name or actor.email,
                "changedByRole": actor_role,
                "changedAt": datetime.utcnow().isoformat() + "Z",
                "note": note,
            }
        )
        metadata["date_changes"] = changes
        stay_booking.metadata_json = metadata
        flag_modified(stay_booking, "metadata_json")

        # Keep the inquiry in sync so the admin portal shows the new dates
        inquiry = self._find_inquiry(stay_booking)
        if inquiry is not None:
            property_record = stay_booking.property or self.get_property(stay_booking.property_id)
            new_items = []
            for item in inquiry.cart_items or []:
                item = dict(item)
                if property_record is not None and self._item_matches_property(item, property_record):
                    change = dict(item.get("date_change") or {})
                    change.setdefault("original_check_in", old_check_in.isoformat())
                    change.setdefault("original_check_out", old_check_out.isoformat())
                    change.update(
                        {
                            "changed_by": actor.full_name or actor.email,
                            "changed_by_role": actor_role,
                            "changed_at": datetime.utcnow().isoformat() + "Z",
                            "note": note,
                        }
                    )
                    item["date_change"] = change
                    item["travel_date"] = new_check_in.isoformat()
                    item["travel_date_end"] = new_check_out.isoformat()
                    item["travel_date_raw"] = f"{new_check_in.isoformat()} to {new_check_out.isoformat()}"
                    for camel in ("travelDate", "travelDateEnd", "travelDateRaw"):
                        item.pop(camel, None)
                new_items.append(item)
            inquiry.cart_items = new_items
            flag_modified(inquiry, "cart_items")

        self.db.commit()

        room_type_ids = {room.room_type_id for room in rooms}
        for start, end in ((old_check_in, old_check_out), (new_check_in, new_check_out)):
            self.refresh_calendar(stay_booking.property_id, room_type_ids, start, end - timedelta(days=1))
        self.db.commit()
        self.db.refresh(stay_booking)
        return stay_booking

    def list_property_blocks(
        self,
        property_id: UUID,
        *,
        room_type_id: UUID | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> StayRoomBlockListResponse:
        self._require_property(property_id)
        query = (
            self.db.query(StayRoomBlock)
            .join(StayRoomUnit, StayRoomBlock.room_unit_id == StayRoomUnit.id)
            .filter(
                StayRoomBlock.property_id == property_id,
                StayRoomBlock.status == StayRoomBlockStatus.ACTIVE,
            )
        )

        if room_type_id is not None:
            self._require_room_type(property_id, room_type_id)
            query = query.filter(StayRoomUnit.room_type_id == room_type_id)

        if start_date is not None:
            query = query.filter(StayRoomBlock.end_date > start_date)

        if end_date is not None:
            query = query.filter(StayRoomBlock.start_date < end_date)

        blocks = (
            query.order_by(StayRoomBlock.start_date.asc(), StayRoomBlock.created_at.desc())
            .all()
        )
        return StayRoomBlockListResponse(
            blocks=[StayRoomBlockResponse.model_validate(block) for block in blocks],
            total=len(blocks),
        )

    def get_booking(self, stay_booking_id: UUID) -> StayBooking:
        booking = (
            self.db.query(StayBooking)
            .options(joinedload(StayBooking.rooms))
            .filter(StayBooking.id == stay_booking_id)
            .first()
        )
        if booking is None:
            raise ValueError("Stay booking not found")
        return booking

    def refresh_calendar(
        self,
        property_id: UUID,
        room_type_ids: set[UUID],
        start_date: date,
        end_date: date,
    ) -> None:
        if not room_type_ids or end_date < start_date:
            return
        started_at = time.perf_counter()
        property_record = self.get_property(property_id)
        if property_record is None:
            return
        real_property_id = property_record.id

        room_type_id_list = list(room_type_ids)
        nights = self._night_dates(start_date, end_date + timedelta(days=1))

        total_units_by_type = {room_type_id: 0 for room_type_id in room_type_id_list}
        for room_type_id, total_units in (
            self.db.query(StayRoomUnit.room_type_id, func.count(StayRoomUnit.id))
            .filter(
                StayRoomUnit.property_id == real_property_id,
                StayRoomUnit.room_type_id.in_(room_type_id_list),
                ~StayRoomUnit.status.in_(list(INACTIVE_UNIT_STATUSES)),
            )
            .group_by(StayRoomUnit.room_type_id)
            .all()
        ):
            total_units_by_type[room_type_id] = total_units or 0

        existing_entries = (
            self.db.query(StayRoomTypeCalendar)
            .filter(
                StayRoomTypeCalendar.property_id == real_property_id,
                StayRoomTypeCalendar.room_type_id.in_(room_type_id_list),
                StayRoomTypeCalendar.stay_date >= start_date,
                StayRoomTypeCalendar.stay_date <= end_date,
            )
            .all()
        )
        existing_entries_by_key = {
            (entry.room_type_id, entry.stay_date): entry
            for entry in existing_entries
        }

        booked_counts: dict[tuple[UUID, date], int] = defaultdict(int)
        booking_rows = (
            self.db.query(
                StayBookingRoom.room_type_id,
                StayBookingRoom.check_in_date,
                StayBookingRoom.check_out_date,
            )
            .join(StayBooking, StayBookingRoom.stay_booking_id == StayBooking.id)
            .join(Booking, StayBooking.booking_id == Booking.id)
            .filter(
                StayBooking.property_id == real_property_id,
                StayBookingRoom.room_type_id.in_(room_type_id_list),
                StayBookingRoom.check_in_date <= end_date,
                StayBookingRoom.check_out_date > start_date,
                StayBooking.status != StayBookingStatus.CANCELLED,
                Booking.status.in_(list(ACTIVE_PARENT_BOOKING_STATUSES)),
            )
            .all()
        )
        for room_type_id, check_in_date, check_out_date in booking_rows:
            overlap_start = max(start_date, check_in_date)
            overlap_end = min(end_date + timedelta(days=1), check_out_date)
            if overlap_start < overlap_end:
                for night in self._night_dates(overlap_start, overlap_end):
                    booked_counts[(room_type_id, night)] += 1

        blocked_units_by_day: dict[tuple[UUID, date], set[UUID]] = defaultdict(set)
        block_rows = (
            self.db.query(
                StayRoomUnit.room_type_id,
                StayRoomBlock.room_unit_id,
                StayRoomBlock.start_date,
                StayRoomBlock.end_date,
            )
            .join(StayRoomUnit, StayRoomBlock.room_unit_id == StayRoomUnit.id)
            .filter(
                StayRoomBlock.property_id == real_property_id,
                StayRoomUnit.room_type_id.in_(room_type_id_list),
                StayRoomBlock.status == StayRoomBlockStatus.ACTIVE,
                StayRoomBlock.start_date <= end_date,
                StayRoomBlock.end_date > start_date,
            )
            .all()
        )
        for room_type_id, room_unit_id, block_start_date, block_end_date in block_rows:
            overlap_start = max(start_date, block_start_date)
            overlap_end = min(end_date + timedelta(days=1), block_end_date)
            for night in self._night_dates(overlap_start, overlap_end):
                blocked_units_by_day[(room_type_id, night)].add(room_unit_id)

        values_to_upsert = []
        now_dt = datetime.utcnow()
        touched_entry_count = 0

        for room_type_id in room_type_id_list:
            unit_count = total_units_by_type.get(room_type_id, 0)
            total_units = unit_count
            for night in nights:
                booked_units = booked_counts.get((room_type_id, night), 0)
                blocked_units = len(blocked_units_by_day.get((room_type_id, night), set()))
                available_units = max(total_units - booked_units - blocked_units, 0)

                existing = existing_entries_by_key.get((room_type_id, night))
                if existing:
                    existing.total_units = total_units
                    existing.booked_units = booked_units
                    existing.blocked_units = blocked_units
                    existing.available_units = available_units
                else:
                    values_to_upsert.append({
                        "id": uuid4(),
                        "property_id": real_property_id,
                        "room_type_id": room_type_id,
                        "stay_date": night,
                        "total_units": total_units,
                        "booked_units": booked_units,
                        "blocked_units": blocked_units,
                        "available_units": available_units,
                        "created_at": now_dt,
                        "updated_at": now_dt,
                    })
                touched_entry_count += 1

        if values_to_upsert:
            try:
                from sqlalchemy.dialects.postgresql import insert as pg_insert
                stmt = pg_insert(StayRoomTypeCalendar).values(values_to_upsert)
                stmt = stmt.on_conflict_do_update(
                    constraint="uq_stay_room_type_calendar_date",
                    set_={
                        "total_units": stmt.excluded.total_units,
                        "booked_units": stmt.excluded.booked_units,
                        "blocked_units": stmt.excluded.blocked_units,
                        "available_units": stmt.excluded.available_units,
                        "updated_at": now_dt,
                    },
                )
                with self.db.begin_nested():
                    self.db.execute(stmt)
            except Exception:
                for val in values_to_upsert:
                    entry = StayRoomTypeCalendar(**val)
                    self.db.merge(entry)

        self.db.flush()
        logger.info(
            "stay_inventory.refresh_calendar_timing property_id=%s room_type_count=%s start_date=%s end_date=%s booking_row_count=%s block_row_count=%s touched_entry_count=%s elapsed_ms=%.2f",
            real_property_id,
            len(room_type_id_list),
            start_date,
            end_date,
            len(booking_rows),
            len(block_rows),
            touched_entry_count,
            (time.perf_counter() - started_at) * 1000,
        )

    def _allocate_room_units(
        self,
        property_id: UUID,
        room_type_id: UUID,
        requested_count: int,
        check_in_date: date,
        check_out_date: date,
    ) -> list[StayRoomUnit]:
        query = (
            self.db.query(StayRoomUnit)
            .filter(
                StayRoomUnit.property_id == property_id,
                StayRoomUnit.room_type_id == room_type_id,
            )
            .order_by(StayRoomUnit.room_number.asc())
        )
        try:
            query = query.with_for_update()
        except Exception:
            pass
        room_units = query.all()

        available_units = [
            room_unit
            for room_unit in room_units
            if room_unit.status.lower() not in INACTIVE_UNIT_STATUSES
            and not self._room_unit_has_overlap(room_unit.id, check_in_date, check_out_date)
        ]
        if len(available_units) < requested_count:
            raise ValueError("Insufficient room availability for the requested stay")
        return available_units[:requested_count]

    def _room_unit_has_overlap(self, room_unit_id: UUID, check_in_date: date, check_out_date: date) -> bool:
        has_booking_overlap = (
            self.db.query(StayBookingRoom.id)
            .join(StayBooking, StayBookingRoom.stay_booking_id == StayBooking.id)
            .join(Booking, StayBooking.booking_id == Booking.id)
            .filter(
                StayBookingRoom.room_unit_id == room_unit_id,
                StayBookingRoom.check_in_date < check_out_date,
                StayBookingRoom.check_out_date > check_in_date,
                StayBooking.status != StayBookingStatus.CANCELLED,
                Booking.status.in_(list(ACTIVE_PARENT_BOOKING_STATUSES)),
            )
            .first()
            is not None
        )
        if has_booking_overlap:
            return True

        return (
            self.db.query(StayRoomBlock.id)
            .filter(
                StayRoomBlock.room_unit_id == room_unit_id,
                StayRoomBlock.status == StayRoomBlockStatus.ACTIVE,
                StayRoomBlock.start_date < check_out_date,
                StayRoomBlock.end_date > check_in_date,
            )
            .first()
            is not None
        )

    def _booked_unit_count(self, property_id: UUID, room_type_id: UUID, stay_date: date) -> int:
        return (
            self.db.query(func.count(StayBookingRoom.id))
            .join(StayBooking, StayBookingRoom.stay_booking_id == StayBooking.id)
            .join(Booking, StayBooking.booking_id == Booking.id)
            .filter(
                StayBooking.property_id == property_id,
                StayBookingRoom.room_type_id == room_type_id,
                StayBookingRoom.check_in_date <= stay_date,
                StayBookingRoom.check_out_date > stay_date,
                StayBooking.status != StayBookingStatus.CANCELLED,
                Booking.status.in_(list(ACTIVE_PARENT_BOOKING_STATUSES)),
            )
            .scalar()
            or 0
        )

    def _blocked_unit_count(self, property_id: UUID, room_type_id: UUID, stay_date: date) -> int:
        return (
            self.db.query(func.count(func.distinct(StayRoomBlock.room_unit_id)))
            .join(StayRoomUnit, StayRoomBlock.room_unit_id == StayRoomUnit.id)
            .filter(
                StayRoomBlock.property_id == property_id,
                StayRoomUnit.room_type_id == room_type_id,
                StayRoomBlock.status == StayRoomBlockStatus.ACTIVE,
                StayRoomBlock.start_date <= stay_date,
                StayRoomBlock.end_date > stay_date,
            )
            .scalar()
            or 0
        )

    def _build_booking_item(
        self,
        booking: Booking,
        property_record: StayProperty,
        room_type: StayRoomType,
        quantity: int,
        travel_date: date,
        unit_price: float,
        total_price: float,
    ) -> BookingItem | None:
        if property_record.listing_id is None:
            return None
        variant = (
            self.db.query(ListingVariant)
            .filter(ListingVariant.listing_id == property_record.listing_id, ListingVariant.name == room_type.name)
            .first()
        )
        if variant is None:
            variant = (
                self.db.query(ListingVariant)
                .filter(ListingVariant.listing_id == property_record.listing_id)
                .order_by(ListingVariant.created_at.asc())
                .first()
            )
        if variant is None:
            return None
        return BookingItem(
            booking_id=booking.id,
            listing_id=property_record.listing_id,
            variant_id=variant.id,
            travel_date=travel_date,
            quantity=quantity,
            unit_price=unit_price,
            total_price=total_price,
        )

    @staticmethod
    def _night_dates(check_in_date: date, check_out_date: date) -> list[date]:
        nights: list[date] = []
        current = check_in_date
        while current < check_out_date:
            nights.append(current)
            current += timedelta(days=1)
        return nights

    @staticmethod
    def _safe_int(value) -> int | None:
        if value in (None, ""):
            return None
        return int(value)

    @staticmethod
    def _generate_booking_reference() -> str:
        return f"STAY-{uuid4().hex[:10].upper()}"

    @staticmethod
    def _room_type_payload(room_type: StayRoomType) -> dict:
        return {
            "id": room_type.id,
            "name": room_type.name,
            "description": room_type.description,
            "size": room_type.size,
            "sizeUnit": room_type.size_unit,
            "maxGuests": room_type.max_guests,
            "basePrice": room_type.base_price,
            "currency": room_type.currency,
            "bedConfiguration": room_type.bed_configuration,
            "bathroom": room_type.bathroom,
            "discounts": room_type.discounts,
            "images": room_type.images or [],
            "metadata": room_type.metadata_json or {},
            "roomUnits": [StayRoomUnitResponse.model_validate(room).model_dump(by_alias=True) for room in room_type.room_units or []],
        }

    def _compute_nightly_availability(
        self,
        property_id: UUID,
        room_type_ids: set[UUID],
        start_date: date,
        end_date: date,
    ) -> dict[tuple[UUID, date], StayRoomTypeCalendar]:
        room_type_id_list = list(room_type_ids)
        nights = self._night_dates(start_date, end_date + timedelta(days=1))

        existing_entries = (
            self.db.query(StayRoomTypeCalendar)
            .filter(
                StayRoomTypeCalendar.property_id == property_id,
                StayRoomTypeCalendar.room_type_id.in_(room_type_id_list),
                StayRoomTypeCalendar.stay_date >= start_date,
                StayRoomTypeCalendar.stay_date <= end_date,
            )
            .all()
        )
        all_keys = [
            (rt_id, n)
            for rt_id in room_type_id_list
            for n in nights
        ]

        result: dict[tuple[UUID, date], StayRoomTypeCalendar] = {}

        total_units_by_type = {rt_id: 0 for rt_id in room_type_id_list}
        for rt_id, total_units in (
            self.db.query(StayRoomUnit.room_type_id, func.count(StayRoomUnit.id))
            .filter(
                StayRoomUnit.property_id == property_id,
                StayRoomUnit.room_type_id.in_(room_type_id_list),
                ~StayRoomUnit.status.in_(list(INACTIVE_UNIT_STATUSES)),
            )
            .group_by(StayRoomUnit.room_type_id)
            .all()
        ):
            total_units_by_type[rt_id] = total_units or 0

        booked_counts: dict[tuple[UUID, date], int] = defaultdict(int)
        booking_rows = (
            self.db.query(
                StayBookingRoom.room_type_id,
                StayBookingRoom.check_in_date,
                StayBookingRoom.check_out_date,
            )
            .join(StayBooking, StayBookingRoom.stay_booking_id == StayBooking.id)
            .join(Booking, StayBooking.booking_id == Booking.id)
            .filter(
                StayBooking.property_id == property_id,
                StayBookingRoom.room_type_id.in_(room_type_id_list),
                StayBookingRoom.check_in_date <= end_date,
                StayBookingRoom.check_out_date > start_date,
                StayBooking.status != StayBookingStatus.CANCELLED,
                Booking.status.in_(list(ACTIVE_PARENT_BOOKING_STATUSES)),
            )
            .all()
        )
        for room_type_id, check_in_date, check_out_date in booking_rows:
            overlap_start = max(start_date, check_in_date)
            overlap_end = min(end_date + timedelta(days=1), check_out_date)
            for night in self._night_dates(overlap_start, overlap_end):
                booked_counts[(room_type_id, night)] += 1

        blocked_units_by_day: dict[tuple[UUID, date], set[UUID]] = defaultdict(set)
        block_rows = (
            self.db.query(
                StayRoomUnit.room_type_id,
                StayRoomBlock.room_unit_id,
                StayRoomBlock.start_date,
                StayRoomBlock.end_date,
            )
            .join(StayRoomUnit, StayRoomBlock.room_unit_id == StayRoomUnit.id)
            .filter(
                StayRoomBlock.property_id == property_id,
                StayRoomUnit.room_type_id.in_(room_type_id_list),
                StayRoomBlock.status == StayRoomBlockStatus.ACTIVE,
                StayRoomBlock.start_date <= end_date,
                StayRoomBlock.end_date > start_date,
            )
            .all()
        )
        for room_type_id, room_unit_id, block_start_date, block_end_date in block_rows:
            overlap_start = max(start_date, block_start_date)
            overlap_end = min(end_date + timedelta(days=1), block_end_date)
            for night in self._night_dates(overlap_start, overlap_end):
                blocked_units_by_day[(room_type_id, night)].add(room_unit_id)

        for room_type_id, night in all_keys:
            unit_count = total_units_by_type.get(room_type_id, 0)
            total_units = unit_count
            booked_units = booked_counts.get((room_type_id, night), 0)
            blocked_units = len(blocked_units_by_day.get((room_type_id, night), set()))
            avail_units = max(total_units - booked_units - blocked_units, 0)

            result[(room_type_id, night)] = StayRoomTypeCalendar(
                property_id=property_id,
                room_type_id=room_type_id,
                stay_date=night,
                total_units=total_units,
                booked_units=booked_units,
                blocked_units=blocked_units,
                available_units=avail_units,
            )

        return result

    def _load_calendar_entries(
        self,
        property_id: UUID,
        room_type_ids: set[UUID],
        start_date: date,
        end_date: date,
    ) -> dict[UUID, list[StayRoomTypeCalendar]]:
        grouped_entries: dict[UUID, list[StayRoomTypeCalendar]] = defaultdict(list)
        entries = (
            self.db.query(StayRoomTypeCalendar)
            .filter(
                StayRoomTypeCalendar.property_id == property_id,
                StayRoomTypeCalendar.room_type_id.in_(list(room_type_ids)),
                StayRoomTypeCalendar.stay_date >= start_date,
                StayRoomTypeCalendar.stay_date <= end_date,
            )
            .order_by(StayRoomTypeCalendar.room_type_id.asc(), StayRoomTypeCalendar.stay_date.asc())
            .all()
        )
        for entry in entries:
            grouped_entries[entry.room_type_id].append(entry)
        return grouped_entries

    def _find_missing_calendar_spans(
        self,
        room_type_ids: set[UUID],
        start_date: date,
        end_date: date,
        entries_by_type: dict[UUID, list[StayRoomTypeCalendar]],
    ) -> dict[UUID, list[tuple[date, date]]]:
        expected_dates = self._night_dates(start_date, end_date + timedelta(days=1))
        missing_spans: dict[UUID, list[tuple[date, date]]] = {}

        for room_type_id in room_type_ids:
            existing_dates = {entry.stay_date for entry in entries_by_type.get(room_type_id, [])}
            span_start: date | None = None
            spans: list[tuple[date, date]] = []

            for night in expected_dates:
                if night not in existing_dates:
                    if span_start is None:
                        span_start = night
                    continue

                if span_start is not None:
                    spans.append((span_start, night - timedelta(days=1)))
                    span_start = None

            if span_start is not None:
                spans.append((span_start, expected_dates[-1]))

            if spans:
                missing_spans[room_type_id] = spans

        return missing_spans

    def _require_property(self, property_id: UUID) -> StayProperty:
        property_record = self.get_property(property_id)
        if property_record is None:
            raise ValueError("Stay property not found")
        return property_record

    def _require_room_type(self, property_id: UUID, room_type_id: UUID) -> StayRoomType:
        prop = self.get_property(property_id)
        real_prop_id = prop.id if prop else property_id
        room_type = (
            self.db.query(StayRoomType)
            .options(joinedload(StayRoomType.room_units), joinedload(StayRoomType.booking_rooms))
            .filter(StayRoomType.id == room_type_id, StayRoomType.property_id == real_prop_id)
            .first()
        )
        if room_type is None:
            raise ValueError("Room type not found")
        return room_type

    def _require_room_unit(self, property_id: UUID, room_unit_id: UUID) -> StayRoomUnit:
        prop = self.get_property(property_id)
        real_prop_id = prop.id if prop else property_id
        room_unit = (
            self.db.query(StayRoomUnit)
            .options(joinedload(StayRoomUnit.booking_rooms))
            .filter(StayRoomUnit.id == room_unit_id, StayRoomUnit.property_id == real_prop_id)
            .first()
        )
        if room_unit is None:
            raise ValueError("Room unit not found")
        return room_unit
