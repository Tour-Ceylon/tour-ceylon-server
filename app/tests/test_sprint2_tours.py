"""Sprint 2 — Tour Packages Backend verification tests."""
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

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
from app.api.v1 import listing as public_listing_router
from app.api.v1.admin import listings as admin_listings_router
from app.config.database import get_db
from app.core.cache import invalidate_listings_cache
from app.models.base import Base
from app.models.destination import Destination
from app.models.enum import (
    BookingUnit,
    CurrencyCode,
    DestinationType,
    ListingStatus,
    ListingType,
    PricingRuleType,
    UserRole,
)
from app.models.listing import Listing
from app.models.listingBlock import ListingBlock
from app.models.listingVariant import ListingVariant
from app.models.pricingRule import PricingRule
from app.models.tourDetail import TourDetail
from app.models.user import User
from app.payments.errors import PaymentError
from app.payments.pricing import price_cart
from app.schemas.booking_inquiry_schema import BookingInquiryCreate
from app.services.booking_inquiry_service import BookingInquiryService
from app.services.tour_pricing_engine import (
    calculate_tour_package_price,
    normalize_tour_pricing_config,
    resolve_active_hotel_tier,
    validate_tour_pricing_config,
)


@pytest.fixture
def db():
    invalidate_listings_cache()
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
        session.add(admin)
        session.commit()
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        invalidate_listings_cache()


def _seed_destination(db) -> Destination:
    dest = Destination(
        name="Kandy",
        destination_type=DestinationType.CITY,
        latitude=7.2906,
        longitude=80.6337,
    )
    db.add(dest)
    db.flush()
    return dest


def _get_admin(db) -> User:
    return db.query(User).filter(User.role == UserRole.ADMIN).first()


def _future_date(days: int = 15) -> date:
    return (datetime.now(timezone.utc) + timedelta(days=days)).date()


def _make_tour_api_client(db, admin_user: User) -> TestClient:
    app = FastAPI()
    app.include_router(admin_listings_router.router, prefix="/api/v1/admin")
    app.include_router(public_listing_router.router, prefix="/api/v1/listings")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[deps.get_current_user] = lambda: admin_user
    return TestClient(app)


