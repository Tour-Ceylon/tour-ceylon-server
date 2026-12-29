"""Sprint 3 — Safaris Backend verification tests."""
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import ARRAY as SA_ARRAY, create_engine, func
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
from app.api import deps
from app.api.v1 import booking_inquiries as booking_inquiries_router
from app.api.v1 import vendor_safaris as vendor_safaris_router
from app.config.database import get_db
from app.models.activityDetail import ActivityDetail
from app.models.availabilityCalendar import AvailabilityCalendar
from app.models.base import Base
from app.models.bookingItem import BookingItem
from app.models.destination import Destination
from app.models.enum import (
    BookingUnit,
    CurrencyCode,
    DestinationType,
    ListingStatus,
    ListingType,
    PricingRuleType,
    SafariType,
    UserRole,
)
from app.models.listing import Listing
from app.models.listingBlock import ListingBlock
from app.models.listingVariant import ListingVariant
from app.models.pricingRule import PricingRule
from app.models.safariDetail import SafariDetail
from app.models.user import User
from app.payments import pricing as payment_pricing
from app.repositories.listing_repo import ListingRepository
from app.schemas.booking_inquiry_schema import BookingInquiryCreate
from app.schemas.listing_schema import ListingSearchParams
from app.services.booking_inquiry_service import BookingInquiryService
from app.services.inquiry_totals import compute_totals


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
        admin = User(
            email="admin@tourceylon.com",
            full_name="Admin User",
            country="Sri Lanka",
            role=UserRole.ADMIN,
            is_active=True,
        )
        vendor = User(
            email="safari.vendor@tourceylon.com",
            full_name="Yala Safari Operator",
            country="Sri Lanka",
            role=UserRole.VENDOR,
            vendor_status="approved",
            is_active=True,
        )
        session.add_all([admin, vendor])
        session.commit()
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


def _future_date(days: int = 15) -> date:
    return (datetime.now(timezone.utc) + timedelta(days=days)).date()


def _get_vendor(db) -> User:
    return db.query(User).filter(User.email == "safari.vendor@tourceylon.com").first()


def _seed_destination(db, name: str = "Yala") -> Destination:
    dest = Destination(
        name=name,
        destination_type=DestinationType.CITY,
        latitude=6.3725,
        longitude=81.5185,
    )
    db.add(dest)
    db.flush()
    return dest


def _seed_safari(
    db,
    dest: Destination,
    *,
    vendor_id: UUID | None = None,
    title: str = "Yala Leopard Safari",
    slug: str | None = None,
    safari_type: SafariType = SafariType.MORNING,
    extra_details: dict | None = None,
    variants: list[dict] | None = None,
    currency: CurrencyCode = CurrencyCode.LKR,
) -> tuple[Listing, list[ListingVariant]]:
    listing = Listing(
        destination_id=dest.id,
        vendor_id=vendor_id,
        listing_type=ListingType.SAFARI,
        title=title,
        slug=slug or f"safari-{title.lower().replace(' ', '-')}",
        status=ListingStatus.PUBLISHED,
        base_currency=currency,
        is_active=True,
    )
    db.add(listing)
    db.flush()

    db.add(
        SafariDetail(
            listing_id=listing.id,
            national_park="Yala National Park",
            safari_type=safari_type,
            duration_minutes=240,
            guide_included=True,
            extra_details=extra_details or {},
        )
    )

    seeded_variants: list[ListingVariant] = []
    for idx, v_cfg in enumerate(variants or []):
        var = ListingVariant(
            listing_id=listing.id,
            name=v_cfg["name"],
            booking_unit=v_cfg["booking_unit"],
            capacity_min=v_cfg.get("capacity_min", 1),
            capacity_max=v_cfg.get("capacity_max", 6),
            is_default=v_cfg.get("is_default", idx == 0),
            is_active=v_cfg.get("is_active", True),
        )
        db.add(var)
        db.flush()
        db.add(
            PricingRule(
                variant_id=var.id,
                pricing_rule_type=PricingRuleType.FIXED,
                min_guest=v_cfg.get("capacity_min", 1),
                max_guest=v_cfg.get("capacity_max", 6),
                amount=v_cfg["price"],
                currency=currency,
                priority=idx + 1,
            )
        )
        seeded_variants.append(var)

    db.commit()
    db.refresh(listing)
    return listing, seeded_variants


