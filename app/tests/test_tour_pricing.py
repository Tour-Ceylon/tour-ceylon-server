"""Unit & integration tests for Tour Package LKR Pax-Tier + Room-Sharing Pricing Engine."""
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker


@compiles(PGUUID, "sqlite")
def _compile_uuid_sqlite(_type, _compiler, **_kw):
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type, _compiler, **_kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
def _compile_array_sqlite(_type, _compiler, **_kw):
    return "JSON"


import app.models  # noqa: F401
from app.models.base import Base
from app.models.destination import Destination
from app.models.enum import CurrencyCode, ListingStatus, ListingType, UserRole
from app.models.listing import Listing
from app.models.tourDetail import TourDetail
from app.models.user import User
from app.payments.errors import PaymentError
from app.payments.pricing import price_cart
from app.services.tour_pricing_engine import (
    calculate_tour_package_price,
    suggest_default_tour_rooms,
    validate_tour_pricing_config,
)


SAMPLE_CONFIG = {
    "currency": "LKR",
    "baseOccupancy": 2,
    "hasAccommodation": True,
    "singleSupplement": 180800,
    "tripleReduction": 41600,
    "allowSingle": True,
    "allowDouble": True,
    "allowTriple": True,
    "maxOnlinePax": 55,
    "paxTiers": [
        {"id": "t1", "minPax": 1, "maxPax": 1, "pricePerPerson": 677000, "includesSingleRoom": True, "label": "Solo"},
        {"id": "t2", "minPax": 2, "maxPax": 2, "pricePerPerson": 360000, "includesSingleRoom": False, "label": "2 Pax Car"},
        {"id": "t3", "minPax": 3, "maxPax": 3, "pricePerPerson": 335000, "includesSingleRoom": False, "label": "3 Pax Van"},
        {"id": "t4", "minPax": 4, "maxPax": 6, "pricePerPerson": 308000, "includesSingleRoom": False, "label": "4-6 Pax Van"},
        {"id": "t5", "minPax": 7, "maxPax": 15, "pricePerPerson": 280000, "includesSingleRoom": False, "label": "Mini Coach"},
        {"id": "t6", "minPax": 16, "maxPax": None, "pricePerPerson": 245000, "includesSingleRoom": False, "label": "Large Coach"},
    ],
}


def test_solo_couple_separate_and_triple_room_math():
    # 1. Solo traveler: 1-pax row already includes Single room -> NO double-charging singleSupplement!
    solo = calculate_tour_package_price(SAMPLE_CONFIG, pax=1, rooms={"single": 1, "double": 0, "triple": 0})
    assert solo.subtotal == Decimal("677000.00")
    assert solo.single_supplement_total == Decimal("0.00")
    assert solo.taxes == Decimal("81240.00")
    assert solo.grand_total == Decimal("758240.00")

    # 2. Couple sharing 1 Double room -> base only (0 supplement)
    couple = calculate_tour_package_price(SAMPLE_CONFIG, pax=2, rooms={"single": 0, "double": 1, "triple": 0})
    assert couple.subtotal == Decimal("720000.00")
    assert couple.grand_total == Decimal("806400.00")

    # 3. 2 Friends wanting 2 separate Single rooms -> +2 x Single Supplement
    two_singles = calculate_tour_package_price(SAMPLE_CONFIG, pax=2, rooms={"single": 2, "double": 0, "triple": 0})
    assert two_singles.single_supplement_total == Decimal("361600.00")
    assert two_singles.subtotal == Decimal("1081600.00")
    assert two_singles.grand_total == Decimal("1211392.00")

    # 4. 3 Friends sharing 1 Triple room -> -3 x Triple Reduction
    triple = calculate_tour_package_price(SAMPLE_CONFIG, pax=3, rooms={"single": 0, "double": 0, "triple": 1})
    assert triple.triple_reduction_total == Decimal("124800.00")
    assert triple.subtotal == Decimal("880200.00")
    assert triple.grand_total == Decimal("985824.00")

    # 5. 3 Guests (Couple + 1 Solo) -> 1 Double + 1 Single -> +1 x Single Supplement
    split3 = calculate_tour_package_price(SAMPLE_CONFIG, pax=3, rooms={"single": 1, "double": 1, "triple": 0})
    assert split3.single_supplement_total == Decimal("180800.00")
    assert split3.subtotal == Decimal("1185800.00")
    assert split3.grand_total == Decimal("1328096.00")

    # 6. Arbitrary complex mix: 7 Pax in 2 Triple + 1 Single
    mix7 = calculate_tour_package_price(SAMPLE_CONFIG, pax=7, rooms={"single": 1, "double": 0, "triple": 2})
    # Base = 7 * 280,000 = 1,960,000; + 180,800 - 6 * 41,600 (249,600) = 1,891,200
    assert mix7.subtotal == Decimal("1891200.00")

    # 7. Open-ended top tier (16+ pax) works for 30 pax
    group30 = calculate_tour_package_price(SAMPLE_CONFIG, pax=30, rooms={"single": 0, "double": 15, "triple": 0})
    assert group30.subtotal == Decimal("7350000.00")


