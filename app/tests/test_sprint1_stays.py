"""Sprint 1 — Backend Stays / Hotels verification tests."""
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import ARRAY as SA_ARRAY, create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(PGUUID, "sqlite")
def _compile_uuid_sqlite(_t, _c, **_kw):
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_t, _c, **_kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
@compiles(SA_ARRAY, "sqlite")
def _compile_array_sqlite(_t, _c, **_kw):
    return "JSON"


os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

import app.models  # noqa: F401
from app.api.deps import get_current_user
from app.api.v1 import stays as stays_router
from app.api.v1 import vendor_stays as vendor_stays_router
from app.config.database import get_db
from app.core.cache import public_listings_cache
from app.models.base import Base
from app.models.booking import Booking
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import (
    BookingStatus,
    CurrencyCode,
    InquiryStatus,
    ListingStatus,
    ListingType,
    PaymentMethod,
    PaymentTransactionStatus,
    StayBookingStatus,
    UserRole,
)
from app.models.listing import Listing
from app.models.stay import (
    StayBooking,
    StayProperty,
    StayRoomType,
    StayRoomTypeCalendar,
    StayRoomUnit,
)
from app.models.user import User
from app.repositories.listing_repo import ListingRepository
from app.repositories.stay_repo import StayRepository
from app.schemas.listing_schema import ListingSearchParams
from app.schemas.stay_schema import (
    StayAvailabilitySearchRequest,
    StayBookingCreate,
    StayBookingItemCreate,
    StayPropertyCreate,
    StayPropertyUpdate,
    StayRoomTypeCreate,
    StayRoomTypeInput,
    StayRoomTypeUpdate,
    StayRoomUnitCreate,
    StayRoomUnitUpdate,
)
from app.services.stay_inventory_service import StayInventoryService, _today_colombo


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        public_listings_cache.clear()