def _make_inquiry_payload(
    cart_item: dict,
    *,
    payment_method: str = "online",
    currency: str = "LKR",
) -> BookingInquiryCreate:
    return BookingInquiryCreate(
        firstName="Kasun",
        lastName="Perera",
        email="kasun@example.com",
        phone="+94771234567",
        nationality="Sri Lankan",
        numberOfTravelers=int(cart_item.get("travelCount") or 1),
        paymentMethod=payment_method,
        cartItems=[cart_item],
        subtotal=Decimal("0"),
        total=Decimal("0"),
        currency=currency,
    )


def _make_api_client(db, user: User, monkeypatch) -> TestClient:
    monkeypatch.setattr(booking_inquiries_router, "send_inquiry_notification_email", lambda *a, **kw: None)
    monkeypatch.setattr(booking_inquiries_router, "send_customer_confirmation_email", lambda *a, **kw: None)
    monkeypatch.setattr(booking_inquiries_router, "send_vendor_notification_emails", lambda *a, **kw: None)
    monkeypatch.setattr(booking_inquiries_router, "enforce_public_booking_rate_limit", lambda *a, **kw: None)

    app = FastAPI()
    app.include_router(vendor_safaris_router.router, prefix="/api/v1/vendor/safaris")
    app.include_router(booking_inquiries_router.router, prefix="/api/v1/booking-inquiries")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[deps.get_current_user] = lambda: user
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. Safari Shared-Seat Capacity (availableUnits * capacity_max)
# ---------------------------------------------------------------------------


def test_safari_shared_seat_capacity(db):
    dest = _seed_destination(db)
    vendor = _get_vendor(db)
    day = _future_date(14)

    safari, [shared_var] = _seed_safari(
        db,
        dest,
        vendor_id=vendor.id,
        title="Minneriya Shared Seat Safari",
        safari_type=SafariType.SHARED,
        extra_details={
            "jeepPackages": [{"name": "Shared Jeep Seat", "availableUnits": 2, "maxPassengers": 6}],
        },
        variants=[
            {
                "name": "Shared Jeep Seat",
                "booking_unit": BookingUnit.PER_PERSON,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": 12000,
            }
        ],
    )

    svc = BookingInquiryService(db)

    # Booking 13 seats exceeds total_capacity = 2 * 6 = 12 -> 409
    with pytest.raises(HTTPException) as over_cap:
        svc.create_inquiry(
            _make_inquiry_payload(
                {
                    "listingId": str(safari.id),
                    "variantId": str(shared_var.id),
                    "bookingUnit": "per_person",
                    "selectedTimeSlot": "Morning",
                    "title": safari.title,
                    "travelDate": day.isoformat(),
                    "travelCount": 13,
                    "price": 12000,
                    "baseCurrency": "LKR",
                }
            )
        )
    assert over_cap.value.status_code == 409

    # Booking 3 seats succeeds and initializes total_capacity=12, reserved=3, available=9
    resp = svc.create_inquiry(
        _make_inquiry_payload(
            {
                "listingId": str(safari.id),
                "variantId": str(shared_var.id),
                "bookingUnit": "per_person",
                "selectedTimeSlot": "Morning",
                "title": safari.title,
                "travelDate": day.isoformat(),
                "travelCount": 3,
                "price": 12000,
                "baseCurrency": "LKR",
            }
        )
    )
    assert resp.reference

    cal = (
        db.query(AvailabilityCalendar)
        .filter(
            AvailabilityCalendar.variant_id == shared_var.id,
            func.date(AvailabilityCalendar.service_date) == day,
            AvailabilityCalendar.time_slot == "Morning",
        )
        .first()
    )
    assert cal is not None
    assert cal.total_capacity == 12
    assert cal.reserved_capacity == 3
    assert cal.available_capacity == 9


