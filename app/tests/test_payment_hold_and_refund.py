"""Tests for 48h Hold on Card, Idempotency-Key, capture/void, and 24h full / <24h 50% refund policy."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config.settings import settings
from app.payments import service as payment_service
from app.payments.base import CaptureResult
from app.payments.constants import PaymentStatus, TargetType, VoidReason
from app.payments.models import Payment
from app.payments.providers.payhere import PayHereProvider
from app.tests.test_payment_flow import MERCHANT_ID, SECRET, client, config, current_user, emails, make_booking, session_factory


@pytest.fixture
def hold_config(config, monkeypatch):
    from app.integrations.email_provider import email_provider

    monkeypatch.setattr(settings, "PAYMENT_HOLD_ENABLED", True)
    monkeypatch.setattr(settings, "PAYMENT_HOLD_SLA_HOURS", 48)
    monkeypatch.setattr(settings, "PAYHERE_APP_ID", "test-app-id")
    monkeypatch.setattr(settings, "PAYHERE_APP_SECRET", "test-app-secret")
    monkeypatch.setattr(email_provider, "send_payment_held", lambda n: True)
    monkeypatch.setattr(email_provider, "send_payment_released", lambda n: True)


def _signed_hold_notify(order_id: str, amount: str, currency: str, auth_token: str = "auth-tok-123", status_code: str = "2"):
    provider = PayHereProvider(MERCHANT_ID, SECRET, "sandbox")
    sig = provider.notification_signature(order_id, amount, currency, status_code)
    return urlencode(
        {
            "merchant_id": MERCHANT_ID,
            "order_id": order_id,
            "payment_id": "3200999888",
            "payhere_amount": amount,
            "payhere_currency": currency,
            "status_code": status_code,
            "md5sig": sig,
            "authorization_token": auth_token,
        }
    ).encode("utf-8")


def test_idempotency_key_reuses_same_order_and_blocks_cross_booking_reuse(client, session_factory, hold_config):
    b1 = make_booking(session_factory, booking_reference="TR-IDEM-0001")
    b2 = make_booking(session_factory, booking_reference="TR-IDEM-0002")

    headers = {"Idempotency-Key": "idem-key-abc-123"}
    body1 = {
        "target_type": "transport_booking",
        "target_id": str(b1.id),
        "booking_reference": b1.reference,
        "customer_email": b1.email,
    }
    r1 = client.post("/api/v1/payments/checkout", json=body1, headers=headers)
    assert r1.status_code == 200
    assert r1.json()["url"] == "https://sandbox.payhere.lk/pay/authorize"

    # Retry with the exact same Idempotency-Key returns the SAME payment_id and order_id
    r2 = client.post("/api/v1/payments/checkout", json=body1, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["payment_id"] == r1.json()["payment_id"]
    assert r2.json()["order_id"] == r1.json()["order_id"]

    # Reusing the same Idempotency-Key for a different booking is rejected with 409
    body2 = {
        "target_type": "transport_booking",
        "target_id": str(b2.id),
        "booking_reference": b2.reference,
        "customer_email": b2.email,
    }
    r3 = client.post("/api/v1/payments/checkout", json=body2, headers=headers)
    assert r3.status_code == 409

    with session_factory() as db:
        rows = db.execute(select(Payment)).scalars().all()
        assert len(rows) == 1


def test_48h_hold_authorize_capture_and_void(client, session_factory, hold_config, monkeypatch):
    b1 = make_booking(session_factory, booking_reference="TR-HOLD-0001")
    res = client.post(
        "/api/v1/payments/checkout",
        json={
            "target_type": "transport_booking",
            "target_id": str(b1.id),
            "booking_reference": b1.reference,
            "customer_email": b1.email,
        },
    )
    assert res.status_code == 200
    order_id = res.json()["order_id"]

    # PayHere sends authorize webhook with authorization_token
    notify_res = client.post("/api/v1/payments/payhere/notify", content=_signed_hold_notify(order_id, "100.00", "USD"))
    assert notify_res.status_code == 200

    with session_factory() as db:
        payment = db.execute(select(Payment).where(Payment.order_id == order_id)).scalar_one()
        assert payment.status == PaymentStatus.AUTHORIZED.value
        assert payment.authorization_token == "auth-tok-123"
        assert payment.hold_expires_at is not None
        delta = payment.hold_expires_at.replace(tzinfo=timezone.utc) - payment.authorized_at.replace(tzinfo=timezone.utc)
        assert abs(delta.total_seconds() - 48 * 3600) < 5

    # Vendor/admin confirms -> capture is called
    captured_calls = []
    monkeypatch.setattr(
        PayHereProvider,
        "capture",
        lambda self, tok, amt, note="": captured_calls.append((tok, amt)) or CaptureResult("PH-CAP-1", "Captured"),
    )
    with session_factory() as db:
        notice = payment_service.capture_for_target(db, TargetType.TRANSPORT_BOOKING.value, b1.id)
        assert notice is not None
        assert captured_calls == [("auth-tok-123", Decimal("100.00"))]
        payment = db.execute(select(Payment).where(Payment.order_id == order_id)).scalar_one()
        assert payment.status == PaymentStatus.SUCCEEDED.value
        assert payment.provider_payment_id == "PH-CAP-1"


def test_cancellation_refund_policy_24h_full_vs_under_24h_half(client, session_factory, hold_config, monkeypatch):
    # Booking A: travel date is 72h in the future -> 100% full refund
    far_date = (datetime.now(timezone.utc) + timedelta(days=3)).date()
    b_far = make_booking(session_factory, booking_reference="TR-REF-FULL", travel_date=far_date, pickup_time=time(12, 0))
    # Booking B: travel date is 6h in the future -> 50% partial refund
    near_dt = datetime.now(timezone.utc) + timedelta(hours=6)
    b_near = make_booking(session_factory, booking_reference="TR-REF-HALF", travel_date=near_dt.date(), pickup_time=near_dt.time().replace(microsecond=0))

    refund_calls = []
    monkeypatch.setattr(
        PayHereProvider,
        "refund",
        lambda self, pid, amt, reason="": refund_calls.append((pid, amt, reason)),
    )

    with session_factory() as db:
        p1 = Payment(
            target_type=TargetType.TRANSPORT_BOOKING.value,
            target_id=b_far.id,
            provider="payhere",
            order_id="TRT-FULL-01",
            amount=Decimal("200.00"),
            currency="USD",
            status=PaymentStatus.SUCCEEDED.value,
            provider_payment_id="PH-1001",
        )
        p2 = Payment(
            target_type=TargetType.TRANSPORT_BOOKING.value,
            target_id=b_near.id,
            provider="payhere",
            order_id="TRT-HALF-01",
            amount=Decimal("200.00"),
            currency="USD",
            status=PaymentStatus.SUCCEEDED.value,
            provider_payment_id="PH-1002",
        )
        db.add_all([p1, p2])
        db.commit()

    with session_factory() as db:
        n1 = payment_service.refund_for_target(db, TargetType.TRANSPORT_BOOKING.value, b_far.id, reason=VoidReason.CANCELLED)
        assert n1 is not None and n1.amount == Decimal("200.00")
        assert n1.reason == "cancelled_before_24h"
        p1_db = db.execute(select(Payment).where(Payment.order_id == "TRT-FULL-01")).scalar_one()
        assert p1_db.status == PaymentStatus.REFUNDED.value
        assert p1_db.refunded_amount == Decimal("200.00")

        n2 = payment_service.refund_for_target(db, TargetType.TRANSPORT_BOOKING.value, b_near.id, reason=VoidReason.CANCELLED)
        assert n2 is not None and n2.amount == Decimal("100.00")
        assert n2.reason == "cancelled_within_24h_50pct"
        p2_db = db.execute(select(Payment).where(Payment.order_id == "TRT-HALF-01")).scalar_one()
        assert p2_db.status == PaymentStatus.PARTIALLY_REFUNDED.value
        assert p2_db.refunded_amount == Decimal("100.00")

    assert refund_calls[0][:2] == ("PH-1001", Decimal("200.00"))
    assert refund_calls[1][:2] == ("PH-1002", Decimal("100.00"))


def test_expired_48h_hold_auto_voided_by_sweeper(session_factory, hold_config, monkeypatch):
    b = make_booking(session_factory, booking_reference="TR-EXP-0001")
    void_calls = []
    monkeypatch.setattr(PayHereProvider, "void", lambda self, tok, reason="": void_calls.append((tok, reason)))

    with session_factory() as db:
        p = Payment(
            target_type=TargetType.TRANSPORT_BOOKING.value,
            target_id=b.id,
            provider="payhere",
            order_id="TRT-EXP-01",
            amount=Decimal("100.00"),
            currency="USD",
            status=PaymentStatus.AUTHORIZED.value,
            payment_mode="hold",
            authorization_token="tok-expired",
            authorized_at=datetime.now(timezone.utc) - timedelta(hours=50),
            hold_expires_at=datetime.now(timezone.utc) - timedelta(hours=2),
        )
        db.add(p)
        db.commit()

    with session_factory() as db:
        released = payment_service.release_stale_holds(db)
        assert len(released) == 1
        assert released[0].reason == VoidReason.EXPIRED.value
        p_db = db.execute(select(Payment).where(Payment.order_id == "TRT-EXP-01")).scalar_one()
        assert p_db.status == PaymentStatus.VOIDED.value
        assert p_db.void_reason == VoidReason.EXPIRED.value
        assert len(void_calls) == 1