def test_day_tour_without_accommodation_and_validation_guards():
    day_tour_cfg = {
        "currency": "LKR",
        "hasAccommodation": False,
        "paxTiers": [
            {"id": "d1", "minPax": 1, "maxPax": 2, "pricePerPerson": 25000, "includesSingleRoom": False},
            {"id": "d2", "minPax": 3, "maxPax": None, "pricePerPerson": 18000, "includesSingleRoom": False},
        ],
    }
    res = calculate_tour_package_price(day_tour_cfg, pax=5, rooms={"single": 0, "double": 0, "triple": 0})
    assert res.subtotal == Decimal("90000.00")

    # Overlapping brackets rejected
    with pytest.raises(ValueError, match="overlap"):
        validate_tour_pricing_config(
            {
                "currency": "LKR",
                "paxTiers": [
                    {"minPax": 1, "maxPax": 3, "pricePerPerson": 50000},
                    {"minPax": 3, "maxPax": 5, "pricePerPerson": 40000},
                ],
            }
        )

    # Mismatched bed count rejected
    with pytest.raises(ValueError, match="Room capacity"):
        calculate_tour_package_price(SAMPLE_CONFIG, pax=3, rooms={"single": 0, "double": 1, "triple": 0})

    # Exceeding maxOnlinePax rejected
    with pytest.raises(ValueError, match="custom quote"):
        calculate_tour_package_price(SAMPLE_CONFIG, pax=60, rooms={"single": 0, "double": 30, "triple": 0})

    # Smart default room suggestions always sum to pax
    for pax in (1, 2, 3, 4, 5, 7, 9, 11, 15, 22):
        sug = suggest_default_tour_rooms(pax, SAMPLE_CONFIG)
        assert sug["single"] + sug["double"] * 2 + sug["triple"] * 3 == pax


