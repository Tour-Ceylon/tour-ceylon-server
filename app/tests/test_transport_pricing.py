"""Transfers: quoting, server-set fares, status errors, distance fallback and cart lines."""
import os
from datetime import date, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.api.deps import get_current_user
from app.api.v1 import transport as transport_api
from app.config.database import get_db
from app.integrations.email_provider import email_provider
from app.integrations.geoapify import geoapify_routing_service
from app.integrations.google_maps import google_maps_service
from app.integrations.here_routing import here_routing_service
from app.integrations.local_distance import KNOWN_LOCATIONS, estimate_distance_matrix, resolve_location
from app.models.base import Base
from app.models.transportBooking import TransportBooking
from app.models.vehicleCategory import VehicleCategory
from app.payments import service as payment_service
from app.payments.errors import PaymentError
from app.services.transport_service import TransportService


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
    "users", "vehicle_categories", "transport_bookings", "transport_routes",
    "booking_inquiries", "listings", "stay_properties", "bookings",
    "client_notifications", "payments", "payment_events",
)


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
def no_external_services(monkeypatch):
    """No map provider answers and no email is sent; the local estimate is used."""

    async def nothing(*args, **kwargs):
        return None

    for provider in (google_maps_service, here_routing_service, geoapify_routing_service):
        monkeypatch.setattr(provider, "get_route_by_coordinates", nothing)
        monkeypatch.setattr(provider, "get_distance_matrix", nothing)
    for name in dir(email_provider):
        if name.startswith("send_"):
            monkeypatch.setattr(email_provider, name, lambda *a, **k: True)


@pytest.fixture
def category(db):
    row = VehicleCategory(
        name="Sedan", slug="sedan", passenger_capacity=3, luggage_capacity=2,
        base_fare=Decimal("10.00"), price_per_km=Decimal("0.50"), minimum_fare=Decimal("15.00"),
        currency="USD", is_active=True,
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(transport_api.router, prefix="/transport")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid4())
    return TestClient(app)


ROUTE = {"pickup_location": "Colombo Fort", "destination_location": "Kandy"}
WHEN = {"travel_date": str(date.today() + timedelta(days=10)), "pickup_time": "09:00:00"}


def _payload(category, **extra):
    return {
        "vehicle_category_id": str(category.id),
        "customer_name": "Test Guest",
        "customer_email": "guest@example.com",
        "customer_phone": "+94000000000",
        "passengers_count": 2,
        "luggage_count": 1,
        **ROUTE,
        **WHEN,
        **extra,
    }