# ---------------------------------------------------------------------------
# 2. Multi-Jeep per_vehicle Pricing & AvailabilityCalendar Deduction
# ---------------------------------------------------------------------------


def test_multi_jeep_per_vehicle_pricing_and_inventory_deduction(db):
    dest = _seed_destination(db)
    vendor = _get_vendor(db)
    day = _future_date(18)
    jeep_price = 35000

    safari, [jeep_var] = _seed_safari(
        db,
        dest,
        vendor_id=vendor.id,
        title="Wilpattu Private 4x4",
        extra_details={
            "jeepPackages": [{"name": "Private 4x4 Jeep", "availableUnits": 5, "maxPassengers": 6}],
        },
        variants=[
            {
                "name": "Private 4x4 Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": jeep_price,
            }
        ],
    )

    cart_item = {
        "listingId": str(safari.id),
        "variantId": str(jeep_var.id),
        "bookingUnit": "per_vehicle",
        "selectedTimeSlot": "Morning",
        "title": safari.title,
        "travelDate": day.isoformat(),
        "travelCount": 8,
        "jeepCount": 2,
        "price": jeep_price,
        "baseCurrency": "LKR",
    }

    # Authoritative pricing charges 2 x jeep_price = 70,000
    priced = payment_pricing.price_cart(db, [cart_item])
    assert priced.subtotal == Decimal("70000.00")

    totals = compute_totals([cart_item], "LKR", db=db)
    assert totals.subtotal == Decimal("70000.00")
    assert totals.total == priced.amount

    # Booking inquiry creation charges 70,000 subtotal and deducts 2 jeeps from AvailabilityCalendar
    svc = BookingInquiryService(db)
    resp = svc.create_inquiry(_make_inquiry_payload(cart_item))
    assert resp.subtotal == Decimal("70000.00")

    booking_item = db.query(BookingItem).filter(BookingItem.variant_id == jeep_var.id).first()
    assert booking_item is not None
    assert float(booking_item.total_price) == float(2 * jeep_price)

    cal = (
        db.query(AvailabilityCalendar)
        .filter(
            AvailabilityCalendar.variant_id == jeep_var.id,
            func.date(AvailabilityCalendar.service_date) == day,
            AvailabilityCalendar.time_slot == "Morning",
        )
        .first()
    )
    assert cal is not None
    assert cal.total_capacity == 5
    assert cal.reserved_capacity == 2
    assert cal.available_capacity == 3


# ---------------------------------------------------------------------------
# 3. Per-Slot ListingBlock via Vendor API (Morning blocked 409, Afternoon 201)
# ---------------------------------------------------------------------------