def test_server_checkout_price_cart_verifies_tour_pricing_config():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            User.__table__,
            Destination.__table__,
            Listing.__table__,
            TourDetail.__table__,
            Base.metadata.tables["listing_variants"],
            Base.metadata.tables["pricing_rules"],
        ],
    )
    db = sessionmaker(bind=engine)()
    try:
        listing = Listing(
            id=uuid.uuid4(),
            destination_id=uuid.uuid4(),
            title="12-Day Island Explorer",
            slug="12-day-island-explorer",
            listing_type=ListingType.TOUR,
            status=ListingStatus.PUBLISHED,
            base_currency=CurrencyCode.LKR,
            is_active=True,
        )
        detail = TourDetail(
            id=uuid.uuid4(),
            listing_id=listing.id,
            duration_days=12,
            route_summary="Colombo • Jaffna • Kandy • Ella • Yala",
            meeting_point="CMB Airport",
            pricing_config=SAMPLE_CONFIG,
        )
        db.add_all([listing, detail])
        db.commit()

        # Valid 3 Pax (1 Double + 1 Single) -> subtotal 1,185,800 + 12% = 1,328,096
        priced = price_cart(
            db,
            [
                {
                    "listingId": str(listing.id),
                    "title": listing.title,
                    "travelDate": "2026-12-20",
                    "travelCount": 3,
                    "price": 1185800,
                    "baseCurrency": "LKR",
                    "bookingUnit": "per_package",
                    "roomAllocation": {"single": 1, "double": 1, "triple": 0},
                }
            ],
        )
        assert priced.subtotal == Decimal("1185800.00")
        assert priced.taxes == Decimal("142296.00")
        assert priced.amount == Decimal("1328096.00")

        # Tampered client price is rejected with 409
        with pytest.raises(PaymentError) as exc:
            price_cart(
                db,
                [
                    {
                        "listingId": str(listing.id),
                        "title": listing.title,
                        "travelDate": "2026-12-20",
                        "travelCount": 3,
                        "price": 500000,
                        "baseCurrency": "LKR",
                        "bookingUnit": "per_package",
                        "roomAllocation": {"single": 1, "double": 1, "triple": 0},
                    }
                ],
            )
        assert exc.value.status_code == 409
    finally:
        db.close()


def test_hotel_star_tiers_3_4_5_calculation_and_checkout():
    cfg_345 = {
        "currency": "LKR",
        "hasAccommodation": True,
        "allowSingle": True,
        "allowDouble": True,
        "allowTriple": True,
        "maxOnlinePax": 24,
        "hotelTiers": [
            {
                "id": "3_star",
                "stars": 3,
                "name": "3★ Standard",
                "enabled": True,
                "singleSupplement": 52000,
                "tripleReduction": 14000,
                "paxTiers": [
                    {"id": "3-1", "minPax": 1, "maxPax": 1, "pricePerPerson": 215000, "includesSingleRoom": True},
                    {"id": "3-2", "minPax": 2, "maxPax": 4, "pricePerPerson": 128000, "includesSingleRoom": False},
                ],
            },
            {
                "id": "5_star",
                "stars": 5,
                "name": "5★ Luxury",
                "enabled": True,
                "singleSupplement": 125000,
                "tripleReduction": 30000,
                "paxTiers": [
                    {"id": "5-1", "minPax": 1, "maxPax": 1, "pricePerPerson": 395000, "includesSingleRoom": True},
                    {"id": "5-2", "minPax": 2, "maxPax": 4, "pricePerPerson": 238000, "includesSingleRoom": False},
                ],
            },
        ],
    }

    # 3★ Couple sharing 1 Double -> 2 * 128,000 = 256,000
    r3 = calculate_tour_package_price(cfg_345, pax=2, rooms={"single": 0, "double": 1, "triple": 0}, hotel_tier_id="3_star")
    assert r3.hotel_tier_stars == 3
    assert r3.subtotal == Decimal("256000.00")

    # 5★ 2 Friends in 2 Single rooms -> 2 * 238,000 + 2 * 125,000 = 726,000
    r5 = calculate_tour_package_price(cfg_345, pax=2, rooms={"single": 2, "double": 0, "triple": 0}, hotel_tier_id="5_star")
    assert r5.hotel_tier_stars == 5
    assert r5.single_supplement_total == Decimal("250000.00")
    assert r5.subtotal == Decimal("726000.00")

    # 5★ 3 Guests in 1 Triple -> 3 * 238,000 - 3 * 30,000 = 624,000
    r5_tpl = calculate_tour_package_price(cfg_345, pax=3, rooms={"single": 0, "double": 0, "triple": 1}, hotel_tier_id="5_star")
    assert r5_tpl.triple_reduction_total == Decimal("90000.00")
    assert r5_tpl.subtotal == Decimal("624000.00")

    # Unavailable 4★ tier is rejected
    with pytest.raises(ValueError, match="not available"):
        calculate_tour_package_price(cfg_345, pax=2, rooms={"single": 0, "double": 1, "triple": 0}, hotel_tier_id="4_star")