def _quote(client, **extra):
    response = client.post("/transport/quote", json={**ROUTE, **WHEN, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def test_quote_prices_from_server_distance(client, category):
    quote = _quote(client)
    expected = TransportService._route_price(category, quote["distance_km"])
    assert Decimal(quote["estimates"][0]["total_price"]) == expected
    assert expected > category.minimum_fare


@pytest.mark.parametrize("sent", [
    {},
    {
        "distance_km": "0", "estimated_duration_minutes": 1, "base_fare": "0", "price_per_km": "0",
        "route_price": "0", "extra_charges": "-100", "total_price": "0", "currency": "LKR",
    },
])
def test_saved_fare_does_not_depend_on_request_prices(client, db, category, sent):
    quote = _quote(client)
    response = client.post("/transport/bookings", json=_payload(category, **sent))
    assert response.status_code == 201, response.text

    saved = db.execute(select(TransportBooking)).scalar_one()
    total = Decimal(quote["estimates"][0]["total_price"])
    assert Decimal(response.json()["total_price"]) == total == saved.total_price == saved.route_price
    assert response.json()["currency"] == saved.currency == "USD"
    assert saved.extra_charges == 0
    assert float(saved.distance_km) == quote["distance_km"]
    assert saved.estimated_duration_minutes == quote["duration_minutes"]


def test_booking_uses_the_route_cached_by_the_quote(client, db, category, monkeypatch):
    coords = {"pickup_lat": "6.9344", "pickup_lng": "79.8428", "destination_lat": "7.2906", "destination_lng": "80.6337"}

    async def route(*args, **kwargs):
        return {"distance_km": 115.456, "duration_minutes": 180}

    async def unavailable(*args, **kwargs):
        return None

    monkeypatch.setattr(google_maps_service, "get_route_by_coordinates", route)
    quote = _quote(client, **coords)
    monkeypatch.setattr(google_maps_service, "get_route_by_coordinates", unavailable)

    response = client.post("/transport/bookings", json=_payload(category, **coords))
    assert response.status_code == 201, response.text
    assert response.json()["total_price"] == quote["estimates"][0]["total_price"]
    assert db.execute(select(TransportBooking)).scalar_one().distance_km == Decimal("115.46")


def test_booking_without_a_distance_is_refused(client, db, category):
    response = client.post("/transport/bookings", json=_payload(
        category, pickup_location="Unlisted Place", distance_km="50",
    ))
    assert response.status_code == 400
    assert "could not work out the distance" in response.json()["detail"]
    assert db.execute(select(TransportBooking)).first() is None


# --- Status errors ---

def _booking(db, category, **extra):
    row = TransportBooking(
        booking_reference=f"TR-{uuid4().hex[:8]}", vehicle_category_id=category.id,
        customer_name="Test Guest", customer_email="guest@example.com", customer_phone="+94000000000",
        pickup_location="Colombo", destination_location="Kandy", travel_date=date.today(), pickup_time=time(9, 0),
        base_fare=10, price_per_km=1, route_price=20, total_price=20, currency="USD", **extra,
    )
    db.add(row)
    db.commit()
    return row


def test_refused_status_change_returns_409(db, category):
    booking = _booking(db, category, booking_status="completed")
    with pytest.raises(HTTPException) as exc:
        TransportService(db).update_booking_status(booking.id, "pending")
    assert exc.value.status_code == 409
    assert "Cannot transition" in exc.value.detail


def test_failed_payment_capture_returns_502(db, category, monkeypatch):
    booking = _booking(db, category, booking_status="pending")

    def fail(*args, **kwargs):
        raise PaymentError(400, "Capture failed.")

    monkeypatch.setattr(payment_service, "capture_for_target", fail)
    with pytest.raises(HTTPException) as exc:
        TransportService(db).update_booking_status(booking.id, "confirmed")
    assert exc.value.status_code == 502
    assert exc.value.detail == "Capture failed."
    assert booking.booking_status == "pending"


def test_cancel_of_trip_under_way_returns_409(client, db, category):
    booking = _booking(db, category, booking_status="confirmed", assignment_status="en_route")
    response = client.post(
        f"/transport/bookings/{booking.booking_reference}/cancel", json={"email": "guest@example.com"}
    )
    assert response.status_code == 409
    assert "already under way" in response.json()["detail"]


# --- Backup distance estimate ---

@pytest.mark.parametrize("name", ["Wellawatte", "Gallery Cafe", "Kandyan Arts Centre", "fort", "eliya", ""])
def test_partial_words_do_not_match(name):
    assert resolve_location(name) is None


@pytest.mark.parametrize("name, key", [
    ("Ella", "ella"),
    ("Main Street, Ella.", "ella"),
    ("Colombo Fort, Colombo", "colombo fort"),
    ("Nuwara Eliya", "nuwara eliya"),
])
def test_whole_words_match(name, key):
    assert resolve_location(name) == KNOWN_LOCATIONS[key]


def test_two_different_places_in_one_name_do_not_match():
    assert resolve_location("Galle Road, Kandy") is None


def test_supplied_coordinates_are_used_before_names():
    by_name = estimate_distance_matrix("Colombo", "Kandy")
    by_coordinates = estimate_distance_matrix(
        "Wellawatte", "Somewhere", KNOWN_LOCATIONS["colombo"], KNOWN_LOCATIONS["kandy"]
    )
    assert by_coordinates == by_name


QUICK_PICKS = {
    "Colombo Bandaranaike Airport (CMB)": "cmb",
    "Colombo Fort / City Centre": "colombo fort",
    "Kandy City": "kandy",
    "Galle Fort / Beach": "galle fort",
    "Ella Town": "ella",
    "Negombo Beach / City": "negombo",
    "Bentota Beach Resort": "bentota",
    "Hikkaduwa Beach": "hikkaduwa",
    "Mirissa Beach": "mirissa",
    "Weligama Bay": "weligama",
    "Sigiriya Rock / Dambulla": "sigiriya",
    "Nuwara Eliya Town": "nuwara eliya",
    "Yala National Park": "yala national park",
}


@pytest.mark.parametrize("label, key", [
    *QUICK_PICKS.items(),
    ("Bandaranaike International Airport, Colombo", "cmb"),
    ("CMB Airport, Colombo", "cmb"),
    ("Katunayake Airport", "cmb"),
])
def test_quick_picks_and_airport_names_resolve(label, key):
    assert resolve_location(label) == KNOWN_LOCATIONS[key]


@pytest.mark.parametrize("ends", [("pickup", "destination"), ("pickup",), ("destination",)])
def test_local_estimate_with_coordinates(client, category, ends):
    kandy = {"pickup": "colombo fort", "destination": "kandy"}
    coords = {}
    for end in ends:
        coords[f"{end}_lat"], coords[f"{end}_lng"] = (str(v) for v in KNOWN_LOCATIONS[kandy[end]])
    names = {f"{end}_location": "Unlisted Place" for end in ends}
    assert _quote(client, **names, **coords)["distance_km"] == _quote(client)["distance_km"]


@pytest.mark.parametrize("field, value", [
    ("pickup_lat", "0"), ("pickup_lng", "1000"), ("destination_lat", "51.5"), ("destination_lng", "-0.1"),
])
@pytest.mark.parametrize("path", ["quote", "bookings"])
def test_coordinates_outside_sri_lanka_return_422(client, db, category, path, field, value):
    response = client.post(f"/transport/{path}", json=_payload(category, **{field: value}))
    assert response.status_code == 422, response.text
    error = response.json()["detail"][0]
    assert error["loc"] == ["body", field]
    assert error["msg"] == "Value error, Coordinates must be within Sri Lanka."
    assert db.execute(select(TransportBooking)).first() is None


# --- Cart ---

def test_cart_transfer_line_creates_no_transfer_booking(db, category):
    from app.schemas.booking_inquiry_schema import BookingInquiryCreate
    from app.services.booking_inquiry_service import BookingInquiryService

    data = BookingInquiryCreate.model_validate({
        "firstName": "Test", "lastName": "Guest", "email": "guest@example.com", "phone": "+94000000000",
        "nationality": "British", "numberOfTravelers": 2, "currency": "USD",
        "cartItems": [{
            "listingId": "transfer-sedan", "title": "Transfer", "travelDate": f"{WHEN['travel_date']}T09:00:00",
            "travelCount": 2, "price": 1, "baseCurrency": "USD",
        }],
    })
    assert BookingInquiryService(db).create_inquiry(data).reference
    assert db.execute(select(TransportBooking)).first() is None
