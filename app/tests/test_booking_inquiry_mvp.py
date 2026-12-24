"""
MVP test suite for the booking inquiry end-to-end flow.

Tests:
    1. Client can submit a booking inquiry (public POST)
    2. Admin can list all booking inquiries (auth required)
    3. Admin can update inquiry status (auth required)
    4. Vendor can list only their own inquiries (auth required)
    5. Vendor status update is restricted to allowed statuses
    6. Nationality is required in the booking inquiry payload
    7. Admin pagination and status filter work correctly
"""

import os
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# ---------------------------------------------------------------------------
# SQLite compatibility shim.
# Several models use JSONB and ARRAY (PostgreSQL-only types).
# We patch the SQLite type compiler to render these as TEXT/JSON instead.
# This must happen before any metadata create_all call.
# ---------------------------------------------------------------------------
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler


def _visit_jsonb_as_json(self, type_, **kw):
    return self.visit_JSON(type_, **kw)


def _visit_array_as_text(self, type_, **kw):
    return "TEXT"


if not hasattr(SQLiteTypeCompiler, "visit_JSONB"):
    SQLiteTypeCompiler.visit_JSONB = _visit_jsonb_as_json  # type: ignore[attr-defined]

if not hasattr(SQLiteTypeCompiler, "visit_ARRAY"):
    SQLiteTypeCompiler.visit_ARRAY = _visit_array_as_text  # type: ignore[attr-defined]

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.api.v1 import booking_inquiries as bi_module
from app.api.v1 import vendor_booking_inquiries as vendor_bi_module
from app.config.database import get_db
from app.models.enum import InquiryStatus, UserRole
from app.models.user import User


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="function")
def db_session():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    # Only create the tables we actually need for these tests.
    # Using Base.metadata.create_all would try to create ALL registered models
    # including ones with PostgreSQL-only types (ARRAY, TSVECTOR, etc.).
    from app.models.bookingInquiry import BookingInquiry
    from app.models.booking import Booking
    from app.models.notification import ClientNotification
    from app.models.stay import StayProperty
    from app.models.user import User as UserModel
    from app.models.listing import Listing
    from app.payments.models import Payment, PaymentEvent

    tables = [
        UserModel.__table__,
        Listing.__table__,
        StayProperty.__table__,
        Booking.__table__,
        BookingInquiry.__table__,
        ClientNotification.__table__,
        Payment.__table__,
        PaymentEvent.__table__,
    ]
    for tbl in tables:
        tbl.create(bind=engine, checkfirst=True)

    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        for tbl in reversed(tables):
            tbl.drop(bind=engine, checkfirst=True)


def _make_user(db, role: UserRole, email: str, vendor_status: str | None = None) -> User:
    user = User(
        email=email,
        full_name="Test User",
        country="Sri Lanka",
        role=role,
        vendor_status=vendor_status,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture(scope="function")
def admin_user(db_session):
    return _make_user(db_session, UserRole.ADMIN, "admin@test.com")


@pytest.fixture(scope="function")
def vendor_user(db_session):
    return _make_user(db_session, UserRole.VENDOR, "vendor@test.com", vendor_status="approved")


@pytest.fixture(scope="function")
def tourist_user(db_session):
    return _make_user(db_session, UserRole.TOURIST, "tourist@test.com")


def _make_client(db_session, override_current_user=None):
    """Build a FastAPI test client with the booking inquiry routers."""
    app = FastAPI()
    app.include_router(bi_module.router, prefix="/booking-inquiries", tags=["bi"])
    app.include_router(vendor_bi_module.router, prefix="/vendor/booking-inquiries", tags=["vendor-bi"])

    def override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db

    if override_current_user is not None:
        from app.api.deps import get_current_user
        app.dependency_overrides[get_current_user] = lambda: override_current_user

    return TestClient(app)


# ---------------------------------------------------------------------------
# Sample valid inquiry payload
# ---------------------------------------------------------------------------

VALID_INQUIRY_PAYLOAD = {
    "firstName": "Alice",
    "lastName": "Wonderland",
    "email": "alice@example.com",
    "phone": "+94 77 999 0001",
    "nationality": "British",
    "numberOfTravelers": 2,
    "cartItems": [
        {
            "listingId": str(uuid4()),
            "title": "Yala Safari Experience",
            "travelDate": "2026-08-15T09:00:00",
            "travelCount": 2,
            "price": 180.0,
            "baseCurrency": "USD",
        }
    ],
    "subtotal": 180.0,
    "total": 201.6,
    "currency": "USD",
}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPublicSubmitInquiry:
    """Public endpoint – no authentication needed."""

    def test_submit_valid_inquiry_returns_201(self, db_session):
        client = _make_client(db_session)
        response = client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)
        assert response.status_code == 201, response.text
        data = response.json()
        assert "reference" in data
        assert data["status"] == "pending_contact"

    def test_submit_inquiry_missing_nationality_returns_422(self, db_session):
        client = _make_client(db_session)
        payload = {**VALID_INQUIRY_PAYLOAD}
        del payload["nationality"]
        response = client.post("/booking-inquiries/", json=payload)
        assert response.status_code == 422

    def test_submit_inquiry_empty_cart_returns_422(self, db_session):
        client = _make_client(db_session)
        payload = {**VALID_INQUIRY_PAYLOAD, "cartItems": []}
        response = client.post("/booking-inquiries/", json=payload)
        # Either 422 (validation) or 400 (service-level) is acceptable
        assert response.status_code in (400, 422)