def test_per_slot_listing_block_blocks_morning_and_allows_afternoon(db, monkeypatch):
    dest = _seed_destination(db)
    vendor = _get_vendor(db)
    day = _future_date(20)

    safari, [jeep_var] = _seed_safari(
        db,
        dest,
        vendor_id=vendor.id,
        title="Udawalawe Elephant Drive",
        extra_details={
            "jeepPackages": [{"name": "Private Safari Jeep", "availableUnits": 3, "maxPassengers": 6}],
        },
        variants=[
            {
                "name": "Private Safari Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": 30000,
            }
        ],
    )

    client = _make_api_client(db, vendor, monkeypatch)

    # Create Morning-only block via POST /api/v1/vendor/safaris/{id}/blocks with timeSlot
    block_res = client.post(
        f"/api/v1/vendor/safaris/{safari.id}/blocks",
        json={
            "variantIds": [str(jeep_var.id)],
            "startDate": day.isoformat(),
            "endDate": day.isoformat(),
            "reason": "Morning maintenance",
            "blockType": "maintenance",
            "timeSlot": "Morning",
        },
    )
    assert block_res.status_code == 201
    block_body = block_res.json()
    assert block_body["count"] == 1
    assert block_body["blocks"][0]["time_slot"] == "Morning"
    assert block_body["blocks"][0]["timeSlot"] == "Morning"

    # GET /blocks returns persisted time_slot & timeSlot
    list_res = client.get(f"/api/v1/vendor/safaris/{safari.id}/blocks")
    assert list_res.status_code == 200
    blocks = list_res.json()["blocks"]
    assert len(blocks) == 1
    assert blocks[0]["time_slot"] == "Morning"
    assert blocks[0]["timeSlot"] == "Morning"

    # Booking Morning slot -> 409
    morning_res = client.post(
        "/api/v1/booking-inquiries/",
        json={
            "firstName": "Amal",
            "lastName": "Silva",
            "email": "amal@example.com",
            "phone": "+94771112233",
            "nationality": "Sri Lankan",
            "numberOfTravelers": 4,
            "paymentMethod": "online",
            "currency": "LKR",
            "subtotal": 0,
            "total": 0,
            "cartItems": [
                {
                    "listingId": str(safari.id),
                    "variantId": str(jeep_var.id),
                    "bookingUnit": "per_vehicle",
                    "selectedTimeSlot": "Morning",
                    "title": safari.title,
                    "travelDate": day.isoformat(),
                    "travelCount": 4,
                    "price": 30000,
                    "baseCurrency": "LKR",
                }
            ],
        },
    )
    assert morning_res.status_code == 409

    # Booking Afternoon slot -> 201
    afternoon_res = client.post(
        "/api/v1/booking-inquiries/",
        json={
            "firstName": "Amal",
            "lastName": "Silva",
            "email": "amal@example.com",
            "phone": "+94771112233",
            "nationality": "Sri Lankan",
            "numberOfTravelers": 4,
            "paymentMethod": "online",
            "currency": "LKR",
            "subtotal": 0,
            "total": 0,
            "cartItems": [
                {
                    "listingId": str(safari.id),
                    "variantId": str(jeep_var.id),
                    "bookingUnit": "per_vehicle",
                    "selectedTimeSlot": "Afternoon",
                    "title": safari.title,
                    "travelDate": day.isoformat(),
                    "travelCount": 4,
                    "price": 30000,
                    "baseCurrency": "LKR",
                }
            ],
        },
    )
    assert afternoon_res.status_code == 201
    assert afternoon_res.json()["reference"]


# ---------------------------------------------------------------------------
# 4. Safari paymentPolicy == "full_online_payment" rejects pay_at_property (400)
# ---------------------------------------------------------------------------


def test_safari_full_online_payment_rejects_pay_at_property(db):
    dest = _seed_destination(db)
    vendor = _get_vendor(db)
    day = _future_date(22)

    safari, [jeep_var] = _seed_safari(
        db,
        dest,
        vendor_id=vendor.id,
        title="Kumana Online-Only Safari",
        extra_details={
            "paymentPolicy": "full_online_payment",
            "jeepPackages": [{"name": "Full Day 4x4", "availableUnits": 3, "maxPassengers": 6}],
        },
        variants=[
            {
                "name": "Full Day 4x4",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": 45000,
            }
        ],
    )

    svc = BookingInquiryService(db)
    cart_item = {
        "listingId": str(safari.id),
        "variantId": str(jeep_var.id),
        "bookingUnit": "per_vehicle",
        "title": safari.title,
        "travelDate": day.isoformat(),
        "travelCount": 2,
        "price": 45000,
        "baseCurrency": "LKR",
    }

    with pytest.raises(HTTPException) as err:
        svc.create_inquiry(_make_inquiry_payload(cart_item, payment_method="pay_at_property"))
    assert err.value.status_code == 400
    assert "online payment" in err.value.detail.lower()

    # Online payment succeeds
    ok_resp = svc.create_inquiry(_make_inquiry_payload(cart_item, payment_method="online"))
    assert ok_resp.reference


# ---------------------------------------------------------------------------
# 5. Vendor Safari Calendar returns real total_units, booked_units, blocked_units, available_units
# ---------------------------------------------------------------------------


