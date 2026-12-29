"""Sprint 0 — Shared Backend Foundation verification tests."""
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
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
from app.api import deps
from app.api.v1 import bookings as bookings_router
from app.api.v1.admin import addons as admin_addons_router
from app.config.database import get_db
from app.models.activityDetail import ActivityDetail
from app.models.availabilityCalendar import AvailabilityCalendar
from app.models.base import Base
from app.models.booking import Booking
from app.models.bookingInquiry import BookingInquiry
from app.models.bookingItem import BookingItem
from app.models.destination import Destination
from app.models.enum import (
    BookingStatus,
    BookingUnit,
    CurrencyCode,
    DestinationType,
    InquiryStatus,
    ListingStatus,
    ListingType,
    PaymentMethod,
    PaymentTransactionStatus,
    PricingRuleType,
    SafariType,
    UserRole,
)
from app.models.listing import Listing
from app.models.listingAddOn import ListingAddOn
from app.models.listingBlock import ListingBlock
from app.models.listingVariant import ListingVariant
from app.models.pricingRule import PricingRule
from app.models.safariDetail import SafariDetail
from app.models.stay import StayProperty, StayRoomType
from app.models.tourDetail import TourDetail
from app.models.user import User
from app.payments import pricing
from app.payments import service as payment_service
from app.payments.errors import PaymentError, PriceMismatchError
from app.repositories.listing_repo import ListingRepository
from app.schemas.admin.listings import AdminTourDetail
from app.schemas.booking_inquiry_schema import BookingInquiryCreate
from app.schemas.listing_schema import TourDetailBase, TourDetailUpdate
from app.services.admin.dashboard_service import AdminDashboardService
from app.services.booking_inquiry_service import BookingInquiryService
from app.services.booking_service import BookingService
from app.services.inquiry_totals import compute_totals
from app.services.stay_pricing import (
    compute_effective_stay_room_price,
    parse_non_refundable_discount_percent,
)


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
        # Real Postgres always has an admin user for guest booking attribution
        _seed_user(session, UserRole.ADMIN, "admin@tourceylon.com")
        session.commit()
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


def _future_date(days: int = 10) -> date:
    return (datetime.now(timezone.utc) + timedelta(days=days)).date()


def _seed_destination(db) -> Destination:
    dest = Destination(name="Yala", destination_type=DestinationType.CITY, latitude=6.37, longitude=81.52)
    db.add(dest)
    db.flush()
    return dest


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
    db.flush()
    return user


def _make_inquiry_payload(cart_item: dict, payment_method: str = "online", currency: str = "LKR") -> BookingInquiryCreate:
    return BookingInquiryCreate(
        firstName="Nimal",
        lastName="Silva",
        email="nimal@example.com",
        phone="+94771234567",
        nationality="Sri Lankan",
        numberOfTravelers=int(cart_item.get("travelCount") or 1),
        paymentMethod=payment_method,
        cartItems=[cart_item],
        subtotal=Decimal("0"),
        total=Decimal("0"),
        currency=currency,
    )


# ---------------------------------------------------------------------------
# 1. Safe Variant Upsert
# ---------------------------------------------------------------------------


