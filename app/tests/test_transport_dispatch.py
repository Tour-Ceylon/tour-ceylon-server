"""Transfers after booking: cancellation, driver assignment checks, refund failures, rejection reasons."""
import os
from datetime import date, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.api.deps import get_current_user
from app.api.v1 import driver_trips, drivers as driver_api, transport as transport_api
from app.api.v1.admin import drivers as admin_drivers, transport as admin_transport, transport_bookings
from app.config.database import get_db
from app.config.settings import settings
from app.integrations.email_provider import email_provider
from app.models.base import Base
from app.models.driver import Driver, DriverLuggageCapacity, LuggageSizeType
from app.models.enum import UserRole
from app.models.transportBooking import TransportBooking
from app.models.user import User
from app.models.vehicleCategory import VehicleCategory
from app.payments import service as payment_service
from app.payments.base import PaymentProviderError
from app.payments.models import Payment
from app.services.transport_service import REFUND_WARNING


@compiles(PGUUID, "sqlite")
def _uuid(_t, _c, **_kw):
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _jsonb(_t, _c, **_kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
def _array(_t, _c, **_kw):
    return "JSON"


TABLES = (
    "users", "vehicle_categories", "transport_bookings", "drivers", "luggage_size_types",
    "driver_luggage_capacity", "vehicle_model_presets", "trip_decline_reasons",
    "transport_booking_driver_notes", "driver_avatar_submissions", "driver_profile_change_requests",
    "client_notifications", "payments", "payment_events",
)

DAY = date.today() + timedelta(days=10)


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    import app.models  # noqa: F401
    import app.payments.models  # noqa: F401

    Base.metadata.create_all(engine, tables=[Base.metadata.tables[n] for n in TABLES])
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture(autouse=True)
def unassigned_emails(monkeypatch):
    """No email leaves the test; unassignment notices are recorded."""
    sent = []
    for name in dir(email_provider):
        if name.startswith("send_"):
            monkeypatch.setattr(email_provider, name, lambda *a, **k: True)
    monkeypatch.setattr(
        email_provider, "send_transport_driver_unassigned_email", lambda **kw: sent.append(kw) or True
    )
    return sent


def _user(db, role, name):
    user = User(email=f"{name}@example.com", full_name=name, role=role, approved_categories=[], business_profile={})
    db.add(user)
    db.commit()
    return user


def make_driver(db, name="driver-one", seats=4, bags=None, status="approved"):
    user = _user(db, UserRole.DRIVER, name)
    driver = Driver(
        user_id=user.id, nic_number=f"nic-{name}", vehicle_make="Test", vehicle_model="Car",
        vehicle_plate_number=f"plate-{name}", seats=seats, status=status, languages_spoken=[],
    )
    db.add(driver)
    db.commit()
    for quantity in bags or []:
        size = LuggageSizeType(name=f"size-{uuid4().hex[:6]}")
        db.add(size)
        db.flush()
        db.add(DriverLuggageCapacity(driver_id=driver.id, luggage_size_type_id=size.id, quantity=quantity))
    db.commit()
    return driver


def make_booking(db, **over):
    category = db.query(VehicleCategory).first()
    if not category:
        category = VehicleCategory(
            name="Sedan", slug="sedan", passenger_capacity=3, luggage_capacity=2, base_fare=Decimal("10"),
            price_per_km=Decimal("1"), minimum_fare=Decimal("10"), currency="USD", is_active=True,
        )
        db.add(category)
        db.commit()
    values = dict(
        booking_reference=f"TR-{uuid4().hex[:8]}", vehicle_category_id=category.id, customer_name="Test Guest",
        customer_email="guest@example.com", customer_phone="0000000000", pickup_location="A",
        destination_location="B", distance_km=Decimal("10"), estimated_duration_minutes=60, travel_date=DAY,
        pickup_time=time(10, 0), passengers_count=2, luggage_count=2, base_fare=Decimal("10"),
        price_per_km=Decimal("1"), route_price=Decimal("20"), extra_charges=Decimal("0"),
        total_price=Decimal("20"), currency="USD", booking_status="confirmed",
    )
    values.update(over)
    booking = TransportBooking(**values)
    db.add(booking)
    db.commit()
    return booking


@pytest.fixture
def admin(db):
    return _user(db, UserRole.ADMIN, "admin")


@pytest.fixture
def client(db, admin):
    app = FastAPI()
    app.include_router(admin_transport.router, prefix="/admin")
    app.include_router(transport_bookings.router, prefix="/admin")
    app.include_router(admin_drivers.router, prefix="/admin")
    app.include_router(transport_api.router, prefix="/transport")
    app.include_router(driver_trips.router)
    app.include_router(driver_api.router)
    app.state.user = admin

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: app.state.user
    return TestClient(app)


def assign(client, booking, driver):
    return client.patch(f"/admin/transport-bookings/{booking.id}/assign", json={"driver_id": str(driver.id)})


def set_status(client, booking, value="cancelled"):
    return client.patch(f"/admin/transport/bookings/{booking.id}/status", json={"booking_status": value})


def act_as(client, driver):
    client.app.state.user = driver.user


def make_payment(db, booking, status="succeeded", provider_payment_id="test-1"):
    payment = Payment(
        target_type="transport_booking", target_id=booking.id, provider="payhere", order_id=uuid4().hex,
        amount=Decimal("20.00"), currency="USD", status=status, provider_payment_id=provider_payment_id,
        authorization_token="test-token" if status == "authorized" else None,
    )
    db.add(payment)
    db.commit()
    return payment


class FailingProvider:
    name = "payhere"

    def refund(self, *args, **kwargs):
        raise PaymentProviderError("gateway-secret-detail")

    def void(self, *args, **kwargs):
        raise PaymentProviderError("gateway-secret-detail")


@pytest.mark.parametrize(
    "booking_values, driver_values, detail",
    [
        ({"booking_status": "cancelled"}, {}, "This booking is cancelled"),
        ({"booking_status": "completed"}, {}, "This booking is completed"),
        ({"assignment_status": "en_route"}, {}, "already en route"),
        ({"assignment_status": "arrived"}, {}, "already arrived"),
        ({"assignment_status": "in_progress"}, {}, "already in progress"),
        ({"assignment_status": "completed"}, {}, "already completed"),
        ({"passengers_count": 5}, {"seats": 4}, "has 4 seats, but the booking has 5 passengers"),
        ({"luggage_count": 4}, {"bags": [1, 2]}, "can carry 3 bags, but the booking has 4"),
    ],
)
def test_assignment_refusals(client, db, booking_values, driver_values, detail):
    booking = make_booking(db, **booking_values)
    response = assign(client, booking, make_driver(db, **driver_values))
    assert response.status_code == 409
    assert detail in response.json()["detail"]
    db.refresh(booking)
    assert booking.driver_id is None


@pytest.mark.parametrize("bags", [None, [1, 1]])
def test_assignment_allowed_when_luggage_fits_or_is_unrecorded(client, db, bags):
    driver = make_driver(db, bags=bags)
    assert assign(client, make_booking(db, luggage_count=2), driver).status_code == 200


@pytest.mark.parametrize(
    "other_values, expected",
    [
        ({"pickup_time": time(11, 59)}, 409),
        ({"pickup_time": time(8, 1)}, 409),
        # Each trip holds the driver for 60 min driving + 60 min buffer.
        ({"pickup_time": time(12, 0)}, 200),
        ({"pickup_time": time(8, 0)}, 200),
        ({"travel_date": DAY + timedelta(days=1)}, 200),
        ({"booking_status": "completed"}, 200),
        ({"booking_status": "cancelled"}, 200),
        ({"assignment_status": "completed"}, 200),
    ],
)
def test_assignment_overlap(client, db, other_values, expected):
    driver = make_driver(db)
    other = make_booking(db, **{"driver_id": driver.id, "assignment_status": "assigned", **other_values})
    response = assign(client, make_booking(db), driver)
    assert response.status_code == expected
    if expected == 409:
        assert other.booking_reference in response.json()["detail"]


def test_overlap_across_midnight(client, db):
    driver = make_driver(db)
    make_booking(db, driver_id=driver.id, assignment_status="acknowledged", pickup_time=time(23, 30))
    booking = make_booking(db, travel_date=DAY + timedelta(days=1), pickup_time=time(0, 30))
    assert assign(client, booking, driver).status_code == 409


def test_same_driver_can_be_assigned_again(client, db, unassigned_emails):
    driver, booking = make_driver(db), make_booking(db)
    assert assign(client, booking, driver).status_code == 200
    assert assign(client, booking, driver).status_code == 200
    assert unassigned_emails == []


def test_reassignment_emails_previous_driver(client, db, unassigned_emails):
    first, second = make_driver(db), make_driver(db, name="driver-two")
    booking = make_booking(db)
    assign(client, booking, first)
    response = assign(client, booking, second)
    assert response.status_code == 200
    assert response.json()["driver"]["id"] == str(second.id)
    assert [mail["to_email"] for mail in unassigned_emails] == ["driver-one@example.com"]


@pytest.mark.parametrize("by", ["admin", "customer"])
def test_cancel_takes_the_trip_from_the_driver(client, db, unassigned_emails, by):
    driver, booking = make_driver(db), make_booking(db)
    assign(client, booking, driver)

    if by == "admin":
        response = set_status(client, booking)
    else:
        response = client.post(
            f"/transport/bookings/{booking.booking_reference}/cancel", json={"email": "guest@example.com"}
        )
        assert "internal_notes" not in response.json()
    assert response.status_code == 200
    assert response.json()["refund_warning"] is None
    db.refresh(booking)
    assert (booking.booking_status, booking.driver_id, booking.assignment_status) == ("cancelled", None, "unassigned")
    assert [mail["booking_reference"] for mail in unassigned_emails] == [booking.booking_reference]

    act_as(client, driver)
    assert client.post(f"/drivers/me/trips/{booking.id}/acknowledge").status_code == 404
    assert client.patch(f"/drivers/me/trips/{booking.id}/status", json={"status": "en_route"}).status_code == 404


def test_email_failure_does_not_fail_the_cancel(client, db, monkeypatch):
    def broken(**kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(email_provider, "send_transport_driver_unassigned_email", broken)
    booking = make_booking(db)
    assign(client, booking, make_driver(db))
    assert set_status(client, booking).status_code == 200


@pytest.mark.parametrize("state", ["cancelled", "completed"])
def test_driver_cannot_change_a_closed_booking(client, db, state):
    """Bookings closed while still carrying a driver (older data, or completed by an admin)."""
    driver = make_driver(db)
    assigned = make_booking(db, driver_id=driver.id, assignment_status="assigned", booking_status=state)
    moving = make_booking(db, driver_id=driver.id, assignment_status="in_progress", booking_status=state)
    act_as(client, driver)
    responses = [
        client.post(f"/drivers/me/trips/{assigned.id}/acknowledge"),
        client.post(f"/drivers/me/trips/{assigned.id}/decline", json={"reason": "Vehicle issue"}),
        client.patch(f"/drivers/me/trips/{moving.id}/status", json={"status": "completed"}),
    ]
    for response in responses:
        assert response.status_code == 409
        assert response.json()["detail"] == f"This booking is {state}, so the trip can no longer be changed."
    db.refresh(moving)
    assert moving.booking_status == state


@pytest.mark.parametrize("payment_status", ["succeeded", "authorized"])
@pytest.mark.parametrize("by", ["admin", "customer"])
def test_failed_refund_is_reported(client, db, monkeypatch, payment_status, by):
    monkeypatch.setattr(payment_service, "get_provider", lambda: FailingProvider())
    booking = make_booking(db, payment_status="paid", internal_notes="Existing note")
    make_payment(db, booking, payment_status)

    if by == "admin":
        response = set_status(client, booking)
    else:
        response = client.post(
            f"/transport/bookings/{booking.booking_reference}/cancel", json={"email": "guest@example.com"}
        )
        assert "internal_notes" not in response.json()

    assert response.status_code == 200
    assert response.json()["refund_warning"] == REFUND_WARNING
    assert response.json()["booking_status"] == "cancelled"
    assert "gateway-secret-detail" not in response.text
    db.refresh(booking)
    assert booking.booking_status == "cancelled"
    assert booking.internal_notes.startswith("Existing note\n[")
    assert "Refund failed" in booking.internal_notes


def test_rejection_reason_is_saved_returned_and_cleared(client, db):
    driver = make_driver(db, status="pending_review")
    url = f"/admin/drivers/{driver.id}"

    rejected = client.patch(f"{url}/status", json={"status": "rejected", "rejection_reason": "  Blurry licence "})
    assert rejected.json()["rejection_reason"] == "Blurry licence"
    assert client.get(url).json()["rejection_reason"] == "Blurry licence"
    assert client.get("/admin/drivers").json()["drivers"][0]["rejection_reason"] == "Blurry licence"
    assert client.get(f"/admin/drivers/by-user/{driver.user_id}").json()["rejection_reason"] == "Blurry licence"

    act_as(client, driver)
    assert "rejection_reason" not in client.get("/drivers/me").json()
    client.app.state.user = db.query(User).filter(User.full_name == "admin").one()

    approved = client.patch(f"{url}/status", json={"status": "approved"})
    assert approved.json()["rejection_reason"] is None


def test_successful_refund_has_no_warning(client, db, monkeypatch):
    class WorkingProvider(FailingProvider):
        def refund(self, *args, **kwargs):
            return None

    monkeypatch.setattr(payment_service, "get_provider", lambda: WorkingProvider())
    booking = make_booking(db, payment_status="paid")
    make_payment(db, booking)
    response = set_status(client, booking)
    assert response.json()["refund_warning"] is None
    assert response.json()["payment_status"] == "refunded"
    assert response.json()["internal_notes"] is None


def test_closed_bookings_do_not_need_a_driver(client, db):
    waiting = make_booking(db)
    make_booking(db, booking_status="cancelled")
    make_booking(db, booking_status="completed")

    everything = client.get("/admin/transport-bookings").json()
    assert (everything["total"], everything["unassigned_count"]) == (3, 1)
    filtered = client.get("/admin/transport-bookings", params={"assignment_status": "unassigned"}).json()
    assert filtered["total"] == 1
    assert [row["id"] for row in filtered["bookings"]] == [str(waiting.id)]


@pytest.mark.parametrize("state", ["cancelled", "completed"])
def test_closed_bookings_leave_the_drivers_active_lists(client, db, state):
    driver = make_driver(db)
    open_assigned = make_booking(db, driver_id=driver.id, assignment_status="assigned")
    open_upcoming = make_booking(db, driver_id=driver.id, assignment_status="acknowledged")
    closed = [
        make_booking(db, driver_id=driver.id, assignment_status=value, booking_status=state)
        for value in ("assigned", "acknowledged", "in_progress")
    ]
    finished = make_booking(db, driver_id=driver.id, assignment_status="completed", booking_status="completed")

    def trips(bucket):
        return {row["id"] for row in client.get("/drivers/me/trips", params={"status": bucket}).json()}

    act_as(client, driver)
    assert trips("assigned") == {str(open_assigned.id)}
    assert trips("upcoming") == {str(open_upcoming.id)}
    assert trips("history") == {str(row.id) for row in [*closed, finished]}
    profile = client.get("/drivers/me").json()
    assert (profile["active_trips_count"], profile["completed_trips_count"]) == (2, 1)


@pytest.mark.parametrize("provider", ["", "unknown"])
@pytest.mark.parametrize("payment_status", ["succeeded", "authorized"])
def test_refund_without_a_configured_gateway_is_reported(client, db, monkeypatch, provider, payment_status):
    monkeypatch.setattr(settings, "PAYMENT_PROVIDER", provider)
    booking = make_booking(db, payment_status="paid")
    payment = make_payment(db, booking, payment_status)

    response = set_status(client, booking)
    assert response.status_code == 200
    assert response.json()["refund_warning"] == REFUND_WARNING
    assert "Refund failed" in response.json()["internal_notes"]
    db.refresh(payment)
    assert payment.status == payment_status


def test_captured_payment_without_a_gateway_id_is_reported(client, db):
    booking = make_booking(db, payment_status="paid")
    make_payment(db, booking, provider_payment_id=None)
    response = set_status(client, booking)
    assert response.json()["refund_warning"] == REFUND_WARNING
    assert "Refund failed" in response.json()["internal_notes"]


@pytest.mark.parametrize("payment_status", ["initiated", "pending"])
def test_cancel_with_an_unpaid_checkout_has_no_warning(client, db, payment_status):
    booking = make_booking(db)
    make_payment(db, booking, payment_status, provider_payment_id=None)
    response = set_status(client, booking)
    assert response.status_code == 200
    assert response.json()["refund_warning"] is None
    assert response.json()["internal_notes"] is None