def test_vendor_safari_calendar_returns_real_unit_counts(db, monkeypatch):
    dest = _seed_destination(db)
    vendor = _get_vendor(db)
    day1 = _future_date(25)
    day2 = day1 + timedelta(days=1)

    safari, [jeep_var, shared_var] = _seed_safari(
        db,
        dest,
        vendor_id=vendor.id,
        title="Yala Dual Mode Safari",
        extra_details={
            "jeepPackages": [
                {"name": "Private 4x4", "availableUnits": 4, "maxPassengers": 6},
                {"name": "Shared Seat", "availableUnits": 2, "maxPassengers": 6},
            ]
        },
        variants=[
            {
                "name": "Private 4x4",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": 36000,
            },
            {
                "name": "Shared Seat",
                "booking_unit": BookingUnit.PER_PERSON,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": 9000,
            },
        ],
    )

    svc = BookingInquiryService(db)
    # Book 2 private jeeps on day1 (out of 4)
    svc.create_inquiry(
        _make_inquiry_payload(
            {
                "listingId": str(safari.id),
                "variantId": str(jeep_var.id),
                "bookingUnit": "per_vehicle",
                "selectedTimeSlot": "Morning",
                "title": safari.title,
                "travelDate": day1.isoformat(),
                "travelCount": 8,
                "jeepCount": 2,
                "price": 36000,
                "baseCurrency": "LKR",
            }
        )
    )
    # Book 5 shared seats on day1 (out of 2 * 6 = 12)
    svc.create_inquiry(
        _make_inquiry_payload(
            {
                "listingId": str(safari.id),
                "variantId": str(shared_var.id),
                "bookingUnit": "per_person",
                "selectedTimeSlot": "Morning",
                "title": safari.title,
                "travelDate": day1.isoformat(),
                "travelCount": 5,
                "price": 9000,
                "baseCurrency": "LKR",
            }
        )
    )
    # Whole-listing block on day2
    db.add(
        ListingBlock(
            listing_id=safari.id,
            variant_id=None,
            start_date=day2,
            end_date=day2,
            time_slot=None,
            reason="Park closed",
            block_type="closure",
        )
    )
    db.commit()

    client = _make_api_client(db, vendor, monkeypatch)
    cal_res = client.get(
        f"/api/v1/vendor/safaris/{safari.id}/calendar",
        params={"startDate": day1.isoformat(), "endDate": day2.isoformat()},
    )
    assert cal_res.status_code == 200
    body = cal_res.json()
    by_name = {v["name"]: {e["date"]: e for e in v["entries"]} for v in body["entries"]}

    # Private 4x4 on day1: total=4, booked=2, blocked=0, available=2
    p_d1 = by_name["Private 4x4"][day1.isoformat()]
    assert p_d1["total_units"] == 4
    assert p_d1["booked_units"] == 2
    assert p_d1["blocked_units"] == 0
    assert p_d1["available_units"] == 2
    assert p_d1["available"] is True

    # Shared Seat on day1: total=12, booked=5, blocked=0, available=7
    s_d1 = by_name["Shared Seat"][day1.isoformat()]
    assert s_d1["total_units"] == 12
    assert s_d1["booked_units"] == 5
    assert s_d1["blocked_units"] == 0
    assert s_d1["available_units"] == 7
    assert s_d1["available"] is True

    # Day2 blocked: blocked_units == total_units, available_units == 0, available == False
    p_d2 = by_name["Private 4x4"][day2.isoformat()]
    assert p_d2["total_units"] == 4
    assert p_d2["booked_units"] == 0
    assert p_d2["blocked_units"] == 4
    assert p_d2["available_units"] == 0
    assert p_d2["available"] is False

    s_d2 = by_name["Shared Seat"][day2.isoformat()]
    assert s_d2["total_units"] == 12
    assert s_d2["blocked_units"] == 12
    assert s_d2["available_units"] == 0
    assert s_d2["available"] is False


# ---------------------------------------------------------------------------
# 6. Safari Browse Search: Multi-Jeep 7+ Guests & Whole-Listing Block Exclusion
# ---------------------------------------------------------------------------


