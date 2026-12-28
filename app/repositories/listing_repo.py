from typing import Optional
from uuid import UUID

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from app.models.activityDetail import ActivityDetail
from app.models.destination import Destination
from app.models.enum import BookingUnit, CurrencyCode, ListingStatus, ListingType, PricingRuleType
from app.models.hotelDetail import HotelDetail
from app.models.listing import Listing
from app.models.listingMedia import ListingMedia
from app.models.listingVariant import ListingVariant
from app.models.pricingRule import PricingRule
from app.models.safariDetail import SafariDetail
from app.models.tourDetail import TourDetail
from app.models.transferDetail import TransferDetail
from app.schemas.listing_schema import ListingCreate, ListingSearchParams, ListingUpdate


class ListingRepository:
    """Repository class for Listing model database operations"""

    DETAIL_MODEL_BY_TYPE = {
        ListingType.HOTEL: ("hotel_detail", HotelDetail),
        ListingType.TOUR: ("tour_detail", TourDetail),
        ListingType.SAFARI: ("safari_detail", SafariDetail),
        ListingType.TRANSFER: ("transfer_detail", TransferDetail),
        ListingType.EXPERIENCE: ("activity_detail", ActivityDetail),
    }
    DETAIL_FIELDS = {"hotel_detail", "tour_detail", "safari_detail", "transfer_detail", "activity_detail"}
    BASE_FIELDS = {
        "listing_type",
        "destination_id",
        "vendor_id",
        "title",
        "slug",
        "description",
        "latitude",
        "longitude",
        "status",
        "base_currency",
        "is_active",
        "resubmitted_at",
        "rejection_reason",
    }
    MEDIA_FIELD = "media"
    VARIANTS_FIELD = "variants"

    def __init__(self, db: Session):
        self.db = db

    def _detail_query(self):
        return self.db.query(Listing).options(
            joinedload(Listing.destination),
            joinedload(Listing.media),
            joinedload(Listing.cover_media),
            joinedload(Listing.hotel_detail),
            joinedload(Listing.tour_detail),
            joinedload(Listing.safari_detail),
            joinedload(Listing.transfer_detail),
            joinedload(Listing.activity_detail),
            selectinload(Listing.media_assets),
            selectinload(Listing.reviews),
            selectinload(Listing.variants).selectinload(ListingVariant.pricing_rules),
        )

    def _list_query(self):
        return self.db.query(Listing).options(
            joinedload(Listing.destination),
            joinedload(Listing.cover_media),
            selectinload(Listing.hotel_detail),
            selectinload(Listing.tour_detail),
            selectinload(Listing.safari_detail),
            selectinload(Listing.transfer_detail),
            selectinload(Listing.activity_detail),
            selectinload(Listing.media_assets),
            selectinload(Listing.reviews),
            selectinload(Listing.variants).selectinload(ListingVariant.pricing_rules),
        )

    def create(self, listing_data: ListingCreate) -> Listing:
        payload = listing_data.model_dump()
        base_data = {key: value for key, value in payload.items() if key in self.BASE_FIELDS}
        db_listing = Listing(**base_data)
        self.db.add(db_listing)
        self.db.flush()

        self._sync_detail(db_listing, db_listing.listing_type, payload)
        self._validate_variant_payload(db_listing.listing_type, payload.get(self.VARIANTS_FIELD))
        self._replace_variants(db_listing, payload.get(self.VARIANTS_FIELD))
        self._sync_media(db_listing, payload.get(self.MEDIA_FIELD))

        self.db.commit()
        self.db.refresh(db_listing)
        return self.get_by_id(db_listing.id)

    def get_by_id(self, listing_id: UUID) -> Optional[Listing]:
        return self._detail_query().filter(Listing.id == listing_id).first()

    def get_by_slug(self, slug: str) -> Optional[Listing]:
        return self._detail_query().filter(Listing.slug == slug).first()

    def get_all(
        self,
        skip: int = 0,
        limit: int = 100,
        is_active: Optional[bool] = None,
    ) -> list[Listing]:
        query = self._list_query()

        if is_active is not None:
            query = query.filter(Listing.is_active == is_active)

        return query.offset(skip).limit(limit).all()

    def search(self, search_params: ListingSearchParams) -> tuple[list[Listing], int]:
        query = self.db.query(Listing.id)
        filters = []
        joined_variants = False
        joined_location_tables = False

        if search_params.listing_type:
            filters.append(Listing.listing_type == search_params.listing_type)

        if search_params.destination_id:
            filters.append(Listing.destination_id == search_params.destination_id)

        if search_params.location:
            if not joined_location_tables:
                query = (
                    query.outerjoin(Listing.destination)
                    .outerjoin(Listing.hotel_detail)
                    .outerjoin(Listing.safari_detail)
                    .outerjoin(Listing.activity_detail)
                    .outerjoin(Listing.tour_detail)
                )
                joined_location_tables = True

            # Split into terms for a smarter "AND" search across multiple fields
            terms = search_params.location.strip().split()
            if terms:
                for term in terms:
                    t_q = f"%{term}%"
                    query = query.filter(
                        or_(
                            Listing.title.ilike(t_q),
                            Listing.description.ilike(t_q),
                            Destination.name.ilike(t_q),
                            HotelDetail.property_name.ilike(t_q),
                            HotelDetail.district.ilike(t_q),
                            HotelDetail.city.ilike(t_q),
                            HotelDetail.short_location.ilike(t_q),
                            SafariDetail.national_park.ilike(t_q),
                            ActivityDetail.meeting_point.ilike(t_q),
                            TourDetail.route_summary.ilike(t_q)
                        )
                    )

        if search_params.title:
            filters.append(Listing.title.ilike(f"%{search_params.title}%"))

        if search_params.base_currency:
            filters.append(Listing.base_currency == search_params.base_currency)

        if search_params.status:
            filters.append(Listing.status == search_params.status)

        if search_params.is_active is not None:
            filters.append(Listing.is_active == search_params.is_active)

        # Guest & room count filter (Adults + Children + multi-room stays)
        total_guests = (search_params.adults or 0) + (search_params.children or 0)
        requested_rooms = max(1, search_params.rooms or 1)
        has_start_date = search_params.start_date is not None

        if total_guests > 0 or requested_rooms > 1:
            if has_start_date or requested_rooms > 1:
                # For HOTEL listings with dates, date availability filter below enforces both
                # contiguous rooms and multi-room guest capacity. Without dates and rooms > 1,
                # enforce multi-room capacity across active StayProperty room units.
                if not has_start_date and search_params.listing_type in (None, ListingType.HOTEL):
                    from app.services.stay_inventory_service import StayInventoryService

                    cap_ids = StayInventoryService(self.db).get_capacity_matching_stay_property_ids(
                        rooms=requested_rooms,
                        total_guests=total_guests if total_guests > 0 else None,
                    )
                    filters.append(
                        or_(
                            Listing.listing_type != ListingType.HOTEL,
                            Listing.id.in_(list(cap_ids)),
                        )
                    )
                if total_guests > 0 and search_params.listing_type != ListingType.HOTEL:
                    filters.append(
                        or_(
                            Listing.listing_type == ListingType.HOTEL,
                            and_(
                                Listing.listing_type == ListingType.SAFARI,
                                Listing.variants.any(
                                    and_(
                                        ListingVariant.is_active.isnot(False),
                                        ListingVariant.booking_unit == BookingUnit.PER_VEHICLE,
                                    )
                                ),
                            ),
                            Listing.variants.any(
                                or_(
                                    ListingVariant.capacity_max.is_(None),
                                    ListingVariant.capacity_max >= total_guests,
                                )
                            ),
                        )
                    )
            else:
                if not joined_variants:
                    query = query.join(Listing.variants)
                    joined_variants = True
                filters.append(
                    or_(
                        and_(
                            Listing.listing_type == ListingType.SAFARI,
                            ListingVariant.is_active.isnot(False),
                            ListingVariant.booking_unit == BookingUnit.PER_VEHICLE,
                        ),
                        ListingVariant.capacity_max.is_(None),
                        ListingVariant.capacity_max >= total_guests,
                    )
                )

        # Date range availability filter (Stay property room inventory + Safari whole-listing blocks)
        if search_params.start_date:
            s_date = None
            e_date = None
            try:
                from datetime import datetime, date, timedelta
                s_val = search_params.start_date
                e_val = search_params.end_date
                s_date = s_val.date() if isinstance(s_val, datetime) else s_val if isinstance(s_val, date) else datetime.fromisoformat(str(s_val).replace("Z", "+00:00")).date()

                if e_val:
                    e_date = e_val.date() if isinstance(e_val, datetime) else e_val if isinstance(e_val, date) else datetime.fromisoformat(str(e_val).replace("Z", "+00:00")).date()
                else:
                    e_date = s_date + timedelta(days=1)

                if e_date <= s_date:
                    e_date = s_date + timedelta(days=1)
            except Exception as exc:
                print("Error parsing search date range:", exc)

            if s_date is not None and e_date is not None:
                if search_params.listing_type in (None, ListingType.HOTEL):
                    try:
                        from app.services.stay_inventory_service import StayInventoryService
                        inventory_service = StayInventoryService(self.db)
                        avail_ids = inventory_service.get_available_stay_property_ids(
                            s_date,
                            e_date,
                            rooms=requested_rooms,
                            total_guests=total_guests if total_guests > 0 else None,
                        )
                        filters.append(
                            or_(
                                Listing.listing_type != ListingType.HOTEL,
                                Listing.id.in_(list(avail_ids)),
                            )
                        )
                    except Exception as exc:
                        print("Error filtering stay search availability by date range:", exc)

                if search_params.listing_type in (None, ListingType.SAFARI):
                    try:
                        from app.models.listingBlock import ListingBlock

                        blocked_safari_ids = [
                            lid
                            for (lid,) in (
                                self.db.query(ListingBlock.listing_id)
                                .filter(
                                    ListingBlock.variant_id.is_(None),
                                    or_(
                                        ListingBlock.time_slot.is_(None),
                                        ListingBlock.time_slot == "",
                                    ),
                                    ListingBlock.start_date <= s_date,
                                    ListingBlock.end_date >= s_date,
                                )
                                .distinct()
                                .all()
                            )
                        ]
                        if blocked_safari_ids:
                            filters.append(
                                or_(
                                    Listing.listing_type != ListingType.SAFARI,
                                    ~Listing.id.in_(blocked_safari_ids),
                                )
                            )
                    except Exception as exc:
                        print("Error filtering safari search availability by date range:", exc)

        if filters:
            query = query.filter(and_(*filters))

        skip = (search_params.page - 1) * search_params.per_page
        total_count = query.with_entities(func.count(func.distinct(Listing.id))).scalar() or 0
        paged_ids = [
            listing_id
            for (listing_id,) in (
                query.distinct().offset(skip).limit(search_params.per_page).all()
            )
        ]

        if not paged_ids:
            return [], total_count

        listings = self._list_query().filter(Listing.id.in_(paged_ids)).all()
        listing_order = {listing_id: index for index, listing_id in enumerate(paged_ids)}
        listings.sort(key=lambda listing: listing_order.get(listing.id, len(paged_ids)))
        return listings, total_count

    def update(self, listing_id: UUID, listing_data: ListingUpdate) -> Optional[Listing]:
        db_listing = self.get_by_id(listing_id)
        if not db_listing:
            return None

        update_data = listing_data.model_dump(exclude_unset=True)
        detail_data = {key: value for key, value in update_data.items() if key in self.DETAIL_FIELDS}
        base_update_data = {key: value for key, value in update_data.items() if key in self.BASE_FIELDS}
        media_data = update_data.get(self.MEDIA_FIELD) if self.MEDIA_FIELD in update_data else None
        variants_data = update_data.get(self.VARIANTS_FIELD) if self.VARIANTS_FIELD in update_data else None

        previous_type = db_listing.listing_type
        for field, value in base_update_data.items():
            setattr(db_listing, field, value)

        active_type = db_listing.listing_type
        if previous_type != active_type:
            self._clear_detail_for_type(db_listing, previous_type)

        if detail_data or previous_type != active_type:
            self._sync_detail(db_listing, active_type, update_data)

        if self.VARIANTS_FIELD in update_data:
            self._validate_variant_payload(active_type, variants_data)
            self._replace_variants(db_listing, variants_data)

        if self.MEDIA_FIELD in update_data:
            self._sync_media(db_listing, media_data)

        self.db.commit()
        self.db.refresh(db_listing)
        return self.get_by_id(db_listing.id)

    def delete(self, listing_id: UUID) -> bool:
        db_listing = self.get_by_id(listing_id)
        if not db_listing:
            return False

        self.db.delete(db_listing)
        self.db.commit()
        return True

    def deactivate(self, listing_id: UUID, status: ListingStatus = ListingStatus.DRAFT) -> Optional[Listing]:
        db_listing = self.get_by_id(listing_id)
        if not db_listing:
            return None

        db_listing.is_active = False
        db_listing.status = status
        self.db.commit()
        self.db.refresh(db_listing)
        return self.get_by_id(db_listing.id)

    def activate(self, listing_id: UUID, status: ListingStatus = ListingStatus.PUBLISHED) -> Optional[Listing]:
        db_listing = self.get_by_id(listing_id)
        if not db_listing:
            return None

        db_listing.is_active = True
        db_listing.status = status
        self.db.commit()
        self.db.refresh(db_listing)
        return self.get_by_id(db_listing.id)

    def get_by_type(self, listing_type: ListingType) -> list[Listing]:
        return (
            self._list_query()
            .filter(
                Listing.listing_type == listing_type,
                Listing.status == ListingStatus.PUBLISHED,
                Listing.is_active.is_(True),
            )
            .all()
        )

    def get_active(self) -> list[Listing]:
        return (
            self._list_query()
            .filter(Listing.status == ListingStatus.PUBLISHED, Listing.is_active.is_(True))
            .all()
        )

    def get_inactive(self) -> list[Listing]:
        return self._list_query().filter(Listing.is_active.is_(False)).all()

    def get_by_location_city(self, city: str) -> list[Listing]:
        return (
            self._list_query()
            .join(Listing.destination)
            .filter(
                Destination.name.ilike(f"%{city}%"),
                Listing.status == ListingStatus.PUBLISHED,
                Listing.is_active.is_(True),
            )
            .all()
        )

    def get_by_location_district(self, district: str) -> list[Listing]:
        return (
            self._list_query()
            .join(Listing.destination)
            .filter(
                Destination.name.ilike(f"%{district}%"),
                Listing.status == ListingStatus.PUBLISHED,
                Listing.is_active.is_(True),
            )
            .all()
        )

    def get_by_currency(self, currency: CurrencyCode) -> list[Listing]:
        return (
            self._list_query()
            .filter(
                Listing.base_currency == currency,
                Listing.status == ListingStatus.PUBLISHED,
                Listing.is_active.is_(True),
            )
            .all()
        )

    def count_by_type(self) -> dict:
        results = (
            self.db.query(Listing.listing_type, func.count(Listing.id))
            .group_by(Listing.listing_type)
            .all()
        )
        return {
            listing_type.value if hasattr(listing_type, "value") else listing_type: count
            for listing_type, count in results
        }

    def count_active(self) -> int:
        return self.db.query(Listing).filter(Listing.is_active.is_(True)).count()

    def count_inactive(self) -> int:
        return self.db.query(Listing).filter(Listing.is_active.is_(False)).count()

    def count_by_currency(self) -> dict:
        results = (
            self.db.query(Listing.base_currency, func.count(Listing.id))
            .group_by(Listing.base_currency)
            .all()
        )
        return {
            currency.value if hasattr(currency, "value") else currency: count
            for currency, count in results
        }

    def exists_by_slug(self, slug: str, exclude_listing_id: Optional[UUID] = None) -> bool:
        query = self.db.query(Listing).filter(Listing.slug == slug)

        if exclude_listing_id:
            query = query.filter(Listing.id != exclude_listing_id)

        return query.first() is not None

    def search_by_location(self, latitude: float, longitude: float, radius_km: float = 10.0) -> list[Listing]:
        lat_diff = radius_km / 111.0
        lng_diff = radius_km / 111.0

        return (
            self._list_query()
            .filter(
                and_(
                    Listing.latitude.between(latitude - lat_diff, latitude + lat_diff),
                    Listing.longitude.between(longitude - lng_diff, longitude + lng_diff),
                    Listing.latitude.is_not(None),
                    Listing.longitude.is_not(None),
                    Listing.status == ListingStatus.PUBLISHED,
                    Listing.is_active.is_(True),
                )
            )
            .all()
        )

    def _sync_detail(self, listing: Listing, listing_type: ListingType, payload: dict) -> None:
        relation_name, model_cls = self.DETAIL_MODEL_BY_TYPE[listing_type]
        detail_payload = payload.get(relation_name)
        if detail_payload is None:
            return

        existing_detail = getattr(listing, relation_name)
        if existing_detail is None:
            detail = model_cls(listing_id=listing.id, **detail_payload)
            self.db.add(detail)
            setattr(listing, relation_name, detail)
            return

        for field, value in detail_payload.items():
            setattr(existing_detail, field, value)

    def _clear_detail_for_type(self, listing: Listing, listing_type: ListingType) -> None:
        relation_name, _ = self.DETAIL_MODEL_BY_TYPE[listing_type]
        existing_detail = getattr(listing, relation_name)
        if existing_detail is not None:
            self.db.delete(existing_detail)

    def _sync_media(self, listing: Listing, media_payload: list[dict] | None) -> None:
        return

    def _is_variant_referenced(self, variant_id: UUID) -> bool:
        from sqlalchemy.exc import OperationalError
        from app.models.availabilityCalendar import AvailabilityCalendar
        from app.models.bookingItem import BookingItem
        from app.models.listingBlock import ListingBlock

        for model_cls, col in (
            (BookingItem, BookingItem.variant_id),
            (ListingBlock, ListingBlock.variant_id),
            (AvailabilityCalendar, AvailabilityCalendar.variant_id),
        ):
            try:
                with self.db.begin_nested():
                    if self.db.query(model_cls.id).filter(col == variant_id).first() is not None:
                        return True
            except OperationalError:
                continue
        return False

    def _replace_variants(self, listing: Listing, variants_payload: list[dict] | None) -> None:
        if variants_payload is None:
            return

        existing_variants = list(listing.variants or [])
        existing_by_id = {v.id: v for v in existing_variants if getattr(v, "id", None) is not None}
        existing_by_name = {
            (v.name or "").strip().lower(): v
            for v in existing_variants
            if (v.name or "").strip()
        }

        matched_ids: set[UUID] = set()
        resolved_pairs: list[tuple[dict, ListingVariant | None]] = []

        for variant_payload in variants_payload:
            matched: ListingVariant | None = None
            raw_id = variant_payload.get("id")
            if raw_id is not None:
                try:
                    vid = raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))
                    candidate = existing_by_id.get(vid)
                    if candidate is not None and candidate.id not in matched_ids:
                        matched = candidate
                except (ValueError, TypeError):
                    pass

            if matched is None:
                name_key = (variant_payload.get("name") or "").strip().lower()
                if name_key:
                    candidate = existing_by_name.get(name_key)
                    if candidate is not None and candidate.id not in matched_ids:
                        matched = candidate

            if matched is not None:
                matched_ids.add(matched.id)
            resolved_pairs.append((variant_payload, matched))

        # Handle removed variants first: soft-deactivate if referenced, hard-delete only if unreferenced.
        for existing_variant in existing_variants:
            if existing_variant.id in matched_ids:
                continue
            if self._is_variant_referenced(existing_variant.id):
                existing_variant.is_active = False
                existing_variant.is_default = False
            else:
                self.db.delete(existing_variant)
        self.db.flush()

        for variant_payload, matched_variant in resolved_pairs:
            pricing_payload = variant_payload["pricing"]
            if matched_variant is not None:
                matched_variant.name = variant_payload["name"]
                if hasattr(matched_variant, "description") and "description" in variant_payload:
                    matched_variant.description = variant_payload.get("description")
                matched_variant.booking_unit = variant_payload["booking_unit"]
                matched_variant.capacity_min = variant_payload.get("capacity_min")
                matched_variant.capacity_max = variant_payload.get("capacity_max")
                matched_variant.is_default = variant_payload.get("is_default", False)
                matched_variant.is_active = True

                existing_rules = sorted(
                    list(matched_variant.pricing_rules or []),
                    key=lambda rule: (rule.priority, rule.created_at, rule.id),
                )
                if existing_rules:
                    rule = existing_rules[0]
                    rule.amount = pricing_payload["amount"]
                    rule.currency = pricing_payload["currency"]
                    rule.priority = pricing_payload["priority"]
                    rule.pricing_rule_type = PricingRuleType.FIXED
                    rule.min_guest = variant_payload.get("capacity_min") or 1
                    rule.max_guest = variant_payload.get("capacity_max") or 999999
                else:
                    matched_variant.pricing_rules.append(
                        PricingRule(
                            amount=pricing_payload["amount"],
                            currency=pricing_payload["currency"],
                            priority=pricing_payload["priority"],
                            pricing_rule_type=PricingRuleType.FIXED,
                            min_guest=variant_payload.get("capacity_min") or 1,
                            max_guest=variant_payload.get("capacity_max") or 999999,
                        )
                    )
            else:
                variant = ListingVariant(
                    listing_id=listing.id,
                    name=variant_payload["name"],
                    booking_unit=variant_payload["booking_unit"],
                    capacity_min=variant_payload.get("capacity_min"),
                    capacity_max=variant_payload.get("capacity_max"),
                    is_default=variant_payload.get("is_default", False),
                    is_active=True,
                )
                if hasattr(variant, "description") and "description" in variant_payload:
                    variant.description = variant_payload.get("description")
                self.db.add(variant)
                self.db.flush()

                variant.pricing_rules.append(
                    PricingRule(
                        amount=pricing_payload["amount"],
                        currency=pricing_payload["currency"],
                        priority=pricing_payload["priority"],
                        pricing_rule_type=PricingRuleType.FIXED,
                        min_guest=variant_payload.get("capacity_min") or 1,
                        max_guest=variant_payload.get("capacity_max") or 999999,
                    )
                )
        self.db.flush()

    def _validate_variant_payload(self, listing_type: ListingType, variants_payload: list[dict] | None) -> None:
        if listing_type != ListingType.HOTEL or variants_payload is None:
            return
        if any(variant["booking_unit"] != BookingUnit.PER_ROOM for variant in variants_payload):
            raise ValueError("hotel listing variants must use per_room booking")

    def update_cover_media(self, listing: Listing, media_id: UUID | None) -> Listing:
        listing.cover_media_id = media_id
        self.db.flush()
        return listing


def get_listing_repository(db: Session = None) -> ListingRepository:
    if db is None:
        from app.config.database import SessionLocal

        db = SessionLocal()
    return ListingRepository(db)