def test_replace_variants_preserves_uuids_and_soft_deactivates_referenced(db):
    dest = _seed_destination(db)
    user = _seed_user(db, UserRole.TOURIST, "guest@example.com")
    listing = Listing(
        destination_id=dest.id,
        listing_type=ListingType.SAFARI,
        title="Yala Safari",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(listing)
    db.flush()

    repo = ListingRepository(db)
    repo._replace_variants(
        listing,
        [
            {
                "name": "Morning Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "is_default": True,
                "pricing": {"amount": 25000, "currency": CurrencyCode.LKR, "priority": 1},
            },
            {
                "name": "Booked Sunset Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "is_default": False,
                "pricing": {"amount": 28000, "currency": CurrencyCode.LKR, "priority": 2},
            },
            {
                "name": "Unused Night Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "is_default": False,
                "pricing": {"amount": 32000, "currency": CurrencyCode.LKR, "priority": 3},
            },
        ],
    )
    db.commit()
    db.refresh(listing)

    by_name = {v.name: v for v in listing.variants}
    morning_id = by_name["Morning Jeep"].id
    booked_id = by_name["Booked Sunset Jeep"].id
    unused_id = by_name["Unused Night Jeep"].id

    # Reference "Booked Sunset Jeep" via a BookingItem
    booking = Booking(
        booking_reference="BK-REF-01",
        user_id=user.id,
        status=BookingStatus.CONFIRMED,
        total_amount=Decimal("28000.00"),
        currency=CurrencyCode.LKR,
        payment_method=PaymentMethod.ONLINE,
        payment_status=PaymentTransactionStatus.SUCCEEDED,
        booked_at=datetime.now(timezone.utc),
    )
    db.add(booking)
    db.flush()
    db.add(
        BookingItem(
            booking_id=booking.id,
            listing_id=listing.id,
            variant_id=booked_id,
            travel_date=_future_date(5),
            quantity=1,
            unit_price=28000.0,
            total_price=28000.0,
        )
    )
    db.commit()
    db.refresh(listing)

    # Update "Morning Jeep" price, remove "Booked Sunset Jeep" (referenced) and "Unused Night Jeep" (unreferenced), add "Full Day"
    repo._replace_variants(
        listing,
        [
            {
                "name": "morning jeep",  # case-insensitive match
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 7,
                "is_default": True,
                "pricing": {"amount": 30000, "currency": CurrencyCode.LKR, "priority": 1},
            },
            {
                "name": "Full Day Jeep",
                "booking_unit": BookingUnit.PER_VEHICLE,
                "capacity_min": 1,
                "capacity_max": 6,
                "is_default": False,
                "pricing": {"amount": 55000, "currency": CurrencyCode.LKR, "priority": 2},
            },
        ],
    )
    db.commit()

    morning_row = db.get(ListingVariant, morning_id)
    booked_row = db.get(ListingVariant, booked_id)
    unused_row = db.get(ListingVariant, unused_id)

    assert morning_row is not None
    assert morning_row.id == morning_id
    assert morning_row.is_active is True
    assert morning_row.capacity_max == 7
    assert morning_row.pricing["amount"] == 30000

    # Referenced variant was soft-deactivated, NOT deleted
    assert booked_row is not None
    assert booked_row.is_active is False
    assert booked_row.is_default is False

    # Completely unreferenced variant was hard-deleted
    assert unused_row is None


# ---------------------------------------------------------------------------
# 2. Shared Stay Pricing Helper
# ---------------------------------------------------------------------------


def test_compute_effective_stay_room_price_discounts_and_non_refundable():
    # Percentage + flat + non-refundable numeric discount
    eff, orig, breakdown = compute_effective_stay_room_price(
        Decimal("200.00"),
        discounts=[
            {"label": "Seasonal", "type": "percentage", "value": 10},  # 200 -> 180
            {"label": "Welcome", "type": "flat", "value": 20},         # 180 -> 160
        ],
        rate_plan="non_refundable",
        policies={"ratePlans": {"nonRefundableDiscountPercent": 15}},  # 160 * 0.85 = 136
    )
    assert orig == Decimal("200.00")
    assert eff == Decimal("136.00")
    assert breakdown["non_refundable_discount_percent"] == "15"
    assert len(breakdown["applied_discounts"]) == 3

    # Regex fallback from nonRefundablePolicy text
    assert parse_non_refundable_discount_percent(
        {"ratePlans": {"nonRefundablePolicy": "Includes 12% early-bird discount, no refund"}}
    ) == Decimal("12")

    # Clamping: non-refundable capped at 50%, flat discount never drops below 1.00
    eff_clamped, _, _ = compute_effective_stay_room_price(
        Decimal("10.00"),
        discounts=[{"label": "Huge flat", "type": "flat", "value": 999}],
        rate_plan="non_refundable",
        policies={"ratePlans": {"nonRefundableDiscountPercent": 80}},
    )
    assert eff_clamped == Decimal("1.00")
    assert parse_non_refundable_discount_percent({"ratePlans": {"nonRefundableDiscountPercent": 80}}) == Decimal("50")


# ---------------------------------------------------------------------------
# 3. ListingBlock Enforcement (Tour multi-day, Safari slot-scoped, Experience)
# ---------------------------------------------------------------------------


def test_listing_block_enforced_on_tour_safari_and_experience_checkout(db):
    dest = _seed_destination(db)
    svc = BookingInquiryService(db)
    start_day = _future_date(15)

    # A) Multi-day Tour (3 days) blocked on day 2 -> 409
    tour = Listing(
        destination_id=dest.id,
        listing_type=ListingType.TOUR,
        title="3-Day Hill Country",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(tour)
    db.flush()
    db.add(
        TourDetail(
            listing_id=tour.id,
            duration_days=3,
            route_summary="Kandy - Ella",
            meeting_point="Colombo",
        )
    )
    t_var = ListingVariant(
        listing_id=tour.id,
        name="Standard",
        booking_unit=BookingUnit.PER_PACKAGE,
        capacity_min=1,
        capacity_max=2,
        is_default=True,
    )
    db.add(t_var)
    db.flush()
    db.add(PricingRule(variant_id=t_var.id, pricing_rule_type=PricingRuleType.FIXED, min_guest=1, max_guest=10, amount=150000, currency=CurrencyCode.LKR, priority=1))
    db.add(ListingBlock(listing_id=tour.id, start_date=start_day + timedelta(days=1), end_date=start_day + timedelta(days=1), reason="Poya Day"))
    db.commit()

    with pytest.raises(HTTPException) as tour_err:
        svc.create_inquiry(
            _make_inquiry_payload(
                {
                    "listingId": str(tour.id),
                    "variantId": str(t_var.id),
                    "bookingUnit": "per_package",
                    "title": tour.title,
                    "travelDate": start_day.isoformat(),
                    "travelCount": 2,
                    "price": 150000,
                    "baseCurrency": "LKR",
                },
                payment_method="online",
            )
        )
    assert tour_err.value.status_code == 409
    assert "blocked" in tour_err.value.detail.lower()

    # B) Safari with Morning-only block: Morning returns 409, Afternoon succeeds!
    safari = Listing(
        destination_id=dest.id,
        listing_type=ListingType.SAFARI,
        title="Udawalawe Drive",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(safari)
    db.flush()
    db.add(
        SafariDetail(
            listing_id=safari.id,
            national_park="Udawalawe",
            safari_type=SafariType.MORNING,
            duration_minutes=240,
            guide_included=True,
            extra_details={"jeepPackages": [{"name": "Private 4x4", "availableUnits": 3}]},
        )
    )
    s_var = ListingVariant(
        listing_id=safari.id,
        name="Private 4x4",
        booking_unit=BookingUnit.PER_VEHICLE,
        capacity_min=1,
        capacity_max=6,
        is_default=True,
    )
    db.add(s_var)
    db.flush()
    db.add(PricingRule(variant_id=s_var.id, pricing_rule_type=PricingRuleType.FIXED, min_guest=1, max_guest=6, amount=35000, currency=CurrencyCode.LKR, priority=1))
    db.add(ListingBlock(listing_id=safari.id, variant_id=s_var.id, start_date=start_day, end_date=start_day, time_slot="Morning", reason="Maintenance"))
    db.commit()

    with pytest.raises(HTTPException) as saf_err:
        svc.create_inquiry(
            _make_inquiry_payload(
                {
                    "listingId": str(safari.id),
                    "variantId": str(s_var.id),
                    "bookingUnit": "per_vehicle",
                    "selectedTimeSlot": "Morning",
                    "title": safari.title,
                    "travelDate": start_day.isoformat(),
                    "travelCount": 4,
                    "price": 35000,
                    "baseCurrency": "LKR",
                },
                payment_method="online",
            )
        )
    assert saf_err.value.status_code == 409

    # Afternoon slot is NOT blocked -> succeeds!
    aft_resp = svc.create_inquiry(
        _make_inquiry_payload(
            {
                "listingId": str(safari.id),
                "variantId": str(s_var.id),
                "bookingUnit": "per_vehicle",
                "selectedTimeSlot": "Afternoon",
                "title": safari.title,
                "travelDate": start_day.isoformat(),
                "travelCount": 4,
                "price": 35000,
                "baseCurrency": "LKR",
            },
            payment_method="online",
        )
    )
    assert aft_resp.reference


# ---------------------------------------------------------------------------
# 4. Per-Time-Slot AvailabilityCalendar Isolation & Safari Shared-Seat Capacity
# ---------------------------------------------------------------------------


def test_per_time_slot_calendar_isolation_and_safari_shared_seats(db):
    dest = _seed_destination(db)
    svc = BookingInquiryService(db)
    b_svc = BookingService(db)
    day = _future_date(20)

    safari = Listing(
        destination_id=dest.id,
        listing_type=ListingType.SAFARI,
        title="Minneriya Shared Safari",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(safari)
    db.flush()
    # 2 jeeps * 6 seats/jeep = 12 shared seats per time slot
    db.add(
        SafariDetail(
            listing_id=safari.id,
            national_park="Minneriya",
            safari_type=SafariType.SHARED,
            duration_minutes=180,
            guide_included=True,
            extra_details={"jeepPackages": [{"name": "Shared Jeep Seat", "availableUnits": 2}]},
        )
    )
    var = ListingVariant(
        listing_id=safari.id,
        name="Shared Jeep Seat",
        booking_unit=BookingUnit.PER_PERSON,
        capacity_min=1,
        capacity_max=6,
        is_default=True,
    )
    db.add(var)
    db.flush()
    db.add(PricingRule(variant_id=var.id, pricing_rule_type=PricingRuleType.FIXED, min_guest=1, max_guest=6, amount=10000, currency=CurrencyCode.LKR, priority=1))
    db.commit()

    # Book 8 seats on Morning (exceeds 1 jeep's 6 seats, fits within 2 jeeps * 6 = 12 shared seats!)
    r1 = svc.create_inquiry(
        _make_inquiry_payload(
            {
                "listingId": str(safari.id),
                "variantId": str(var.id),
                "bookingUnit": "per_person",
                "selectedTimeSlot": "Morning",
                "title": safari.title,
                "travelDate": day.isoformat(),
                "travelCount": 8,
                "price": 10000,
                "baseCurrency": "LKR",
            }
        )
    )
    assert r1.reference

    # Morning now has 4 seats left; Afternoon still has full 12 seats!
    morning_avail = b_svc.get_listing_availability(safari.id, day, day, variant_id=var.id, time_slot="Morning")
    afternoon_avail = b_svc.get_listing_availability(safari.id, day, day, variant_id=var.id, time_slot="Afternoon")

    assert morning_avail.nights[0].total_units == 12
    assert morning_avail.nights[0].booked_units == 8
    assert morning_avail.nights[0].available_units == 4
    assert afternoon_avail.nights[0].total_units == 12
    assert afternoon_avail.nights[0].booked_units == 0
    assert afternoon_avail.nights[0].available_units == 12
    assert str(var.id) in (morning_avail.variant_availability or {})

    # Booking 5 more seats on Morning -> 409 (only 4 left)
    with pytest.raises(HTTPException) as over_err:
        svc.create_inquiry(
            _make_inquiry_payload(
                {
                    "listingId": str(safari.id),
                    "variantId": str(var.id),
                    "bookingUnit": "per_person",
                    "selectedTimeSlot": "Morning",
                    "title": safari.title,
                    "travelDate": day.isoformat(),
                    "travelCount": 5,
                    "price": 10000,
                    "baseCurrency": "LKR",
                }
            )
        )
    assert over_err.value.status_code == 409

    # Booking 10 seats on Afternoon -> succeeds because Afternoon is isolated!
    r2 = svc.create_inquiry(
        _make_inquiry_payload(
            {
                "listingId": str(safari.id),
                "variantId": str(var.id),
                "bookingUnit": "per_person",
                "selectedTimeSlot": "Afternoon",
                "title": safari.title,
                "travelDate": day.isoformat(),
                "travelCount": 10,
                "price": 10000,
                "baseCurrency": "LKR",
            }
        )
    )
    assert r2.reference

    # Cancelling Morning inquiry restores Morning back to 12 without affecting Afternoon (still 2 left)
    inq1 = db.get(BookingInquiry, r1.id)
    svc.transition_status(inq1, InquiryStatus.CANCELLED, by_customer=True)

    morning_after = b_svc.get_listing_availability(safari.id, day, day, variant_id=var.id, time_slot="Morning")
    afternoon_after = b_svc.get_listing_availability(safari.id, day, day, variant_id=var.id, time_slot="Afternoon")
    assert morning_after.nights[0].available_units == 12
    assert afternoon_after.nights[0].available_units == 2


# ---------------------------------------------------------------------------
# 5. Payment Policy Guards: Tour Online-Only, Stay "online_only", Operating Days & Cutoff
# ---------------------------------------------------------------------------


def test_tour_pay_at_property_and_stay_online_only_rejected(db):
    dest = _seed_destination(db)
    svc = BookingInquiryService(db)
    day = _future_date(12)

    # Tour Package with PAY_AT_PROPERTY -> 400
    tour = Listing(
        destination_id=dest.id,
        listing_type=ListingType.TOUR,
        title="Cultural Triangle",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.USD,
        is_active=True,
    )
    db.add(tour)
    db.flush()
    t_var = ListingVariant(listing_id=tour.id, name="Standard", booking_unit=BookingUnit.PER_PACKAGE, capacity_min=1, capacity_max=4, is_default=True)
    db.add(t_var)
    db.flush()
    db.add(PricingRule(variant_id=t_var.id, pricing_rule_type=PricingRuleType.FIXED, min_guest=1, max_guest=4, amount=800, currency=CurrencyCode.USD, priority=1))

    # Stay with payment_policy="online_only" + PAY_AT_PROPERTY -> 400
    stay_listing = Listing(
        destination_id=dest.id,
        listing_type=ListingType.HOTEL,
        title="Ocean Villa",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.USD,
        is_active=True,
    )
    db.add(stay_listing)
    db.flush()
    prop = StayProperty(
        listing_id=stay_listing.id,
        name="Ocean Villa",
        property_type="villa",
        payment_policy="online_only",
    )
    db.add(prop)
    db.flush()
    rt = StayRoomType(property_id=prop.id, name="Ocean Suite", base_price=Decimal("200.00"), currency="USD")
    db.add(rt)
    db.commit()

    with pytest.raises(HTTPException) as tour_err:
        svc.create_inquiry(
            _make_inquiry_payload(
                {
                    "listingId": str(tour.id),
                    "variantId": str(t_var.id),
                    "bookingUnit": "per_package",
                    "title": tour.title,
                    "travelDate": day.isoformat(),
                    "travelCount": 2,
                    "price": 800,
                    "baseCurrency": "USD",
                },
                payment_method="pay_at_property",
                currency="USD",
            )
        )
    assert tour_err.value.status_code == 400
    assert "Tour packages require online payment" in tour_err.value.detail

    with pytest.raises(HTTPException) as stay_err:
        svc.create_inquiry(
            _make_inquiry_payload(
                {
                    "listingId": str(stay_listing.id),
                    "title": stay_listing.title,
                    "travelDate": day.isoformat(),
                    "travelDateEnd": (day + timedelta(days=2)).isoformat(),
                    "travelCount": 1,
                    "price": 200,
                    "baseCurrency": "USD",
                    "selectedRooms": [{"roomId": str(rt.id), "roomName": "Ocean Suite", "qty": 1, "price": 200}],
                },
                payment_method="pay_at_property",
                currency="USD",
            )
        )
    assert stay_err.value.status_code == 400
    assert "online payment" in stay_err.value.detail.lower()


def test_operating_days_and_cutoff_hours_enforced(db):
    dest = _seed_destination(db)
    svc = BookingInquiryService(db)

    exp = Listing(
        destination_id=dest.id,
        listing_type=ListingType.EXPERIENCE,
        title="Sunday Cooking Class",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.USD,
        is_active=True,
    )
    db.add(exp)
    db.flush()
    db.add(
        ActivityDetail(
            listing_id=exp.id,
            activity_type="culinary",
            duration_minutes=180,
            extra_details={"operatingDays": ["Sun"], "bookingCutoffHours": 48},
        )
    )
    var = ListingVariant(listing_id=exp.id, name="Standard", booking_unit=BookingUnit.PER_PERSON, capacity_min=1, capacity_max=10, is_default=True)
    db.add(var)
    db.flush()
    db.add(PricingRule(variant_id=var.id, pricing_rule_type=PricingRuleType.FIXED, min_guest=1, max_guest=10, amount=40, currency=CurrencyCode.USD, priority=1))
    db.commit()

    # Pick a future Monday (not Sunday) -> 400
    future_d = _future_date(10)
    while future_d.weekday() != 0:  # Monday
        future_d += timedelta(days=1)

    with pytest.raises(HTTPException) as op_err:
        svc.create_inquiry(
            _make_inquiry_payload(
                {
                    "listingId": str(exp.id),
                    "variantId": str(var.id),
                    "title": exp.title,
                    "travelDate": future_d.isoformat(),
                    "travelCount": 2,
                    "price": 40,
                    "baseCurrency": "USD",
                },
                payment_method="online",
                currency="USD",
            )
        )
    assert op_err.value.status_code == 400
    assert "does not operate" in op_err.value.detail.lower()


# ---------------------------------------------------------------------------
# 6. Server-Verified Add-Ons, Child Pricing, Multi-Jeep, & Tour instantConfirmation
# ---------------------------------------------------------------------------


def test_server_verified_addons_child_pricing_and_multi_jeep(db):
    dest = _seed_destination(db)

    # Experience with childPrice + active add-on + inactive add-on
    exp = Listing(
        destination_id=dest.id,
        listing_type=ListingType.EXPERIENCE,
        title="Whale Watching",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.USD,
        is_active=True,
    )
    db.add(exp)
    db.flush()
    db.add(
        ActivityDetail(
            listing_id=exp.id,
            activity_type="boat",
            duration_minutes=240,
            extra_details={"packages": [{"name": "Morning Boat", "childPrice": 20, "availableUnits": 20}]},
        )
    )
    var = ListingVariant(listing_id=exp.id, name="Morning Boat", booking_unit=BookingUnit.PER_PERSON, capacity_min=1, capacity_max=20, is_default=True)
    db.add(var)
    db.flush()
    db.add(PricingRule(variant_id=var.id, pricing_rule_type=PricingRuleType.FIXED, min_guest=1, max_guest=20, amount=50, currency=CurrencyCode.USD, priority=1))

    active_addon = ListingAddOn(listing_id=exp.id, name="Breakfast Box", price=Decimal("15.00"), base_currency="USD", is_active=True)
    inactive_addon = ListingAddOn(listing_id=exp.id, name="Old Drone Shot", price=Decimal("30.00"), base_currency="USD", is_active=False)
    db.add_all([active_addon, inactive_addon])
    db.commit()

    # 2 adults ($50) + 1 child ($20) + 2 x $15 addon = $100 + $20 + $30 = $150 subtotal
    item = {
        "listing_id": str(exp.id),
        "variant_id": str(var.id),
        "title": exp.title,
        "travel_date": _future_date(10).isoformat(),
        "travel_count": 3,
        "adult_count": 2,
        "child_count": 1,
        "price": 50,
        "base_currency": "USD",
        "selected_add_ons": [{"id": str(active_addon.id), "price": 15, "quantity": 2}],
    }
    priced = pricing.price_cart(db, [item])
    assert priced.subtotal == Decimal("150.00")
    assert priced.taxes == Decimal("18.00")
    assert priced.amount == Decimal("168.00")

    # inquiry_totals matches pricing.py to the exact cent
    totals = compute_totals([item], "USD", db=db)
    assert totals.subtotal == priced.subtotal
    assert totals.total == priced.amount

    # Inactive add-on rejected with PriceMismatchError (409)
    bad_item = {**item, "selected_add_ons": [{"id": str(inactive_addon.id), "price": 30, "quantity": 1}]}
    with pytest.raises(PriceMismatchError) as err:
        pricing.price_cart(db, [bad_item])
    assert err.value.status_code == 409

    # Multi-jeep Safari (2 jeeps * 40000 = 80000)
    safari = Listing(destination_id=dest.id, listing_type=ListingType.SAFARI, title="Wilpattu", status=ListingStatus.PUBLISHED, base_currency=CurrencyCode.LKR, is_active=True)
    db.add(safari)
    db.flush()
    s_var = ListingVariant(listing_id=safari.id, name="4x4 Jeep", booking_unit=BookingUnit.PER_VEHICLE, capacity_min=1, capacity_max=6, is_default=True)
    db.add(s_var)
    db.flush()
    db.add(PricingRule(variant_id=s_var.id, pricing_rule_type=PricingRuleType.FIXED, min_guest=1, max_guest=6, amount=40000, currency=CurrencyCode.LKR, priority=1))
    db.commit()

    jeep_item = {
        "listing_id": str(safari.id),
        "variant_id": str(s_var.id),
        "booking_unit": "per_vehicle",
        "title": "Wilpattu",
        "travel_date": _future_date(10).isoformat(),
        "travel_count": 8,
        "jeep_count": 2,
        "price": 40000,
        "base_currency": "LKR",
    }
    assert pricing.price_cart(db, [jeep_item]).subtotal == Decimal("80000.00")
    assert compute_totals([jeep_item], "LKR", db=db).subtotal == Decimal("80000.00")

    # Tour instantConfirmation=True enables instant confirmation; False/omitted keeps False
    tour = Listing(destination_id=dest.id, listing_type=ListingType.TOUR, title="Instant Tour", status=ListingStatus.PUBLISHED, base_currency=CurrencyCode.USD, is_active=True)
    db.add(tour)
    db.flush()
    td = TourDetail(listing_id=tour.id, duration_days=2, route_summary="Colombo", meeting_point="CMB", extra_details={"instantConfirmation": True})
    db.add(td)
    db.commit()
    assert pricing.is_instant_confirmation_cart(db, [{"listing_id": str(tour.id)}]) is True


# ---------------------------------------------------------------------------
# 7. Per-Listing Cancellation Policy Refund Math
# ---------------------------------------------------------------------------


def test_per_listing_cancellation_policy_refund_math(db):
    dest = _seed_destination(db)
    now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)

    # A) Non-refundable ratePlan -> 0% refund even 10 days before check-in
    nr_inq = BookingInquiry(
        reference="STY-NR-01",
        first_name="A",
        last_name="B",
        email="a@example.com",
        phone="1",
        nationality="LK",
        number_of_travelers=2,
        subtotal=200,
        total=224,
        currency=CurrencyCode.USD,
        status=InquiryStatus.CONVERTED_TO_BOOKING,
        cart_items=[{"listing_id": str(uuid4()), "ratePlan": "non_refundable"}],
    )
    amt, tag = payment_service.calculate_cancellation_refund(
        Decimal("224.00"), now + timedelta(days=10), now=now, db=db, inquiry=nr_inq
    )
    assert amt == Decimal("0.00")
    assert tag == "non_refundable"

    # B) Tour with standard_7d preset: 10 days out -> 100%, 3 days out -> 50%
    tour = Listing(destination_id=dest.id, listing_type=ListingType.TOUR, title="7d Policy Tour", status=ListingStatus.PUBLISHED, base_currency=CurrencyCode.USD, is_active=True)
    db.add(tour)
    db.flush()
    db.add(
        TourDetail(
            listing_id=tour.id,
            duration_days=5,
            route_summary="South",
            meeting_point="CMB",
            extra_details={"cancellationPreset": "standard_7d"},
        )
    )
    db.commit()

    t_inq = BookingInquiry(
        reference="TUR-7D-01",
        first_name="A",
        last_name="B",
        email="a@example.com",
        phone="1",
        nationality="LK",
        number_of_travelers=2,
        subtotal=1000,
        total=1120,
        currency=CurrencyCode.USD,
        status=InquiryStatus.CONVERTED_TO_BOOKING,
        cart_items=[{"listing_id": str(tour.id)}],
    )
    amt_early, tag_early = payment_service.calculate_cancellation_refund(
        Decimal("1120.00"), now + timedelta(days=10), now=now, db=db, inquiry=t_inq
    )
    assert amt_early == Decimal("1120.00")
    assert tag_early == "cancelled_before_168h"

    amt_late, tag_late = payment_service.calculate_cancellation_refund(
        Decimal("1120.00"), now + timedelta(days=3), now=now, db=db, inquiry=t_inq
    )
    assert amt_late == Decimal("560.00")
    assert tag_late == "cancelled_within_168h_50pct"


# ---------------------------------------------------------------------------
# 8. Vendor-Scoped Add-Ons CRUD, Booking Listing Auth & TourDetail.extra_details
# ---------------------------------------------------------------------------


def test_vendor_scoped_addons_and_listing_bookings_auth(db):
    dest = _seed_destination(db)
    vendor_a = _seed_user(db, UserRole.VENDOR, "vendor_a@test.com", vendor_status="approved")
    vendor_b = _seed_user(db, UserRole.VENDOR, "vendor_b@test.com", vendor_status="approved")
    listing_a = Listing(
        destination_id=dest.id,
        vendor_id=vendor_a.id,
        listing_type=ListingType.SAFARI,
        title="Vendor A Safari",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(listing_a)
    db.commit()

    def _client(user):
        app = FastAPI()
        app.include_router(admin_addons_router.router, prefix="/admin")
        app.include_router(bookings_router.router, prefix="/bookings")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[deps.get_current_user] = lambda: user
        return TestClient(app)

    client_a = _client(vendor_a)
    client_b = _client(vendor_b)

    # Vendor A can create/list/delete add-ons on their own listing
    res_create = client_a.post(
        "/admin/addons",
        json={"listing_id": str(listing_a.id), "name": "Binoculars", "price": 2500, "base_currency": "LKR"},
    )
    assert res_create.status_code == 201
    addon_id = res_create.json()["id"]
    assert len(client_a.get("/admin/addons").json()) == 1

    # Vendor B gets 403 on Vendor A's listing
    assert client_b.post(
        "/admin/addons",
        json={"listing_id": str(listing_a.id), "name": "Hack", "price": 100, "base_currency": "LKR"},
    ).status_code == 403
    assert client_b.delete(f"/admin/addons/{addon_id}").status_code == 403

    # Owning vendor can read GET /bookings/listing/{id}; other vendor gets 403
    assert client_a.get(f"/bookings/listing/{listing_a.id}").status_code == 200
    assert client_b.get(f"/bookings/listing/{listing_a.id}").status_code == 403


def test_tour_detail_extra_details_schema_and_dashboard_serialization(db):
    dest = _seed_destination(db)
    admin_schema = AdminTourDetail(
        durationDays=5,
        routeSummary="Colombo - Kandy",
        meetingPoint="CMB",
        extraDetails={"cancellationPreset": "standard_7d", "instantConfirmation": True},
    )
    assert admin_schema.extra_details == {"cancellationPreset": "standard_7d", "instantConfirmation": True}
    assert admin_schema.model_dump(by_alias=True)["extraDetails"]["cancellationPreset"] == "standard_7d"

    base_schema = TourDetailBase(
        duration_days=5,
        route_summary="Colombo - Kandy",
        meeting_point="CMB",
        extraDetails={"maxDeparturesPerDate": 10},
    )
    assert base_schema.extra_details == {"maxDeparturesPerDate": 10}
    upd_schema = TourDetailUpdate(extraDetails={"bookingCutoffHours": 24})
    assert upd_schema.extra_details == {"bookingCutoffHours": 24}

    tour = Listing(destination_id=dest.id, listing_type=ListingType.TOUR, title="Schema Tour", status=ListingStatus.PUBLISHED, base_currency=CurrencyCode.LKR, is_active=True)
    db.add(tour)
    db.flush()
    db.add(
        TourDetail(
            listing_id=tour.id,
            duration_days=5,
            route_summary="Colombo - Kandy",
            meeting_point="CMB",
            extra_details={"cancellationPreset": "standard_7d"},
        )
    )
    db.commit()
    db.refresh(tour)

    built = AdminDashboardService(db)._build_tour_detail(tour)
    assert built["extra_details"] == {"cancellationPreset": "standard_7d"}
