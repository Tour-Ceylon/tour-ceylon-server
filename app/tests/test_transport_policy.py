"""Transfers: surcharges, sign-in to book, rate limits, Sri Lanka time, earnings, totals and slugs."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.api.deps import get_current_user
from app.core import local_time, rate_limit
from app.core.local_time import SRI_LANKA_TZ, sri_lanka_date
from app.models.enum import UserRole
from app.models.transportBooking import TransportBooking
from app.models.vehicleCategory import VehicleCategory
from app.payments.service import _get_target, calculate_cancellation_refund
from app.services import driver_trip_service
from app.services.driver_trip_service import DriverTripService
from app.tests.test_transport_dispatch import (  # noqa: F401  (fixtures)
    _user, admin, client, db, make_booking, make_driver, unassigned_emails,
)


@pytest.fixture(autouse=True)
def fresh_limiters():
    rate_limit._transport_lookup_limiter._events.clear()
    rate_limit._transport_cancel_limiter._events.clear()


@pytest.fixture(autouse=True)
def local_distance_only(monkeypatch):
    from app.integrations.geoapify import geoapify_routing_service
    from app.integrations.google_maps import google_maps_service
    from app.integrations.here_routing import here_routing_service

    async def nothing(*args, **kwargs):
        return None

    for provider in (google_maps_service, here_routing_service, geoapify_routing_service):
        monkeypatch.setattr(provider, "get_route_by_coordinates", nothing)
        monkeypatch.setattr(provider, "get_distance_matrix", nothing)


@pytest.fixture
def category(db):
    row = VehicleCategory(
        name="Sedan", slug="sedan", passenger_capacity=3, luggage_capacity=2, base_fare=Decimal("10"),
        price_per_km=Decimal("0.50"), minimum_fare=Decimal("15"), airport_surcharge=Decimal("7.50"),
        night_surcharge=Decimal("4.25"), currency="USD", is_active=True,
    )
    db.add(row)
    db.commit()
    return row


def _trip(pickup="Colombo Fort", destination="Kandy", at="09:00:00"):
    return {
        "pickup_location": pickup, "destination_location": destination,
        "travel_date": str(date.today() + timedelta(days=10)), "pickup_time": at,
    }


def _payload(category, **trip):
    return {
        "vehicle_category_id": str(category.id), "customer_name": "Test Guest",
        "customer_email": "guest@example.com", "customer_phone": "+94000000000",
        "passengers_count": 2, "luggage_count": 1, **_trip(**trip),
    }


@pytest.mark.parametrize("trip, extra", [
    ({"at": "21:59:00"}, "0"),
    ({"at": "22:00:00"}, "4.25"),
    ({"at": "05:59:00"}, "4.25"),
    ({"at": "06:00:00"}, "0"),
    ({"pickup": "Colombo AIRPORT (CMB)"}, "7.50"),
    ({"destination": "Bandaranaike Airport"}, "7.50"),
    ({"pickup": "Colombo Airport", "destination": "Kandy", "at": "23:00:00"}, "11.75"),
])
def test_surcharges_match_between_quote_and_booking(client, db, category, trip, extra):
    quote = client.post("/transport/quote", json=_trip(**trip)).json()["estimates"][0]
    assert Decimal(quote["surcharges"]) == Decimal(extra)
    assert Decimal(quote["total_price"]) == Decimal(quote["route_price"]) + Decimal(extra)

    response = client.post("/transport/bookings", json=_payload(category, **trip))
    assert response.status_code == 201, response.text
    saved = db.execute(select(TransportBooking)).scalar_one()
    assert saved.route_price == Decimal(quote["route_price"])
    assert saved.extra_charges == Decimal(extra)
    assert saved.total_price == Decimal(quote["total_price"]) == Decimal(response.json()["total_price"])


def test_unset_surcharges_count_as_zero(client, category, db):
    category.airport_surcharge = category.night_surcharge = None
    db.commit()
    quote = client.post("/transport/quote", json=_trip(pickup="Colombo Airport", at="23:00:00"))
    assert Decimal(quote.json()["estimates"][0]["surcharges"]) == 0


def test_booking_is_linked_to_the_signed_in_user(client, db, category, admin):
    response = client.post("/transport/bookings", json=_payload(category))
    assert response.status_code == 201, response.text
    assert db.execute(select(TransportBooking)).scalar_one().user_id == admin.id


def test_booking_requires_sign_in(client, db, category):
    del client.app.dependency_overrides[get_current_user]
    response = client.post("/transport/bookings", json=_payload(category))
    assert response.status_code == 401
    assert db.execute(select(TransportBooking)).first() is None
    assert client.post("/transport/quote", json=_trip()).status_code == 200


def test_new_references_are_long_and_old_ones_still_work(client, db, category):
    reference = client.post("/transport/bookings", json=_payload(category)).json()["booking_reference"]
    prefix, day, code = reference.split("-")
    assert (prefix, len(day), len(code)) == ("TR", 8, 12)
    assert code.isalnum() and code == code.upper()
    old = make_booking(db, booking_reference="TR-20260101-AB12")
    assert client.get(f"/transport/bookings/{old.booking_reference}").status_code == 200


@pytest.mark.parametrize("variable, call", [
    ("TRANSPORT_LOOKUP_RATE_LIMIT", lambda c, h: c.get("/transport/bookings/TR-NONE", headers=h)),
    ("TRANSPORT_CANCEL_RATE_LIMIT", lambda c, h: c.post(
        "/transport/bookings/TR-NONE/cancel", json={"email": "guest@example.com"}, headers=h)),
])
def test_lookup_and_cancel_are_limited_per_address(client, monkeypatch, variable, call):
    monkeypatch.setenv(variable, "3")
    first = {"x-forwarded-for": "203.0.113.1"}
    assert [call(client, first).status_code for _ in range(4)] == [404, 404, 404, 429]
    assert call(client, first).json() == {"detail": "Rate limit exceeded. Please retry in a moment."}
    assert call(client, {"x-forwarded-for": "203.0.113.2"}).status_code == 404
    assert client.get("/transport/bookings/me").status_code == 200


LIMITED_CALLS = [
    ("TRANSPORT_LOOKUP_RATE_LIMIT", lambda c, h: c.get("/transport/bookings/TR-NONE", headers=h)),
    ("TRANSPORT_CANCEL_RATE_LIMIT", lambda c, h: c.post(
        "/transport/bookings/TR-NONE/cancel", json={"email": "guest@example.com"}, headers=h)),
]


def _via_proxy(customer, secret="test-proxy-secret"):
    headers = {"x-forwarded-for": "203.0.113.9", "x-client-ip": customer}
    if secret is not None:
        headers["x-proxy-secret"] = secret
    return headers


@pytest.mark.parametrize("variable, call", LIMITED_CALLS)
def test_trusted_proxy_limits_each_customer_separately(client, monkeypatch, variable, call):
    monkeypatch.setenv(variable, "1")
    monkeypatch.setenv("PROXY_SHARED_SECRET", "test-proxy-secret")
    assert call(client, _via_proxy("198.51.100.1")).status_code == 404
    assert call(client, _via_proxy("198.51.100.1")).status_code == 429
    assert call(client, _via_proxy("198.51.100.2")).status_code == 404


@pytest.mark.parametrize("configured, sent", [
    ("test-proxy-secret", "wrong"),
    ("test-proxy-secret", None),
    ("test-proxy-secret", "wr\u00f6ng".encode()),
    (None, "test-proxy-secret"),
    ("", ""),
])
@pytest.mark.parametrize("variable, call", LIMITED_CALLS)
def test_client_ip_header_is_ignored_without_the_secret(client, monkeypatch, variable, call, configured, sent):
    monkeypatch.setenv(variable, "1")
    if configured is None:
        monkeypatch.delenv("PROXY_SHARED_SECRET", raising=False)
    else:
        monkeypatch.setenv("PROXY_SHARED_SECRET", configured)
    assert call(client, _via_proxy("198.51.100.1", sent)).status_code == 404
    assert call(client, _via_proxy("198.51.100.2", sent)).status_code == 429


@pytest.mark.parametrize("customer", ["", "   ", "1" * 46])
def test_unusable_client_ip_falls_back_to_the_connection(monkeypatch, customer):
    monkeypatch.setenv("PROXY_SHARED_SECRET", "test-proxy-secret")
    request = SimpleNamespace(headers=_via_proxy(customer), client=None)
    assert rate_limit.get_proxied_client_ip(request) == "203.0.113.9"


def test_non_ascii_secret_is_matched(monkeypatch):
    monkeypatch.setenv("PROXY_SHARED_SECRET", "s\u00e9cret")
    # Header values arrive latin-1 decoded.
    headers = _via_proxy("198.51.100.1", "s\u00e9cret".encode().decode("latin-1"))
    request = SimpleNamespace(headers=headers, client=None)
    assert rate_limit.get_proxied_client_ip(request) == "198.51.100.1"


@pytest.mark.parametrize("configured, expected", [
    (" test-proxy-secret\r\n", "198.51.100.1"),
    ("  \n", "203.0.113.9"),
])
def test_configured_secret_is_trimmed(monkeypatch, configured, expected):
    monkeypatch.setenv("PROXY_SHARED_SECRET", configured)
    request = SimpleNamespace(headers=_via_proxy("198.51.100.1"), client=None)
    assert rate_limit.get_proxied_client_ip(request) == expected


def _freeze(monkeypatch, moment):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment if tz is None else moment.astimezone(tz)

    monkeypatch.setattr(local_time, "datetime", Frozen)


def test_past_pickup_date_is_judged_in_sri_lanka_time(client, category, monkeypatch):
    # 19:00 UTC on 9 June is already 10 June in Sri Lanka.
    _freeze(monkeypatch, datetime(2030, 6, 9, 19, 0, tzinfo=timezone.utc))
    past = client.post("/transport/bookings", json={**_payload(category), "travel_date": "2030-06-09"})
    assert past.status_code == 400
    assert "already passed" in past.json()["detail"]
    today = client.post("/transport/bookings", json={**_payload(category), "travel_date": "2030-06-10"})
    assert today.status_code == 201, today.text


def test_pickup_time_is_sri_lanka_time(db):
    booking = make_booking(db, travel_date=date(2030, 6, 10), pickup_time=time(10, 0))
    start = _get_target("transport_booking").service_start_at(booking)
    assert start == datetime(2030, 6, 10, 4, 30, tzinfo=timezone.utc)
    # 25 hours before the time read as UTC is only 19.5 hours before the real pickup.
    _, policy = calculate_cancellation_refund(Decimal("20"), start, now=datetime(2030, 6, 9, 9, 0, tzinfo=timezone.utc))
    assert policy == "cancelled_within_24h_50pct"


def test_naive_datetimes_are_read_as_utc():
    assert sri_lanka_date(datetime(2030, 6, 9, 18, 29)) == date(2030, 6, 9)
    assert sri_lanka_date(datetime(2030, 6, 9, 18, 30)) == date(2030, 6, 10)


def test_earnings_count_only_trips_completed_in_the_period(db, monkeypatch):
    today = date(2030, 6, 30)
    monkeypatch.setattr(driver_trip_service, "sri_lanka_today", lambda: today)
    driver = make_driver(db)

    def trip(fare, travel, completed=None, assignment="completed"):
        responded = datetime.combine(completed[0], completed[1], tzinfo=SRI_LANKA_TZ) if completed else None
        make_booking(
            db, driver_id=driver.id, booking_status="completed", assignment_status=assignment,
            total_price=Decimal(fare), travel_date=travel,
            driver_responded_at=responded.astimezone(timezone.utc) if responded else None,
        )

    # Just after midnight in Sri Lanka, still the previous day in UTC.
    trip("1", today - timedelta(days=1), (today, time(0, 30)))
    trip("2", today, (today - timedelta(days=1), time(23, 30)))
    trip("4", today, (today - timedelta(days=6), time(12, 0)))
    trip("8", today, (today - timedelta(days=7), time(12, 0)))
    trip("16", today, (today - timedelta(days=30), time(12, 0)))
    # Completed by an admin: the acknowledgement time is ignored in favour of the trip date.
    trip("32", today - timedelta(days=3), (today, time(8, 0)), assignment="acknowledged")
    trip("64", today + timedelta(days=1), assignment="assigned")

    service = DriverTripService(db)
    totals = {}
    for period in ("today", "week", "month"):
        result = service.get_earnings(driver.user_id, period)
        assert sum(day.earnings for day in result.daily_breakdown) == result.total_earnings
        totals[period] = (result.total_earnings, result.trip_count)
        if period == "week":
            by_day = {day.date: day.earnings for day in result.daily_breakdown if day.earnings}
    assert totals == {"today": (1, 1), "week": (39, 4), "month": (47, 5)}
    assert by_day == {
        "2030-06-30": 1, "2030-06-29": 2, "2030-06-27": 32, "2030-06-24": 4,
    }


def test_airport_trip_count_covers_all_bookings(client, db):
    make_booking(db, pickup_location="Colombo AIRPORT")
    make_booking(db, destination_location="cmb arrivals", booking_status="cancelled")
    make_booking(db, pickup_location="CMB Airport", destination_location="Mattala Airport")
    make_booking(db)
    for params in ({}, {"booking_status": "pending", "per_page": 1}, {"search": "nothing matches"}):
        assert client.get("/admin/transport-bookings", params=params).json()["airport_trip_count"] == 3


def _category_body(slug):
    return {
        "name": "Van", "slug": slug, "passenger_capacity": 6, "luggage_capacity": 6, "base_fare": "10",
        "price_per_km": "1", "minimum_fare": "10", "airport_surcharge": "0", "night_surcharge": "0",
        "currency": "USD",
    }


def test_duplicate_slug_returns_409(client, category):
    taken = {"detail": "A vehicle category with this slug already exists. Please choose another slug."}
    created = client.post("/admin/transport/categories", json=_category_body("sedan"))
    assert (created.status_code, created.json()) == (409, taken)

    van = client.post("/admin/transport/categories", json=_category_body("van"))
    assert van.status_code == 201, van.text
    url = f"/admin/transport/categories/{van.json()['id']}"
    updated = client.patch(url, json={"slug": "sedan"})
    assert (updated.status_code, updated.json()) == (409, taken)
    assert client.patch(url, json={"slug": "van", "name": "Large Van"}).status_code == 200


@pytest.mark.parametrize("method", ["create", "update"])
def test_other_save_errors_carry_no_database_text(client, category, monkeypatch, method):
    from app.services.transport_service import TransportService

    def fail(*args, **kwargs):
        raise RuntimeError("table-detail")

    monkeypatch.setattr(TransportService, f"{method}_category", fail)
    if method == "create":
        response = client.post("/admin/transport/categories", json=_category_body("van"))
    else:
        response = client.patch(f"/admin/transport/categories/{category.id}", json={"name": "Van"})
    assert response.status_code == 500
    assert response.json() == {"detail": f"Failed to {method} vehicle category"}
