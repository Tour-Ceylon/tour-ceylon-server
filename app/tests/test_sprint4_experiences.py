"""Sprint 4 verification tests: Experiences, Child Pricing, Selectable Add-Ons & Vendor Scoping."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import ARRAY as SAARRAY, create_engine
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
@compiles(SAARRAY, "sqlite")
def _compile_array_sqlite(_type, _compiler, **_kw):
    return "JSON"


from app.api.v1.admin import addons as admin_addons_api
from app.models.activityDetail import ActivityDetail
from app.models.base import Base
from app.models.destination import Destination
from app.models.enum import BookingUnit, CurrencyCode, ListingStatus, ListingType, PricingRuleType, UserRole
from app.models.listing import Listing
from app.models.listingAddOn import ListingAddOn
from app.models.listingVariant import ListingVariant
from app.models.pricingRule import PricingRule
from app.models.stay import StayProperty
from app.models.user import User
from app.payments import pricing
from app.payments.errors import PaymentError
from app.schemas.addon_schema import AddOnCreate


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(
        bind=engine,
        tables=[
            User.__table__,
            Destination.__table__,
            Listing.__table__,
            ActivityDetail.__table__,
            ListingVariant.__table__,
            PricingRule.__table__,
            ListingAddOn.__table__,
            StayProperty.__table__,
        ],
    )
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


def _seed_experience(db):
    v1 = User(
        id=uuid.uuid4(),
        email="exp-vendor@example.com",
        full_name="Ella Surf School",
        role=UserRole.VENDOR,
        vendor_status="approved",
    )
    v2 = User(
        id=uuid.uuid4(),
        email="other-vendor@example.com",
        full_name="Other Host",
        role=UserRole.VENDOR,
        vendor_status="approved",
    )
    db.add_all([v1, v2])
    db.flush()

    listing = Listing(
        id=uuid.uuid4(),
        destination_id=uuid.uuid4(),
        vendor_id=v1.id,
        title="Weligama Morning Surf Lesson",
        slug=f"surf-{uuid.uuid4().hex[:6]}",
        listing_type=ListingType.ACTIVITY,
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(listing)
    db.flush()

    detail = ActivityDetail(
        listing_id=listing.id,
        activity_type="water_sports",
        duration_minutes=120,
        group_size_min=1,
        group_size_max=8,
        extra_details={
            "packages": [
                {
                    "name": "Beginner Group Lesson",
                    "price": 12000,
                    "childPrice": 6000,
                    "timeSlots": ["07:00 AM", "03:00 PM"],
                }
            ],
            "operatingDays": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
            "bookingCutoffHours": 12,
            "paymentPolicy": "full_online_payment",
        },
    )
    variant = ListingVariant(
        id=uuid.uuid4(),
        listing_id=listing.id,
        name="Beginner Group Lesson",
        booking_unit=BookingUnit.PER_PERSON,
        capacity_min=1,
        capacity_max=8,
        is_default=True,
    )
    db.add(variant)
    db.flush()
    rule = PricingRule(
        id=uuid.uuid4(),
        variant_id=variant.id,
        pricing_rule_type=PricingRuleType.PER_PERSON,
        min_guest=1,
        max_guest=8,
        amount=12000.0,
        currency=CurrencyCode.LKR,
        priority=1,
    )
    addon_gopro = ListingAddOn(
        id=uuid.uuid4(),
        listing_id=listing.id,
        name="GoPro Video Package",
        price=Decimal("4000.00"),
        base_currency="LKR",
        is_active=True,
    )
    addon_inactive = ListingAddOn(
        id=uuid.uuid4(),
        listing_id=listing.id,
        name="Disabled Drone Video",
        price=Decimal("10000.00"),
        base_currency="LKR",
        is_active=False,
    )
    db.add_all([detail, rule, addon_gopro, addon_inactive])
    db.commit()
    return v1, v2, listing, variant, addon_gopro, addon_inactive


def test_experience_child_pricing_and_server_verified_addons(db):
    """2 adults @ 12,000 + 1 child @ 6,000 + 2x GoPro @ 4,000 = 38,000 LKR subtotal + 12% tax."""
    _, _, listing, variant, addon_gopro, addon_inactive = _seed_experience(db)
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()

    cart = [
        {
            "listingId": str(listing.id),
            "title": listing.title,
            "variantId": str(variant.id),
            "variantName": variant.name,
            "bookingUnit": "per_person",
            "travelDate": tomorrow,
            "travelCount": 3,
            "adultCount": 2,
            "childCount": 1,
            "price": 12000,
            "baseCurrency": "LKR",
            "selectedAddOns": [
                {"id": str(addon_gopro.id), "name": "GoPro Video Package", "price": 4000, "quantity": 2}
            ],
        }
    ]
    priced = pricing.price_cart(db, cart)
    assert priced.subtotal == Decimal("38000.00")
    assert priced.taxes == Decimal("4560.00")
    assert priced.amount == Decimal("42560.00")
    assert priced.currency == "LKR"

    # Tampered browser add-on price is rejected with PriceMismatchError (409)
    tampered_cart = [
        {
            **cart[0],
            "selectedAddOns": [{"id": str(addon_gopro.id), "name": "GoPro Video Package", "price": 1, "quantity": 2}],
        }
    ]
    with pytest.raises(PaymentError):
        pricing.price_cart(db, tampered_cart)

    # Inactive add-on is rejected by server pricing
    bad_cart = [
        {
            **cart[0],
            "selectedAddOns": [{"id": str(addon_inactive.id), "price": 10000, "quantity": 1}],
        }
    ]
    with pytest.raises(PaymentError):
        pricing.price_cart(db, bad_cart)


def test_vendor_addons_ownership_scoping(db):
    """Vendor 1 can create/list add-ons on their own Experience; Vendor 2 is blocked with 403."""
    v1, v2, listing, _, _, _ = _seed_experience(db)

    created = admin_addons_api.create_addon(
        AddOnCreate(
            listing_id=listing.id,
            name="Beach Breakfast Box",
            price=Decimal("2500.00"),
            base_currency="LKR",
        ),
        db=db,
        current_user=v1,
    )
    assert created.name == "Beach Breakfast Box"

    with pytest.raises(HTTPException) as exc:
        admin_addons_api.create_addon(
            AddOnCreate(
                listing_id=listing.id,
                name="Unauthorized Extra",
                price=Decimal("1000.00"),
                base_currency="LKR",
            ),
            db=db,
            current_user=v2,
        )
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as list_exc:
        admin_addons_api.list_addons(listing_id=listing.id, db=db, current_user=v2)
    assert list_exc.value.status_code == 403