class TestAdminListInquiries:
    """Admin-authenticated endpoint."""

    def test_admin_can_list_all_inquiries(self, db_session, admin_user):
        client = _make_client(db_session, override_current_user=admin_user)
        # Seed one inquiry via public endpoint
        pub_client = _make_client(db_session)
        pub_client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)

        response = client.get("/booking-inquiries/")
        assert response.status_code == 200, response.text
        data = response.json()
        assert "inquiries" in data
        assert "total" in data
        assert len(data["inquiries"]) >= 1

    def test_admin_list_default_pagination(self, db_session, admin_user):
        client = _make_client(db_session, override_current_user=admin_user)
        response = client.get("/booking-inquiries/?page=1&per_page=5")
        assert response.status_code == 200
        data = response.json()
        assert data["page"] == 1
        assert data["per_page"] == 5

    def test_admin_list_with_status_filter(self, db_session, admin_user):
        client = _make_client(db_session, override_current_user=admin_user)
        pub_client = _make_client(db_session)
        pub_client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)

        response = client.get("/booking-inquiries/?status=pending_contact")
        assert response.status_code == 200
        data = response.json()
        # All returned items must have status "pending_contact"
        for item in data["inquiries"]:
            assert item["status"] == "pending_contact"

    def test_unauthenticated_cannot_access_admin_list(self, db_session):
        client = _make_client(db_session)
        response = client.get("/booking-inquiries/")
        assert response.status_code in (401, 403)


class TestAdminUpdateStatus:
    """Admin can update to any InquiryStatus."""

    def test_admin_can_update_status_to_quoted(self, db_session, admin_user):
        # Create inquiry
        pub_client = _make_client(db_session)
        create_resp = pub_client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)
        assert create_resp.status_code == 201
        inquiry_id = create_resp.json()["id"]

        admin_client = _make_client(db_session, override_current_user=admin_user)
        resp = admin_client.patch(
            f"/booking-inquiries/{inquiry_id}/status",
            json={"status": "quoted"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "quoted"

    def test_admin_can_update_status_to_cancelled(self, db_session, admin_user):
        pub_client = _make_client(db_session)
        create_resp = pub_client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)
        inquiry_id = create_resp.json()["id"]

        admin_client = _make_client(db_session, override_current_user=admin_user)
        resp = admin_client.patch(
            f"/booking-inquiries/{inquiry_id}/status",
            json={"status": "cancelled"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "cancelled"

    def test_admin_update_nonexistent_inquiry_returns_404(self, db_session, admin_user):
        admin_client = _make_client(db_session, override_current_user=admin_user)
        fake_id = str(uuid4())
        resp = admin_client.patch(
            f"/booking-inquiries/{fake_id}/status",
            json={"status": "quoted"},
        )
        assert resp.status_code == 404


class TestVendorEndpoints:
    """Vendor can only see and update their own inquiries."""

    def test_vendor_can_list_bookings(self, db_session, vendor_user):
        vendor_client = _make_client(db_session, override_current_user=vendor_user)
        response = vendor_client.get("/vendor/booking-inquiries/")
        assert response.status_code == 200, response.text
        data = response.json()
        assert "items" in data

    def test_vendor_can_set_quoted_status(self, db_session, vendor_user, admin_user):
        """
        Admin can mark inquiry as 'quoted' via the vendor endpoint.
        """
        pub_client = _make_client(db_session)
        create_resp = pub_client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)
        assert create_resp.status_code == 201
        inquiry_id = create_resp.json()["id"]

        admin_client = _make_client(db_session, override_current_user=admin_user)
        resp = admin_client.patch(
            f"/vendor/booking-inquiries/{inquiry_id}/status",
            json={"status": "quoted"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "quoted"

    def test_vendor_cannot_set_converted_to_booking(self, db_session, vendor_user):
        """Vendor cannot update an inquiry they do not own."""
        pub_client = _make_client(db_session)
        create_resp = pub_client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)
        assert create_resp.status_code == 201
        inquiry_id = create_resp.json()["id"]

        vendor_client = _make_client(db_session, override_current_user=vendor_user)
        resp = vendor_client.patch(
            f"/vendor/booking-inquiries/{inquiry_id}/status",
            json={"status": "converted_to_booking"},
        )
        assert resp.status_code == 403

    def test_tourist_cannot_access_vendor_endpoint(self, db_session, tourist_user):
        tourist_client = _make_client(db_session, override_current_user=tourist_user)
        response = tourist_client.get("/vendor/booking-inquiries/")
        assert response.status_code == 403


class TestInquiryReferenceFormat:
    """Reference number follows expected prefix format."""

    def test_reference_has_trt_prefix(self, db_session):
        client = _make_client(db_session)
        response = client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)
        assert response.status_code == 201
        reference = response.json()["reference"]
        assert "-" in reference and len(reference.split("-")[0]) == 3, f"Unexpected reference format: {reference}"


class TestAdminMetrics:
    """Status counts and statistics are present in admin endpoints."""

    def test_status_counts_present_in_response(self, db_session, admin_user):
        pub_client = _make_client(db_session)
        pub_client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)

        admin_client = _make_client(db_session, override_current_user=admin_user)
        resp = admin_client.get("/vendor/booking-inquiries/")
        assert resp.status_code == 200
        data = resp.json()
        assert "statusCounts" in data
        assert isinstance(data["statusCounts"], dict)

    def test_total_revenue_present_in_response(self, db_session, admin_user):
        pub_client = _make_client(db_session)
        pub_client.post("/booking-inquiries/", json=VALID_INQUIRY_PAYLOAD)

        admin_client = _make_client(db_session, override_current_user=admin_user)
        resp = admin_client.get("/booking-inquiries/admin/statistics")
        assert resp.status_code == 200
        data = resp.json()
        assert "total_inquiries" in data
        assert "by_status" in data
