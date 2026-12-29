from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import rate_limit


def _fake_request(headers=None, host="127.0.0.1"):
    return SimpleNamespace(
        headers={k.lower(): v for k, v in (headers or {}).items()},
        client=SimpleNamespace(host=host) if host else None,
    )


def test_get_client_ip_prefers_cloudflare_and_forwarded_headers():
    req = _fake_request(
        headers={
            "cf-connecting-ip": "203.0.113.55",
            "x-forwarded-for": "198.51.100.10, 10.0.0.1",
            "x-real-ip": "198.51.100.99",
        },
        host="127.0.0.1",
    )
    assert rate_limit.get_client_ip(req) == "203.0.113.55"

    req_xff = _fake_request(
        headers={"x-forwarded-for": "198.51.100.10, 10.0.0.1"},
        host="127.0.0.1",
    )
    assert rate_limit.get_client_ip(req_xff) == "198.51.100.10"

    req_real = _fake_request(headers={"x-real-ip": "198.51.100.99"}, host="127.0.0.1")
    assert rate_limit.get_client_ip(req_real) == "198.51.100.99"

    req_direct = _fake_request(host="192.0.2.4")
    assert rate_limit.get_client_ip(req_direct) == "192.0.2.4"


def test_event_day_venue_wifi_overrides_allow_burst_and_protect_single_email(monkeypatch):
    # Reset limiters so test is isolated
    rate_limit._otp_limiter._events.clear()
    rate_limit._public_booking_limiter._events.clear()

    monkeypatch.setenv("OTP_IP_RATE_LIMIT", "300")
    monkeypatch.setenv("OTP_EMAIL_RATE_LIMIT", "8")
    monkeypatch.setenv("PUBLIC_BOOKING_RATE_LIMIT", "250")

    venue_ip = "203.0.113.1"

    # 100 different attendees on the same venue Wi-Fi IP each make 3 OTP calls (300 total) -> allowed
    for i in range(100):
        for _ in range(3):
            rate_limit.enforce_otp_rate_limit(venue_ip, f"attendee{i}@example.com")

    # 301st call from same venue IP trips the 300/min cap
    with pytest.raises(HTTPException) as exc:
        rate_limit.enforce_otp_rate_limit(venue_ip, "attendee_overflow@example.com")
    assert exc.value.status_code == 429

    # Single email abuse is still capped at 8/min even from a fresh IP
    other_ip = "203.0.113.2"
    for _ in range(8):
        rate_limit.enforce_otp_rate_limit(other_ip, "spam@example.com")
    with pytest.raises(HTTPException) as exc2:
        rate_limit.enforce_otp_rate_limit(other_ip, "spam@example.com")
    assert exc2.value.status_code == 429

    # 250 public bookings from shared venue Wi-Fi IP succeed, 251st returns 429
    for _ in range(250):
        rate_limit.enforce_public_booking_rate_limit(venue_ip)
    with pytest.raises(HTTPException) as exc3:
        rate_limit.enforce_public_booking_rate_limit(venue_ip)
    assert exc3.value.status_code == 429