def _seed_user(db, role: UserRole, email: str, vendor_status: str | None = None) -> User:
    user = User(
        email=email,
        full_name=email.split("@")[0],
        country="Sri Lanka",
        role=role,
        vendor_status=vendor_status,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _create_published_property(
    db,
    vendor: User,
    *,
    name: str = "Ceylon Crest Hotel",
    policies: dict | None = None,
    metadata: dict | None = None,
    room_types: list[StayRoomTypeInput] | None = None,
) -> StayProperty:
    repo = StayRepository(db)
    payload = StayPropertyCreate(
        name=name,
        propertyType="hotel",
        description="A calm stay in Kandy",
        city="Kandy",
        status="approved",
        policies=policies or {},
        metadata=metadata or {},
        roomTypes=room_types
        or [
            StayRoomTypeInput(
                name="Deluxe Room",
                count=2,
                maxGuests=2,
                basePrice=Decimal("10000"),
                currency="LKR",
            )
        ],
    )
    return repo.create_for_vendor(vendor.id, payload)


# ---------------------------------------------------------------------------
# 1. RoomInventory CRUD syncs ListingVariant, cache, and 90-day calendar
# ---------------------------------------------------------------------------


def test_room_inventory_crud_syncs_listing_variants_cache_and_calendar(db):
    vendor = _seed_user(db, UserRole.VENDOR, "vendor-inv@example.com", vendor_status="approved")
    prop = _create_published_property(db, vendor)
    inv = StayInventoryService(db)

    # Create a new room type -> ListingVariant synced & cache invalidated
    public_listings_cache.set("k1", {"stale": True})
    new_rt = inv.create_room_type(
        prop.id,
        StayRoomTypeCreate(
            name="Ocean Suite",
            maxGuests=4,
            basePrice=Decimal("25000"),
            currency="LKR",
        ),
    )
    assert public_listings_cache.get("k1") is None

    listing = db.get(Listing, prop.listing_id)
    db.refresh(listing)
    variant_names = {v.name: v for v in listing.variants}
    assert "Ocean Suite" in variant_names
    assert variant_names["Ocean Suite"].pricing["amount"] == 25000.0
    assert variant_names["Ocean Suite"].capacity_max == 4

    # Update room type price & discount -> ListingVariant PricingRule updates, base_price preserved
    public_listings_cache.set("k2", {"stale": True})
    updated_rt = inv.update_room_type(
        prop.id,
        new_rt.id,
        StayRoomTypeUpdate(
            basePrice=Decimal("20000"),
            discounts=[{"label": "Launch", "type": "percentage", "value": 10}],
        ),
    )
    assert public_listings_cache.get("k2") is None
    assert updated_rt.base_price == Decimal("20000")

    db.expire_all()
    listing = db.get(Listing, prop.listing_id)
    ocean_var = next(v for v in listing.variants if v.name == "Ocean Suite")
    assert ocean_var.pricing["amount"] == 18000.0  # 20000 - 10%

    # Create room unit -> refreshes calendar for next 90 days & invalidates cache
    public_listings_cache.set("k3", {"stale": True})
    unit = inv.create_room_unit(
        prop.id,
        StayRoomUnitCreate(roomTypeId=new_rt.id, roomNumber="OS-101", status="available"),
    )
    assert public_listings_cache.get("k3") is None

    today = _today_colombo()
    cal_today = (
        db.query(StayRoomTypeCalendar)
        .filter(
            StayRoomTypeCalendar.room_type_id == new_rt.id,
            StayRoomTypeCalendar.stay_date == today,
        )
        .first()
    )
    cal_90 = (
        db.query(StayRoomTypeCalendar)
        .filter(
            StayRoomTypeCalendar.room_type_id == new_rt.id,
            StayRoomTypeCalendar.stay_date == today + timedelta(days=90),
        )
        .first()
    )
    assert cal_today is not None and cal_today.total_units == 1 and cal_today.available_units == 1
    assert cal_90 is not None and cal_90.total_units == 1 and cal_90.available_units == 1

    # Update unit to maintenance -> calendar immediately drops to 0 available
    public_listings_cache.set("k4", {"stale": True})
    inv.update_room_unit(prop.id, unit.id, StayRoomUnitUpdate(status="maintenance"))
    assert public_listings_cache.get("k4") is None

    db.expire_all()
    cal_today_after = (
        db.query(StayRoomTypeCalendar)
        .filter(
            StayRoomTypeCalendar.room_type_id == new_rt.id,
            StayRoomTypeCalendar.stay_date == today,
        )
        .first()
    )
    assert cal_today_after.total_units == 0 and cal_today_after.available_units == 0

    # Delete unit & delete room type -> variant pruned & cache invalidated
    public_listings_cache.set("k5", {"stale": True})
    inv.delete_room_unit(prop.id, unit.id)
    assert public_listings_cache.get("k5") is None

    public_listings_cache.set("k6", {"stale": True})
    inv.delete_room_type(prop.id, new_rt.id)
    assert public_listings_cache.get("k6") is None

    db.expire_all()
    listing = db.get(Listing, prop.listing_id)
    assert "Ocean Suite" not in {v.name for v in listing.variants}


def test_stay_repo_mutations_invalidate_listings_cache(db):
    vendor = _seed_user(db, UserRole.VENDOR, "vendor-cache@example.com", vendor_status="approved")
    repo = StayRepository(db)

    public_listings_cache.set("search:all", {"items": []})
    prop = _create_published_property(db, vendor, name="Cache Test Hotel")
    assert public_listings_cache.get("search:all") is None

    public_listings_cache.set("search:all", {"items": []})
    repo.patch_property(prop.id, StayPropertyUpdate(description="Updated desc"), user_id=vendor.id)
    assert public_listings_cache.get("search:all") is None

    public_listings_cache.set("search:all", {"items": []})
    repo.update_property(
        prop.id,
        StayPropertyCreate(
            name="Cache Test Hotel v2",
            propertyType="hotel",
            city="Kandy",
            status="approved",
            roomTypes=[StayRoomTypeInput(name="Deluxe Room", count=1, maxGuests=2, basePrice=Decimal("12000"), currency="LKR")],
        ),
        user_id=vendor.id,
    )
    assert public_listings_cache.get("search:all") is None


# ---------------------------------------------------------------------------
# 2. Vendor Stay Booking Status: Card-Hold Capture & Direct Cancel Refresh
# ---------------------------------------------------------------------------


def test_vendor_stay_confirm_captures_hold_via_transition_and_direct_cancel_refreshes_calendar(db, monkeypatch):
    vendor = _seed_user(db, UserRole.VENDOR, "vendor-bk@example.com", vendor_status="approved")
    guest = _seed_user(db, UserRole.TOURIST, "guest-bk@example.com")
    prop = _create_published_property(db, vendor, name="Hold Capture Villa")
    inv = StayInventoryService(db)
    rt = prop.room_types[0]

    app = FastAPI()
    app.include_router(vendor_stays_router.router, prefix="/api/v1/vendor/stays")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: vendor
    client = TestClient(app)

    check_in = _today_colombo() + timedelta(days=10)
    check_out = check_in + timedelta(days=2)

    # A) Direct non-inquiry booking -> cancel refreshes calendar immediately
    direct_sb = inv.create_booking(
        StayBookingCreate(
            propertyId=prop.id,
            checkInDate=check_in,
            checkOutDate=check_out,
            guestName="Kasun Perera",
            items=[StayBookingItemCreate(roomTypeId=rt.id, roomCount=1, guests=2)],
        ),
        user_id=guest.id,
    )
    cal_booked = (
        db.query(StayRoomTypeCalendar)
        .filter(StayRoomTypeCalendar.room_type_id == rt.id, StayRoomTypeCalendar.stay_date == check_in)
        .first()
    )
    assert cal_booked.booked_units == 1 and cal_booked.available_units == 1

    res_cancel = client.patch(
        f"/api/v1/vendor/stays/{prop.id}/bookings/{direct_sb.id}/status",
        json={"status": "cancelled"},
    )
    assert res_cancel.status_code == 200, res_cancel.text
    assert res_cancel.json()["status"] == "cancelled"

    db.expire_all()
    cal_after_cancel = (
        db.query(StayRoomTypeCalendar)
        .filter(StayRoomTypeCalendar.room_type_id == rt.id, StayRoomTypeCalendar.stay_date == check_in)
        .first()
    )
    assert cal_after_cancel.booked_units == 0 and cal_after_cancel.available_units == 2

    # B) Inquiry-backed booking -> CONFIRMED transitions inquiry via BookingInquiryService (capturing card hold)
    inquiry = BookingInquiry(
        reference="INQ-HOLD-100",
        first_name="Nimal",
        last_name="Silva",
        email="nimal@example.com",
        phone="0771234567",
        nationality="LK",
        number_of_travelers=2,
        subtotal=Decimal("20000"),
        total=Decimal("22400"),
        currency=CurrencyCode.LKR,
        payment_method=PaymentMethod.ONLINE,
        status=InquiryStatus.PENDING_CONTACT,
        cart_items=[
            {
                "listing_id": str(prop.listing_id),
                "title": prop.name,
                "travel_date": check_in.isoformat(),
                "travel_date_end": check_out.isoformat(),
                "travel_count": 2,
                "price": 10000,
                "base_currency": "LKR",
                "selected_rooms": [{"roomId": str(rt.id), "roomName": rt.name, "qty": 1, "price": 10000}],
            }
        ],
    )
    db.add(inquiry)
    parent = Booking(
        booking_reference=inquiry.reference,
        user_id=guest.id,
        status=BookingStatus.PENDING,
        total_amount=Decimal("22400"),
        currency=CurrencyCode.LKR,
        payment_method=PaymentMethod.ONLINE,
        payment_status=PaymentTransactionStatus.PENDING,
        booked_at=datetime.now(timezone.utc),
    )
    db.add(parent)
    db.flush()
    inquiry.booking_id = parent.id
    inq_sb = StayBooking(
        booking_id=parent.id,
        property_id=prop.id,
        status=StayBookingStatus.PENDING,
        check_in_date=check_in,
        check_out_date=check_out,
        guest_name="Nimal Silva",
        metadata_json={"inquiry_reference": inquiry.reference},
    )
    db.add(inq_sb)
    db.commit()

    captured_calls = []
    from app.payments import service as payment_service
    from app.services import inquiry_approval

    monkeypatch.setattr(
        payment_service,
        "capture_for_target",
        lambda _db, target_type, target_id: captured_calls.append((target_type, target_id)) or None,
    )
    monkeypatch.setattr(inquiry_approval, "notify_inquiry_approved", lambda _db, _inq: True)

    res_confirm = client.patch(
        f"/api/v1/vendor/stays/{prop.id}/bookings/{inq_sb.id}/status",
        json={"status": "confirmed"},
    )
    assert res_confirm.status_code == 200, res_confirm.text
    assert res_confirm.json()["status"] == "confirmed"
    assert len(captured_calls) == 1
    assert captured_calls[0][1] == inquiry.id

    db.expire_all()
    refreshed_inq = db.get(BookingInquiry, inquiry.id)
    refreshed_sb = db.get(StayBooking, inq_sb.id)
    assert refreshed_inq.status == InquiryStatus.CONVERTED_TO_BOOKING
    assert refreshed_sb.status == StayBookingStatus.CONFIRMED


# ---------------------------------------------------------------------------
# 3. Discounts & Non-Refundable Rates in search_availability + Variants
# ---------------------------------------------------------------------------


def test_search_availability_and_variants_reflect_discounts_and_non_refundable(db):
    vendor = _seed_user(db, UserRole.VENDOR, "vendor-disc@example.com", vendor_status="approved")
    prop = _create_published_property(
        db,
        vendor,
        name="Discount Palms Resort",
        policies={"ratePlans": {"nonRefundableDiscountPercent": 15}},
        room_types=[
            StayRoomTypeInput(
                name="Lagoon Suite",
                count=2,
                maxGuests=2,
                basePrice=Decimal("200.00"),
                currency="USD",
                discounts=[
                    {"label": "Seasonal", "type": "percentage", "value": 10},  # 200 -> 180
                    {"label": "Welcome", "type": "flat", "value": 20},         # 180 -> 160
                ],
            )
        ],
    )

    # StayRoomType.base_price keeps original undiscounted price; ListingVariant PricingRule uses effective price (160)
    rt = prop.room_types[0]
    assert rt.base_price == Decimal("200.00")
    listing = db.get(Listing, prop.listing_id)
    assert listing.variants[0].pricing["amount"] == 160.0

    # search_availability returns effectiveNightlyRate=160, totalPrice=480 (3 nights), nonRefundableNightlyRate=136 (15% off 160)
    inv = StayInventoryService(db)
    check_in = _today_colombo() + timedelta(days=5)
    check_out = check_in + timedelta(days=3)
    avail = inv.search_availability(
        StayAvailabilitySearchRequest(
            propertyId=prop.id,
            checkInDate=check_in,
            checkOutDate=check_out,
            guests=2,
        )
    )
    assert len(avail.room_types) == 1
    row = avail.room_types[0]
    assert row.effective_nightly_rate == Decimal("160.00")
    assert row.total_price == Decimal("480.00")
    assert len(row.discounts) == 2
    assert row.non_refundable_available is True
    assert row.non_refundable_discount_percent == Decimal("15")
    assert row.non_refundable_nightly_rate == Decimal("136.00")
    assert all(n.nightly_price == Decimal("160.00") for n in row.nightly_prices)

    # Verify camelCase aliases serialize cleanly
    dumped = row.model_dump(by_alias=True)
    assert dumped["effectiveNightlyRate"] == Decimal("160.00")
    assert dumped["nonRefundableAvailable"] is True
    assert dumped["nonRefundableDiscountPercent"] == Decimal("15")
    assert dumped["nonRefundableNightlyRate"] == Decimal("136.00")


# ---------------------------------------------------------------------------
# 4. Contiguous-Night Availability, Zero-Room Exclusion, Multi-Room Search, & HotelDetail
# ---------------------------------------------------------------------------


def test_get_available_stay_property_ids_rejects_empty_and_split_room_false_positive(db):
    vendor = _seed_user(db, UserRole.VENDOR, "vendor-split@example.com", vendor_status="approved")
    guest = _seed_user(db, UserRole.TOURIST, "guest-split@example.com")
    inv = StayInventoryService(db)

    # Property 1: 0 room types -> NEVER returned as available
    empty_prop = StayProperty(
        vendor_id=vendor.id,
        name="Empty Shell Hotel",
        property_type="hotel",
        status="published",
    )
    db.add(empty_prop)
    db.commit()

    # Property 2: Two room types (1 unit each). Book RT-A on Night 1, RT-B on Night 2 -> split-room false positive!
    split_prop = _create_published_property(
        db,
        vendor,
        name="Split Night Hotel",
        room_types=[
            StayRoomTypeInput(name="Room A", count=1, maxGuests=2, basePrice=Decimal("10000"), currency="LKR"),
            StayRoomTypeInput(name="Room B", count=1, maxGuests=2, basePrice=Decimal("10000"), currency="LKR"),
        ],
    )
    rt_a = next(rt for rt in split_prop.room_types if rt.name == "Room A")
    rt_b = next(rt for rt in split_prop.room_types if rt.name == "Room B")

    night1 = _today_colombo() + timedelta(days=15)
    night2 = night1 + timedelta(days=1)
    night3 = night1 + timedelta(days=2)

    inv.create_booking(
        StayBookingCreate(
            propertyId=split_prop.id,
            checkInDate=night1,
            checkOutDate=night2,
            guestName="Guest A",
            items=[StayBookingItemCreate(roomTypeId=rt_a.id, roomCount=1, guests=2)],
        ),
        user_id=guest.id,
    )
    inv.create_booking(
        StayBookingCreate(
            propertyId=split_prop.id,
            checkInDate=night2,
            checkOutDate=night3,
            guestName="Guest B",
            items=[StayBookingItemCreate(roomTypeId=rt_b.id, roomCount=1, guests=2)],
        ),
        user_id=guest.id,
    )

    # Property 3: 1 room type with 2 units free across both nights -> available for 1 or 2 rooms!
    good_prop = _create_published_property(
        db,
        vendor,
        name="Contiguous Two-Room Hotel",
        room_types=[
            StayRoomTypeInput(name="Double", count=2, maxGuests=2, basePrice=Decimal("10000"), currency="LKR"),
        ],
    )

    avail_1 = inv.get_available_stay_property_ids(night1, night3, rooms=1)
    assert empty_prop.id not in avail_1
    assert split_prop.id not in avail_1
    assert split_prop.listing_id not in avail_1
    assert good_prop.id in avail_1
    assert good_prop.listing_id in avail_1

    # Multi-room browse search: 4 adults across 2 rooms (each room max_guests=2)
    listing_repo = ListingRepository(db)
    results_with_dates, total_with_dates = listing_repo.search(
        ListingSearchParams(
            listing_type=ListingType.HOTEL,
            start_date=datetime.combine(night1, datetime.min.time()),
            end_date=datetime.combine(night3, datetime.min.time()),
            adults=4,
            rooms=2,
            is_active=True,
            status=ListingStatus.PUBLISHED,
        )
    )
    assert total_with_dates == 1
    assert results_with_dates[0].id == good_prop.listing_id

    # Multi-room browse search WITHOUT dates: 4 adults across 2 rooms succeeds; 5 adults across 2 rooms fails
    results_no_dates, total_no_dates = listing_repo.search(
        ListingSearchParams(
            listing_type=ListingType.HOTEL,
            adults=4,
            rooms=2,
            is_active=True,
            status=ListingStatus.PUBLISHED,
        )
    )
    assert good_prop.listing_id in {l.id for l in results_no_dates}

    _, total_too_many = listing_repo.search(
        ListingSearchParams(
            listing_type=ListingType.HOTEL,
            adults=5,
            rooms=2,
            is_active=True,
            status=ListingStatus.PUBLISHED,
        )
    )
    assert total_too_many == 0


def test_hotel_detail_projections_smoking_policy_star_rating_and_postal_code(db):
    vendor = _seed_user(db, UserRole.VENDOR, "vendor-proj@example.com", vendor_status="approved")

    # 1. Missing starRating -> None (NOT default 3), smokingAllowed=False -> "Non-smoking property", postalCode projected
    p_non_smoking = _create_published_property(
        db,
        vendor,
        name="Non-Smoking Retreat",
        policies={"smokingAllowed": False},
        metadata={"postalCode": "20000"},
    )
    l1 = db.get(Listing, p_non_smoking.listing_id)
    assert l1.hotel_detail.star_rating is None
    assert l1.hotel_detail.smoking_policy == "Non-smoking property"
    assert l1.hotel_detail.postal_code == "20000"

    # 2. houseRules.Smoking=False -> "Non-smoking property", explicit starRating="4 Stars" -> 4
    p_house_rule = _create_published_property(
        db,
        vendor,
        name="House Rule Hotel",
        policies={"houseRules": {"Smoking": False}},
        metadata={"starRating": "4 Stars"},
    )
    l2 = db.get(Listing, p_house_rule.listing_id)
    assert l2.hotel_detail.star_rating == 4
    assert l2.hotel_detail.smoking_policy == "Non-smoking property"

    # 3. smokingAllowed=True -> "Smoking allowed"
    p_smoking = _create_published_property(
        db,
        vendor,
        name="Smoking Lounge Inn",
        policies={"smokingAllowed": True},
    )
    l3 = db.get(Listing, p_smoking.listing_id)
    assert l3.hotel_detail.smoking_policy == "Smoking allowed"
    assert l3.hotel_detail.star_rating is None

    # 4. Unspecified smoking -> "See room details"
    p_default = _create_published_property(db, vendor, name="Neutral Inn")
    l4 = db.get(Listing, p_default.listing_id)
    assert l4.hotel_detail.smoking_policy == "See room details"


# ---------------------------------------------------------------------------
# 5. Past-Date Guard on POST /stays/bookings
# ---------------------------------------------------------------------------


def test_stays_booking_rejects_past_check_in_date_with_400(db):
    vendor = _seed_user(db, UserRole.VENDOR, "vendor-past@example.com", vendor_status="approved")
    guest = _seed_user(db, UserRole.TOURIST, "guest-past@example.com")
    prop = _create_published_property(db, vendor, name="Future Only Hotel")
    rt = prop.room_types[0]

    app = FastAPI()
    app.include_router(stays_router.router, prefix="/api/v1/stays")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: guest
    client = TestClient(app)

    yesterday = _today_colombo() - timedelta(days=1)
    today = _today_colombo()
    res = client.post(
        "/api/v1/stays/bookings",
        json={
            "propertyId": str(prop.id),
            "checkInDate": yesterday.isoformat(),
            "checkOutDate": today.isoformat(),
            "guestName": "Late Guest",
            "items": [{"roomTypeId": str(rt.id), "roomCount": 1, "guests": 1}],
        },
    )
    assert res.status_code == 400
    assert "past" in res.json()["detail"].lower()


# ---------------------------------------------------------------------------
# 6. Booking.com Multi-Room Capacity & Over-Capacity Rejection (20 Guests Guard)
# ---------------------------------------------------------------------------


def test_stay_multi_room_availability_and_max_guest_enforcement(db):
    from fastapi import HTTPException
    from app.models.enum import CurrencyCode, PaymentMethod
    from app.models.stay import StayBooking, StayBookingRoom
    from app.schemas.booking_inquiry_schema import BookingInquiryCreate, CartItemSchema
    from app.services.booking_inquiry_service import BookingInquiryService

    vendor = _seed_user(db, UserRole.VENDOR, "vendor-cap@example.com", vendor_status="approved")
    _seed_user(db, UserRole.ADMIN, "admin-cap@example.com")
    prop = _create_published_property(
        db,
        vendor,
        name="Payment Testing Resort",
        room_types=[
            StayRoomTypeInput(
                name="Deluxe Room",
                count=4,
                maxGuests=4,
                basePrice=Decimal("9800.00"),
                currency="LKR",
            )
        ],
    )
    rt = prop.room_types[0]
    inv = StayInventoryService(db)
    check_in = _today_colombo() + timedelta(days=7)
    check_out = check_in + timedelta(days=1)

    # 1. 6 guests fits across 2x 4-guest Deluxe Rooms (total property capacity = 16)
    avail_6 = inv.search_availability(
        StayAvailabilitySearchRequest(
            propertyId=prop.id,
            checkInDate=check_in,
            checkOutDate=check_out,
            guests=6,
        )
    )
    assert avail_6.can_accommodate_guests is True
    assert avail_6.total_available_units == 4
    assert avail_6.total_available_guest_capacity == 16
    assert len(avail_6.room_types) == 1
    assert avail_6.room_types[0].available_count == 4
    assert avail_6.room_types[0].max_guests == 4

    # 2. 21 guests exceeds entire property capacity (16): still returns room data + canAccommodateGuests=False
    avail_21 = inv.search_availability(
        StayAvailabilitySearchRequest(
            propertyId=prop.id,
            checkInDate=check_in,
            checkOutDate=check_out,
            guests=21,
        )
    )
    assert avail_21.can_accommodate_guests is False
    assert avail_21.total_available_guest_capacity == 16
    assert len(avail_21.room_types) == 1

    inq_svc = BookingInquiryService(db)

    # 3. Attempting to book 1x Deluxe Room (max 4) for 20 guests MUST be rejected with HTTP 400
    with pytest.raises(HTTPException) as exc_20:
        inq_svc.create_inquiry(
            BookingInquiryCreate(
                firstName="Over",
                lastName="Capacity",
                email="overcap@example.com",
                phone="+94771234567",
                nationality="Sri Lanka",
                numberOfTravelers=20,
                paymentMethod=PaymentMethod.PAY_AT_PROPERTY,
                currency=CurrencyCode.LKR,
                cartItems=[
                    CartItemSchema(
                        listingId=str(prop.listing_id),
                        title=prop.name,
                        travelDate=f"{check_in.isoformat()} to {check_out.isoformat()}",
                        travelDateEnd=check_out.isoformat(),
                        travelCount=1,
                        passengers=20,
                        price=Decimal("9800.00"),
                        baseCurrency=CurrencyCode.LKR,
                        selectedRooms=[
                            {
                                "roomId": str(rt.id),
                                "roomTypeId": str(rt.id),
                                "roomName": rt.name,
                                "qty": 1,
                                "maxGuests": 4,
                                "price": 9800,
                            }
                        ],
                    )
                ],
            )
        )
    assert exc_20.value.status_code == 400
    assert "accommodate up to 4" in exc_20.value.detail
    assert db.query(StayBooking).count() == 0

    # 4. Tampering numberOfTravelers=20 while item.passengers=2 on a single-stay cart MUST also fail
    with pytest.raises(HTTPException) as exc_tamper:
        inq_svc.create_inquiry(
            BookingInquiryCreate(
                firstName="Tamper",
                lastName="Guest",
                email="tamper@example.com",
                phone="+94771234567",
                nationality="Sri Lanka",
                numberOfTravelers=20,
                paymentMethod=PaymentMethod.PAY_AT_PROPERTY,
                currency=CurrencyCode.LKR,
                cartItems=[
                    CartItemSchema(
                        listingId=str(prop.listing_id),
                        title=prop.name,
                        travelDate=f"{check_in.isoformat()} to {check_out.isoformat()}",
                        travelDateEnd=check_out.isoformat(),
                        travelCount=1,
                        passengers=2,
                        price=Decimal("9800.00"),
                        baseCurrency=CurrencyCode.LKR,
                        selectedRooms=[
                            {
                                "roomId": str(rt.id),
                                "roomTypeId": str(rt.id),
                                "roomName": rt.name,
                                "qty": 1,
                                "maxGuests": 4,
                                "price": 9800,
                            }
                        ],
                    )
                ],
            )
        )
    assert exc_tamper.value.status_code == 400
    assert db.query(StayBooking).count() == 0

    # 5. Valid multi-room booking: 2x Deluxe Rooms (max 8) for 6 guests succeeds & distributes 3 + 3 in DB
    created = inq_svc.create_inquiry(
        BookingInquiryCreate(
            firstName="Family",
            lastName="Group",
            email="family6@example.com",
            phone="+94771234567",
            nationality="Sri Lanka",
            numberOfTravelers=6,
            paymentMethod=PaymentMethod.PAY_AT_PROPERTY,
            currency=CurrencyCode.LKR,
            cartItems=[
                CartItemSchema(
                    listingId=str(prop.listing_id),
                    title=prop.name,
                    travelDate=f"{check_in.isoformat()} to {check_out.isoformat()}",
                    travelDateEnd=check_out.isoformat(),
                    travelCount=2,
                    passengers=6,
                    price=Decimal("19600.00"),
                    baseCurrency=CurrencyCode.LKR,
                    selectedRooms=[
                        {
                            "roomId": str(rt.id),
                            "roomTypeId": str(rt.id),
                            "roomName": rt.name,
                            "qty": 2,
                            "maxGuests": 4,
                            "price": 9800,
                        }
                    ],
                )
            ],
        )
    )
    assert created.reference
    rooms_in_db = db.query(StayBookingRoom).all()
    assert len(rooms_in_db) == 2
    assert sorted(r.guests for r in rooms_in_db) == [3, 3]
    assert sum(r.guests for r in rooms_in_db) == 6
