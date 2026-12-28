from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import ARRAY as SA_ARRAY, create_engine
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY, JSONB, UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "TEXT"


@compiles(PG_ARRAY, "sqlite")
@compiles(SA_ARRAY, "sqlite")
def _compile_array_sqlite(type_, compiler, **kw):
    return "TEXT"

from app.api.deps import get_current_user
from app.config.database import get_db
from app.core.cache import invalidate_namespaces
from app.main import app
from app.models.base import Base
from app.models.bookingInquiry import BookingInquiry
from app.models.destination import Destination
from app.models.enum import (
    CurrencyCode,
    DestinationType,
    InquiryStatus,
    ListingStatus,
    ListingType,
    PaymentMethod,
    UserRole,
)
from app.models.listing import Listing
from app.models.user import User


@pytest.fixture()
def review_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = TestingSessionLocal()

    vendor = User(
        id=uuid4(),
        email="host@example.com",
        full_name="Host Owner",
        role=UserRole.VENDOR,
        is_active=True,
    )
    other_vendor = User(
        id=uuid4(),
        email="otherhost@example.com",
        full_name="Other Host",
        role=UserRole.VENDOR,
        is_active=True,
    )
    guest = User(
        id=uuid4(),
        email="guest@example.com",
        full_name="Sarah Fernando",
        role=UserRole.TOURIST,
        is_active=True,
    )
    unbooked_guest = User(
        id=uuid4(),
        email="stranger@example.com",
        full_name="Random User",
        role=UserRole.TOURIST,
        is_active=True,
    )
    admin = User(
        id=uuid4(),
        email="admin@example.com",
        full_name="Site Admin",
        role=UserRole.ADMIN,
        is_active=True,
    )
    dest = Destination(
        id=uuid4(),
        name="Ella",
        destination_type=DestinationType.CITY,
        is_active=True,
    )
    db.add_all([vendor, other_vendor, guest, unbooked_guest, admin, dest])
    db.flush()

    listing = Listing(
        id=uuid4(),
        destination_id=dest.id,
        vendor_id=vendor.id,
        listing_type=ListingType.HOTEL,
        title="Misty Ella Retreat",
        slug="misty-ella-retreat",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(listing)
    db.flush()

    inquiry = BookingInquiry(
        id=uuid4(),
        reference="INQ-REV12345",
        first_name="Sarah",
        last_name="Fernando",
        email="guest@example.com",
        phone="+94771234567",
        nationality="Sri Lanka",
        number_of_travelers=2,
        cart_items=[
            {
                "listing_id": str(listing.id),
                "title": listing.title,
                "travel_date": "2026-12-10 to 2026-12-12",
            }
        ],
        subtotal=Decimal("25000.00"),
        total=Decimal("28000.00"),
        currency=CurrencyCode.LKR,
        payment_method="online",
        status=InquiryStatus.CONVERTED_TO_BOOKING,
        created_at=datetime.now(timezone.utc),
    )
    db.add(inquiry)
    db.commit()

    active_user = {"current": guest}

    def _override_db():
        yield db

    def _override_user():
        return active_user["current"]

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    invalidate_namespaces()

    try:
        yield {
            "client": TestClient(app),
            "db": db,
            "listing": listing,
            "inquiry": inquiry,
            "guest": guest,
            "unbooked": unbooked_guest,
            "vendor": vendor,
            "other_vendor": other_vendor,
            "admin": admin,
            "active_user": active_user,
        }
    finally:
        app.dependency_overrides.clear()
        invalidate_namespaces()
        db.close()
        engine.dispose()


def test_full_verified_review_lifecycle(review_env):
    client = review_env["client"]
    listing = review_env["listing"]
    active_user = review_env["active_user"]

    # 1. Unbooked user cannot review (403)
    active_user["current"] = review_env["unbooked"]
    r_elig_no = client.get(f"/api/v1/guest-reviews/eligibility/{listing.id}")
    assert r_elig_no.status_code == 200
    assert r_elig_no.json()["can_review"] is False

    r_forbid = client.post(
        "/api/v1/guest-reviews/",
        json={
            "listing_id": str(listing.id),
            "rating": 5,
            "title": "Fake review",
            "comment": "I never actually booked this hotel at all.",
        },
    )
    assert r_forbid.status_code == 403

    # 2. Verified booked guest is eligible & submits review -> auto-published
    active_user["current"] = review_env["guest"]
    r_elig = client.get(f"/api/v1/guest-reviews/eligibility/{listing.id}")
    assert r_elig.status_code == 200
    assert r_elig.json()["can_review"] is True
    assert r_elig.json()["eligible_bookings"][0]["booking_reference"] == "INQ-REV12345"

    r_create = client.post(
        "/api/v1/guest-reviews/",
        json={
            "listing_id": str(listing.id),
            "rating": 5,
            "title": "Unforgettable mountain views",
            "comment": "Clean rooms, warm hospitality, and the best breakfast overlooking Ella rock.",
            "booking_reference": "INQ-REV12345",
        },
    )
    assert r_create.status_code == 201, r_create.text
    created = r_create.json()
    review_id = created["id"]
    assert created["author"] == "Sarah F."
    assert created["rating"] == 5
    assert created["status"] == "published"
    assert created["verified"] is True

    # 3. Duplicate review for same booking returns 409
    r_dup = client.post(
        "/api/v1/guest-reviews/",
        json={
            "listing_id": str(listing.id),
            "rating": 4,
            "title": "Second try",
            "comment": "Trying to review the exact same stay twice.",
            "booking_reference": "INQ-REV12345",
        },
    )
    assert r_dup.status_code == 409

    # 4. Public listing endpoint & guest-reviews endpoint immediately reflect published review
    r_pub = client.get(f"/api/v1/guest-reviews/listing/{listing.id}")
    assert r_pub.status_code == 200
    assert len(r_pub.json()) == 1
    assert r_pub.json()[0]["quote"].startswith("Clean rooms")

    r_listing = client.get(f"/api/v1/listings/{listing.id}")
    assert r_listing.status_code == 200
    assert r_listing.json()["average_rating"] == 5.0
    assert r_listing.json()["review_count"] == 1

    # 5. Unrelated vendor cannot reply (403); owning vendor can reply (200)
    active_user["current"] = review_env["other_vendor"]
    r_bad_reply = client.post(
        f"/api/v1/guest-reviews/{review_id}/reply",
        json={"reply": "Not my hotel"},
    )
    assert r_bad_reply.status_code == 403

    active_user["current"] = review_env["vendor"]
    r_reply = client.post(
        f"/api/v1/guest-reviews/{review_id}/reply",
        json={"reply": "Thank you Sarah! We loved hosting you in Ella."},
    )
    assert r_reply.status_code == 200
    assert "Thank you Sarah" in r_reply.json()["vendor_reply"]

    # Public endpoint reflects vendor reply after cache invalidation
    r_pub2 = client.get(f"/api/v1/guest-reviews/listing/{listing.id}")
    assert r_pub2.json()[0]["vendor_reply"] == "Thank you Sarah! We loved hosting you in Ella."

    # 6. Admin lists reviews (seeing full comment) and can Hide -> removes from public + recalculates count
    active_user["current"] = review_env["admin"]
    r_admin_list = client.get("/api/v1/admin/reviews?status=published")
    assert r_admin_list.status_code == 200
    assert r_admin_list.json()["total"] == 1
    assert "Clean rooms" in r_admin_list.json()["items"][0]["comment"]

    r_hide = client.patch(
        f"/api/v1/admin/reviews/{review_id}/status",
        json={"status": "hidden"},
    )
    assert r_hide.status_code == 200
    assert r_hide.json()["status"] == "hidden"

    r_pub_after_hide = client.get(f"/api/v1/guest-reviews/listing/{listing.id}")
    assert r_pub_after_hide.json() == []

    r_listing_after_hide = client.get(f"/api/v1/listings/{listing.id}")
    assert r_listing_after_hide.json()["review_count"] == 0
    assert r_listing_after_hide.json()["average_rating"] is None