def test_safari_browse_search_keeps_per_vehicle_for_large_groups_and_excludes_whole_blocks(db):
    dest = _seed_destination(db)
    vendor = _get_vendor(db)
    day = _future_date(30)

    # 6-seater per_vehicle safari (open on day)
    open_jeep_safari, _ = _seed_safari(
        db,
        dest,
        vendor_id=vendor.id,
        title="Open Yala 6-Seater Jeep",
        slug="open-yala-6-seater",
        variants=[
            {
                "name": "6-Seater Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": 30000,
            }
        ],
    )

    # 6-seater per_vehicle safari with WHOLE-LISTING block on day
    blocked_safari, _ = _seed_safari(
        db,
        dest,
        vendor_id=vendor.id,
        title="Blocked Yala Safari",
        slug="blocked-yala-safari",
        variants=[
            {
                "name": "6-Seater Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": 30000,
            }
        ],
    )
    db.add(
        ListingBlock(
            listing_id=blocked_safari.id,
            variant_id=None,
            time_slot=None,
            start_date=day,
            end_date=day,
            reason="Full day closure",
        )
    )

    # 6-seater per_vehicle safari with SLOT-ONLY block on day (Afternoon still open -> stays discoverable!)
    slot_blocked_safari, _ = _seed_safari(
        db,
        dest,
        vendor_id=vendor.id,
        title="Morning-Blocked Yala Safari",
        slug="morning-blocked-yala-safari",
        variants=[
            {
                "name": "6-Seater Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "price": 30000,
            }
        ],
    )
    db.add(
        ListingBlock(
            listing_id=slot_blocked_safari.id,
            variant_id=None,
            time_slot="Morning",
            start_date=day,
            end_date=day,
            reason="Morning slot maintenance",
        )
    )

    # Small per_person-only experience (capacity_max=4) should still be excluded for 8 guests
    small_exp = Listing(
        destination_id=dest.id,
        vendor_id=vendor.id,
        listing_type=ListingType.EXPERIENCE,
        title="Small Cooking Class",
        slug="small-cooking-class",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(small_exp)
    db.flush()
    db.add(ActivityDetail(listing_id=small_exp.id, activity_type="culinary", duration_minutes=120))
    db.add(
        ListingVariant(
            listing_id=small_exp.id,
            name="Standard",
            booking_unit=BookingUnit.PER_PERSON,
            capacity_min=1,
            capacity_max=4,
            is_default=True,
        )
    )
    db.commit()

    repo = ListingRepository(db)

    # 1) Group of 8 (adults=6, children=2) WITHOUT date -> 6-seater per_vehicle safaris ARE returned!
    no_date_results, _ = repo.search(
        ListingSearchParams(
            listing_type=ListingType.SAFARI,
            status=ListingStatus.PUBLISHED,
            is_active=True,
            adults=6,
            children=2,
        )
    )
    no_date_ids = {l.id for l in no_date_results}
    assert open_jeep_safari.id in no_date_ids
    assert blocked_safari.id in no_date_ids
    assert slot_blocked_safari.id in no_date_ids

    # 2) Group of 8 WITH start_date -> open & slot-blocked safaris returned, whole-listing blocked safari EXCLUDED!
    dated_results, _ = repo.search(
        ListingSearchParams(
            listing_type=ListingType.SAFARI,
            status=ListingStatus.PUBLISHED,
            is_active=True,
            adults=6,
            children=2,
            start_date=datetime.combine(day, datetime.min.time()),
        )
    )
    dated_ids = {l.id for l in dated_results}
    assert open_jeep_safari.id in dated_ids
    assert slot_blocked_safari.id in dated_ids
    assert blocked_safari.id not in dated_ids

    # 3) Non-safari listing with capacity_max=4 still excluded for 8 guests
    exp_results, _ = repo.search(
        ListingSearchParams(
            listing_type=ListingType.EXPERIENCE,
            status=ListingStatus.PUBLISHED,
            is_active=True,
            adults=6,
            children=2,
        )
    )
    assert small_exp.id not in {l.id for l in exp_results}