def _sample_hotel_tiers_with_disabled() -> dict:
    return {
        "currency": "LKR",
        "hasAccommodation": True,
        "allowSingle": True,
        "allowDouble": True,
        "allowTriple": True,
        "maxOnlinePax": 20,
        "hotelTiers": [
            {
                "id": "3_star",
                "stars": 3,
                "name": "3★ Standard",
                "enabled": False,
                "singleSupplement": 52000,
                "tripleReduction": 14000,
                "paxTiers": [
                    {"id": "3-1", "minPax": 1, "maxPax": 1, "pricePerPerson": 215000, "includesSingleRoom": True},
                    {"id": "3-2", "minPax": 2, "maxPax": 4, "pricePerPerson": 128000, "includesSingleRoom": False},
                ],
            },
            {
                "id": "4_star",
                "stars": 4,
                "name": "4★ Comfort",
                "enabled": True,
                "singleSupplement": 85000,
                "tripleReduction": 22000,
                "paxTiers": [
                    {"id": "4-1", "minPax": 1, "maxPax": 1, "pricePerPerson": 300000, "includesSingleRoom": True},
                    {"id": "4-2", "minPax": 2, "maxPax": 6, "pricePerPerson": 180000, "includesSingleRoom": False},
                ],
            },
            {
                "id": "5_star",
                "stars": 5,
                "name": "5★ Luxury",
                "enabled": False,
                "singleSupplement": 125000,
                "tripleReduction": 30000,
                "paxTiers": [],
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1. Disabled Hotel Star Tiers Preserved, Ignored for Default, Rejected on Price
# ---------------------------------------------------------------------------


def test_disabled_hotel_tiers_preserved_and_excluded_from_pricing(db):
    raw_cfg = _sample_hotel_tiers_with_disabled()
    # Include stale 3_star top-level mirrors to verify re-sync to first enabled tier (4_star)
    raw_cfg["singleSupplement"] = 52000
    raw_cfg["tripleReduction"] = 14000
    raw_cfg["paxTiers"] = raw_cfg["hotelTiers"][0]["paxTiers"]

    normalized = validate_tour_pricing_config(raw_cfg)

    # All 3 tiers preserved, including disabled 3★ (with its saved rates) and disabled 5★ (empty paxTiers)
    assert len(normalized["hotelTiers"]) == 3
    by_id = {ht["id"]: ht for ht in normalized["hotelTiers"]}
    assert by_id["3_star"]["enabled"] is False
    assert len(by_id["3_star"]["paxTiers"]) == 2
    assert by_id["3_star"]["paxTiers"][1]["pricePerPerson"] == 128000.0
    assert by_id["3_star"]["singleSupplement"] == 52000.0
    assert by_id["4_star"]["enabled"] is True
    assert by_id["5_star"]["enabled"] is False
    assert by_id["5_star"]["paxTiers"] == []

    # Top-level mirrors sync from the first ENABLED hotel tier (4_star, NOT disabled 3_star)
    assert normalized["singleSupplement"] == 85000.0
    assert normalized["tripleReduction"] == 22000.0
    assert normalized["paxTiers"] == by_id["4_star"]["paxTiers"]

    # Default active tier ignores disabled 3_star and selects 4_star
    default_tier = resolve_active_hotel_tier(normalized, None)
    assert default_tier is not None
    assert default_tier["id"] == "4_star"

    default_price = calculate_tour_package_price(normalized, pax=2, rooms={"single": 0, "double": 1, "triple": 0})
    assert default_price.hotel_tier_id == "4_star"
    assert default_price.hotel_tier_stars == 4
    assert default_price.subtotal == Decimal("360000.00")

    # Explicitly requesting a disabled tier is rejected with ValueError
    with pytest.raises(ValueError, match="not available"):
        resolve_active_hotel_tier(normalized, "3_star")

    with pytest.raises(ValueError, match="not available"):
        calculate_tour_package_price(
            normalized, pax=2, rooms={"single": 0, "double": 1, "triple": 0}, hotel_tier_id="3_star"
        )

    with pytest.raises(ValueError, match="not available"):
        calculate_tour_package_price(
            normalized, pax=2, rooms={"single": 0, "double": 1, "triple": 0}, hotel_tier_id="5_star"
        )

    # Checkout price_cart also rejects disabled hotelTierId with 409
    dest = _seed_destination(db)
    listing = Listing(
        destination_id=dest.id,
        title="Hill Country Star Tour",
        slug="hill-country-star-tour",
        listing_type=ListingType.TOUR,
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(listing)
    db.flush()
    db.add(
        TourDetail(
            listing_id=listing.id,
            duration_days=5,
            route_summary="Colombo - Kandy - Ella",
            meeting_point="CMB Airport",
            pricing_config=normalized,
        )
    )
    db.commit()

    with pytest.raises(PaymentError) as exc:
        price_cart(
            db,
            [
                {
                    "listingId": str(listing.id),
                    "title": listing.title,
                    "travelDate": _future_date(20).isoformat(),
                    "travelCount": 2,
                    "price": 256000,
                    "baseCurrency": "LKR",
                    "bookingUnit": "per_package",
                    "hotelTierId": "3_star",
                    "roomAllocation": {"single": 0, "double": 1, "triple": 0},
                }
            ],
        )
    assert exc.value.status_code == 409


def test_validate_hotel_tiers_rules_on_disabled_and_enabled_tiers():
    # Disabled tier with overlapping/draft paxTiers does NOT block save
    cfg_disabled_overlap = _sample_hotel_tiers_with_disabled()
    cfg_disabled_overlap["hotelTiers"][0]["paxTiers"] = [
        {"id": "bad1", "minPax": 1, "maxPax": 3, "pricePerPerson": 200000},
        {"id": "bad2", "minPax": 2, "maxPax": 5, "pricePerPerson": 150000},
    ]
    res = validate_tour_pricing_config(cfg_disabled_overlap)
    assert len(res["hotelTiers"]) == 3

    # All hotel tiers disabled -> ValueError (at least 1 enabled tier required)
    cfg_all_disabled = _sample_hotel_tiers_with_disabled()
    for ht in cfg_all_disabled["hotelTiers"]:
        ht["enabled"] = False
    with pytest.raises(ValueError, match="At least one hotel star tier must be enabled"):
        validate_tour_pricing_config(cfg_all_disabled)

    # Enabled tier with empty paxTiers -> ValueError
    cfg_enabled_empty = _sample_hotel_tiers_with_disabled()
    cfg_enabled_empty["hotelTiers"][2]["enabled"] = True  # 5_star has paxTiers=[]
    with pytest.raises(ValueError, match="At least one valid pax pricing tier"):
        validate_tour_pricing_config(cfg_enabled_empty)

    # Enabled tier with overlapping paxTiers -> ValueError
    cfg_enabled_overlap = _sample_hotel_tiers_with_disabled()
    cfg_enabled_overlap["hotelTiers"][1]["paxTiers"] = [
        {"id": "o1", "minPax": 1, "maxPax": 3, "pricePerPerson": 200000},
        {"id": "o2", "minPax": 3, "maxPax": 5, "pricePerPerson": 180000},
    ]
    with pytest.raises(ValueError, match="overlap"):
        validate_tour_pricing_config(cfg_enabled_overlap)


# ---------------------------------------------------------------------------
# 2. TourDetail.extra_details & Disabled Hotel Tiers Round-Trip Persistence
# ---------------------------------------------------------------------------


def test_tour_detail_extra_details_and_disabled_tiers_round_trip(db):
    dest = _seed_destination(db)
    admin = _get_admin(db)
    client = _make_tour_api_client(db, admin)

    extra_details_initial = {
        "bookingCutoffHours": 48,
        "cancellationPreset": "standard_7d",
        "weatherPolicy": "Outdoor segments may be rescheduled during monsoon alerts.",
        "instantConfirmation": True,
        "maxDeparturesPerDate": 5,
    }
    pricing_cfg = _sample_hotel_tiers_with_disabled()

    create_payload = {
        "destinationId": str(dest.id),
        "title": "5-Day Heritage & Tea Trails",
        "description": "Guided tour across Kandy, Nuwara Eliya, and Ella.",
        "status": "published",
        "isActive": True,
        "variants": [
            {
                "name": "Standard Package",
                "bookingUnit": "per_package",
                "capacityMin": 1,
                "capacityMax": 12,
                "isDefault": True,
                "pricing": {"amount": 360000, "currency": "LKR", "priority": 1},
            }
        ],
        "tourDetail": {
            "durationDays": 5,
            "routeSummary": "Colombo • Kandy • Nuwara Eliya • Ella",
            "meetingPoint": "Bandaranaike International Airport",
            "pricingConfig": pricing_cfg,
            "extraDetails": extra_details_initial,
        },
    }

    post_resp = client.post("/api/v1/admin/listings/tour", json=create_payload)
    assert post_resp.status_code == 201, post_resp.text
    created = post_resp.json()
    listing_id = created["id"]

    # Verify DB row directly
    db_td = db.query(TourDetail).filter(TourDetail.listing_id == UUID(listing_id)).first()
    assert db_td is not None
    assert db_td.extra_details == extra_details_initial
    assert len(db_td.pricing_config["hotelTiers"]) == 3

    # Verify GET /api/v1/admin/listings/{id} returns extraDetails and disabled hotelTiers intact
    admin_get = client.get(f"/api/v1/admin/listings/{listing_id}")
    assert admin_get.status_code == 200, admin_get.text
    admin_tour = admin_get.json()["tourDetail"]
    assert admin_tour["extraDetails"] == extra_details_initial
    tiers_by_id = {ht["id"]: ht for ht in admin_tour["pricingConfig"]["hotelTiers"]}
    assert tiers_by_id["3_star"]["enabled"] is False
    assert tiers_by_id["3_star"]["paxTiers"][1]["pricePerPerson"] == 128000.0
    assert tiers_by_id["4_star"]["enabled"] is True
    assert tiers_by_id["5_star"]["enabled"] is False

    # Verify public GET /api/v1/listings/{id} returns extra_details intact (TourDetailResponse)
    public_get = client.get(f"/api/v1/listings/{listing_id}")
    assert public_get.status_code == 200, public_get.text
    public_tour = public_get.json()["tour_detail"]
    assert public_tour["extra_details"] == extra_details_initial

    # PATCH /api/v1/admin/listings/tour/{id} updating extraDetails and toggling 3_star back on
    extra_details_updated = {
        "bookingCutoffHours": 24,
        "cancellationPreset": "strict_14d",
        "weatherPolicy": "Full refund or reschedule for extreme weather.",
        "instantConfirmation": False,
        "maxDeparturesPerDate": 3,
    }
    updated_pricing = normalize_tour_pricing_config(admin_tour["pricingConfig"])
    for ht in updated_pricing["hotelTiers"]:
        if ht["id"] == "3_star":
            ht["enabled"] = True

    patch_resp = client.patch(
        f"/api/v1/admin/listings/tour/{listing_id}",
        json={
            "tourDetail": {
                "durationDays": 5,
                "routeSummary": "Colombo • Kandy • Nuwara Eliya • Ella",
                "meetingPoint": "Bandaranaike International Airport",
                "pricingConfig": updated_pricing,
                "extraDetails": extra_details_updated,
            }
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text

    # Re-verify BOTH admin and public GET after PATCH
    admin_after = client.get(f"/api/v1/admin/listings/{listing_id}")
    assert admin_after.status_code == 200
    assert admin_after.json()["tourDetail"]["extraDetails"] == extra_details_updated
    rehydrated_3 = next(
        ht for ht in admin_after.json()["tourDetail"]["pricingConfig"]["hotelTiers"] if ht["id"] == "3_star"
    )
    assert rehydrated_3["enabled"] is True
    assert rehydrated_3["paxTiers"][1]["pricePerPerson"] == 128000.0

    public_after = client.get(f"/api/v1/listings/{listing_id}")
    assert public_after.status_code == 200
    assert public_after.json()["tour_detail"]["extra_details"] == extra_details_updated


# ---------------------------------------------------------------------------
# 3. Tour Pay-at-Property Rejected (400) & 5-Day Tour Full-Duration Block (409)
# ---------------------------------------------------------------------------


def test_tour_pay_at_property_rejected_and_5day_full_duration_block_enforced(db):
    dest = _seed_destination(db)
    svc = BookingInquiryService(db)
    start_day = _future_date(25)

    tour = Listing(
        destination_id=dest.id,
        listing_type=ListingType.TOUR,
        title="5-Day Classic Ceylon",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(tour)
    db.flush()
    db.add(
        TourDetail(
            listing_id=tour.id,
            duration_days=5,
            route_summary="Colombo • Sigiriya • Kandy • Ella • Galle",
            meeting_point="CMB Airport",
        )
    )
    var = ListingVariant(
        listing_id=tour.id,
        name="Standard 5-Day Package",
        booking_unit=BookingUnit.PER_PACKAGE,
        capacity_min=1,
        capacity_max=10,
        is_default=True,
    )
    db.add(var)
    db.flush()
    db.add(
        PricingRule(
            variant_id=var.id,
            pricing_rule_type=PricingRuleType.FIXED,
            min_guest=1,
            max_guest=10,
            amount=450000,
            currency=CurrencyCode.LKR,
            priority=1,
        )
    )
    # Block Day 3 of the 5-day tour (start_day + 2 days)
    day_3 = start_day + timedelta(days=2)
    db.add(
        ListingBlock(
            listing_id=tour.id,
            start_date=day_3,
            end_date=day_3,
            reason="Vesak Poya Holiday",
        )
    )
    db.commit()

    def _make_payload(travel_date: date, payment_method: str) -> BookingInquiryCreate:
        return BookingInquiryCreate(
            firstName="Kasun",
            lastName="Perera",
            email="kasun@example.com",
            phone="+94771234567",
            nationality="Sri Lankan",
            numberOfTravelers=2,
            paymentMethod=payment_method,
            cartItems=[
                {
                    "listingId": str(tour.id),
                    "variantId": str(var.id),
                    "bookingUnit": "per_package",
                    "title": tour.title,
                    "travelDate": travel_date.isoformat(),
                    "travelCount": 2,
                    "price": 450000,
                    "baseCurrency": "LKR",
                }
            ],
            subtotal=Decimal("0"),
            total=Decimal("0"),
            currency="LKR",
        )

    # A) Tour Package Pay-at-Property -> 400
    with pytest.raises(HTTPException) as pap_err:
        svc.create_inquiry(_make_payload(start_day + timedelta(days=10), payment_method="pay_at_property"))
    assert pap_err.value.status_code == 400
    assert "online payment" in pap_err.value.detail.lower()

    # B) Online booking starting on start_day covers [start_day .. start_day + 4], hitting blocked Day 3 -> 409
    with pytest.raises(HTTPException) as block_err:
        svc.create_inquiry(_make_payload(start_day, payment_method="online"))
    assert block_err.value.status_code == 409
    assert "blocked" in block_err.value.detail.lower()

    # C) Online booking starting after the blocked date -> succeeds!
    ok_resp = svc.create_inquiry(_make_payload(start_day + timedelta(days=10), payment_method="online"))
    assert ok_resp.reference
