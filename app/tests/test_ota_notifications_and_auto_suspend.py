"""Comprehensive tests for OTA notifications, email bug fixes, and Booking.com-style
14-day overdue commission escalation, auto-suspension, and instant auto-reactivation.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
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


import app.models  # noqa: F401
from app.api import deps
from app.api.v1 import notifications as notifications_router
from app.config.database import get_db
from app.integrations.email_provider import email_provider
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
from app.models.stay import StayProperty
from app.models.user import User
from app.models.vendor_finance import (
    VendorCommissionSettlement,
    VendorCommissionSuspension,
    VendorLedgerEntry,
)
from app.services import ota_lifecycle_service as ota
from app.services import vendor_finance_service as finance_svc
from app.services.notification_service import NotificationService


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


def _seed_vendor_with_listings(db, email: str = "hotel@example.com"):
    admin = User(
        email=f"admin-{uuid4().hex[:6]}@tourceylon.com",
        full_name="Admin",
        country="Sri Lanka",
        role=UserRole.ADMIN,
        is_active=True,
    )
    vendor = User(
        email=email,
        full_name="Ocean Breeze Owner",
        company_name="Ocean Breeze Resort",
        country="Sri Lanka",
        role=UserRole.VENDOR,
        vendor_status="approved",
        is_active=True,
    )
    dest = Destination(
        name=f"Galle-{uuid4().hex[:6]}",
        destination_type=DestinationType.CITY,
        latitude=6.0535,
        longitude=80.2210,
    )
    db.add_all([admin, vendor, dest])
    db.flush()

    live_listing = Listing(
        vendor_id=vendor.id,
        destination_id=dest.id,
        listing_type=ListingType.HOTEL,
        title="Ocean Breeze Villa",
        slug=f"ocean-breeze-{uuid4().hex[:6]}",
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    draft_listing = Listing(
        vendor_id=vendor.id,
        destination_id=dest.id,
        listing_type=ListingType.HOTEL,
        title="Draft Expansion Wing",
        slug=f"draft-wing-{uuid4().hex[:6]}",
        status=ListingStatus.DRAFT,
        base_currency=CurrencyCode.LKR,
        is_active=False,
    )
    db.add_all([live_listing, draft_listing])
    db.flush()

    stay_prop = StayProperty(
        vendor_id=vendor.id,
        listing_id=live_listing.id,
        name="Ocean Breeze Villa",
        property_type="hotel",
        status="approved",
    )
    db.add(stay_prop)
    db.commit()
    return admin, vendor, live_listing, draft_listing, stay_prop


def test_notifications_endpoint_has_no_307_redirect_without_trailing_slash(db):
    user = User(
        email="guest@example.com",
        full_name="Test Guest",
        country="Sri Lanka",
        role=UserRole.TOURIST,
        is_active=True,
    )
    db.add(user)
    db.commit()

    app = FastAPI()
    app.include_router(notifications_router.router, prefix="/api/v1/notifications")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[deps.get_current_user] = lambda: user

    client = TestClient(app)
    resp = client.get("/api/v1/notifications?limit=20&offset=0", follow_redirects=False)
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == []
    assert body["unreadCount"] == 0


def test_commission_14_day_escalation_auto_suspend_and_auto_reactivate(db):
    admin, vendor, live_listing, draft_listing, stay_prop = _seed_vendor_with_listings(db)
    billed_at = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

    # Seed an unpaid LKR 12,000 Pay-at-Property commission entry (>= LKR 5,000 threshold)
    db.add(
        VendorLedgerEntry(
            vendor_id=vendor.id,
            currency="LKR",
            entry_type="onsite_commission_due",
            amount=Decimal("-12000.00"),
            gross_amount=Decimal("80000.00"),
            commission_rate=Decimal("15.00"),
            source_type="booking_inquiry",
            source_id=uuid4(),
            booking_reference="STY-OVERDUE1",
            available_at=billed_at,
            created_at=billed_at,
            description="Test Pay-at-Property commission due",
        )
    )
    db.commit()

    with (
        patch.object(email_provider, "send_vendor_commission_reminder_email", return_value=True) as mock_rem,
        patch.object(email_provider, "send_vendor_listings_auto_suspended_email", return_value=True) as mock_susp,
        patch.object(email_provider, "send_vendor_listings_reactivated_email", return_value=True) as mock_react,
    ):
        # Day 5: Too early -> 0 reminders, 0 suspensions
        res_d5 = ota.enforce_overdue_vendor_commissions(db, now=billed_at + timedelta(days=5))
        assert res_d5["reminders_sent"] == 0
        assert res_d5["warnings_sent"] == 0
        assert res_d5["vendors_suspended"] == []

        # Day 7: Friendly reminder fires ONCE (idempotent on second run!)
        res_d7_a = ota.enforce_overdue_vendor_commissions(db, now=billed_at + timedelta(days=7))
        res_d7_b = ota.enforce_overdue_vendor_commissions(db, now=billed_at + timedelta(days=7, hours=2))
        assert res_d7_a["reminders_sent"] == 1
        assert res_d7_b["reminders_sent"] == 0
        assert mock_rem.call_count == 1
        assert mock_rem.call_args.kwargs["is_final_warning"] is False

        # Day 12: Urgent 48h Final Warning fires ONCE
        res_d12_a = ota.enforce_overdue_vendor_commissions(db, now=billed_at + timedelta(days=12))
        res_d12_b = ota.enforce_overdue_vendor_commissions(db, now=billed_at + timedelta(days=12, hours=4))
        assert res_d12_a["warnings_sent"] == 1
        assert res_d12_b["warnings_sent"] == 0
        assert mock_rem.call_count == 2
        assert mock_rem.call_args.kwargs["is_final_warning"] is True

        # Day 15: Auto-suspends live_listing & stay_prop (draft_listing untouched!)
        res_d15 = ota.enforce_overdue_vendor_commissions(db, now=billed_at + timedelta(days=15))
        assert str(vendor.id) in res_d15["vendors_suspended"]
        assert mock_susp.call_count == 1

        db.refresh(live_listing)
        db.refresh(draft_listing)
        db.refresh(stay_prop)
        assert live_listing.is_active is False
        assert live_listing.status == ListingStatus.PUBLISHED
        assert draft_listing.is_active is False
        assert stay_prop.status == "suspended"

        # Vendor submits bank deposit slip -> Admin verifies -> INSTANT AUTO-REACTIVATION!
        settlement = finance_svc.submit_bank_deposit_settlement(
            db,
            vendor,
            currency="LKR",
            amount=Decimal("12000.00"),
            bank_reference="CEFT-REACT-001",
            transfer_date="2026-12-16",
        )
        finance_svc.review_bank_deposit_settlement(
            db,
            settlement.id,
            admin,
            approve=True,
            bank_reference="CEFT-REACT-001",
        )

        db.refresh(live_listing)
        db.refresh(draft_listing)
        db.refresh(stay_prop)
        assert live_listing.is_active is True
        assert stay_prop.status == "approved"
        assert draft_listing.is_active is False  # Draft was NEVER auto-published!
        assert mock_react.call_count == 1

        susp_row = db.query(VendorCommissionSuspension).filter_by(vendor_id=vendor.id).first()
        assert susp_row.status == "resolved"


def test_commission_below_5000_or_pending_slip_never_auto_suspends(db):
    _, vendor_small, live_small, _, _ = _seed_vendor_with_listings(db, "small@example.com")
    _, vendor_slip, live_slip, _, _ = _seed_vendor_with_listings(db, "slip@example.com")
    billed_at = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

    # Vendor 1: Only LKR 3,500 overdue (< LKR 5,000 threshold)
    db.add(
        VendorLedgerEntry(
            vendor_id=vendor_small.id,
            currency="LKR",
            entry_type="onsite_commission_due",
            amount=Decimal("-3500.00"),
            gross_amount=Decimal("23333.33"),
            commission_rate=Decimal("15.00"),
            source_type="booking_inquiry",
            source_id=uuid4(),
            booking_reference="STY-SMALL1",
            available_at=billed_at,
            created_at=billed_at,
        )
    )

    # Vendor 2: LKR 15,000 overdue, BUT has a submitted bank deposit slip waiting admin verification
    db.add(
        VendorLedgerEntry(
            vendor_id=vendor_slip.id,
            currency="LKR",
            entry_type="onsite_commission_due",
            amount=Decimal("-15000.00"),
            gross_amount=Decimal("100000.00"),
            commission_rate=Decimal("15.00"),
            source_type="booking_inquiry",
            source_id=uuid4(),
            booking_reference="STY-SLIP1",
            available_at=billed_at,
            created_at=billed_at,
        )
    )
    db.add(
        VendorCommissionSettlement(
            reference="SET-PEND1",
            vendor_id=vendor_slip.id,
            currency="LKR",
            amount=Decimal("15000.00"),
            method="bank_deposit",
            status="submitted",
            bank_reference="BANK-PEND-1",
        )
    )
    db.commit()

    with patch.object(email_provider, "send_vendor_listings_auto_suspended_email", return_value=True) as mock_susp:
        res = ota.enforce_overdue_vendor_commissions(db, now=billed_at + timedelta(days=20))
        assert res["vendors_suspended"] == []
        assert str(vendor_slip.id) in res["paused_for_pending_slip"]
        assert mock_susp.call_count == 0

    db.refresh(live_small)
    db.refresh(live_slip)
    assert live_small.is_active is True
    assert live_slip.is_active is True


def test_pre_arrival_and_post_checkout_review_sweep_is_idempotent_and_skips_no_shows(db):
    now = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    tomorrow = (now + timedelta(days=1)).date().isoformat()
    checkout_soon = (now + timedelta(days=3)).date().isoformat()
    past_start = (now - timedelta(days=4)).date().isoformat()
    past_end = (now - timedelta(days=2)).date().isoformat()

    upcoming_inq = BookingInquiry(
        reference="STY-UPCOMING",
        first_name="Alice",
        last_name="Walker",
        email="alice@example.com",
        phone="+44123456789",
        nationality="UK",
        number_of_travelers=2,
        cart_items=[{
            "listing_id": str(uuid4()),
            "title": "Sigiriya Lodge",
            "travel_date": tomorrow,
            "travel_date_end": checkout_soon,
            "travel_count": 1,
            "price": 25000,
            "base_currency": "LKR",
        }],
        subtotal=Decimal("50000.00"),
        total=Decimal("56000.00"),
        currency=CurrencyCode.LKR,
        payment_method=PaymentMethod.PAY_AT_PROPERTY,
        status=InquiryStatus.CONVERTED_TO_BOOKING,
    )
    completed_inq = BookingInquiry(
        reference="STY-COMPLETED",
        first_name="Bob",
        last_name="Smith",
        email="bob@example.com",
        phone="+44123456780",
        nationality="UK",
        number_of_travelers=2,
        cart_items=[{
            "listing_id": str(uuid4()),
            "title": "Galle Fort Villa",
            "travel_date": past_start,
            "travel_date_end": past_end,
            "travel_count": 1,
            "price": 30000,
            "base_currency": "LKR",
        }],
        subtotal=Decimal("60000.00"),
        total=Decimal("67200.00"),
        currency=CurrencyCode.LKR,
        payment_method=PaymentMethod.ONLINE,
        status=InquiryStatus.CONVERTED_TO_BOOKING,
    )
    noshow_inq = BookingInquiry(
        reference="STY-NOSHOW",
        first_name="Carl",
        last_name="Ghost",
        email="carl@example.com",
        phone="+44123456781",
        nationality="UK",
        number_of_travelers=2,
        cart_items=[{
            "listing_id": str(uuid4()),
            "title": "Galle Fort Villa",
            "travel_date": past_start,
            "travel_date_end": past_end,
            "travel_count": 1,
            "price": 30000,
            "base_currency": "LKR",
        }],
        subtotal=Decimal("60000.00"),
        total=Decimal("67200.00"),
        currency=CurrencyCode.LKR,
        payment_method=PaymentMethod.PAY_AT_PROPERTY,
        status=InquiryStatus.CONVERTED_TO_BOOKING,
        internal_notes="[NO-SHOW reported by partner]",
    )
    db.add_all([upcoming_inq, completed_inq, noshow_inq])
    db.commit()

    with (
        patch.object(email_provider, "send_pre_arrival_reminder_email", return_value=True) as mock_pre,
        patch.object(email_provider, "send_post_checkout_review_invite_email", return_value=True) as mock_rev,
    ):
        first = ota.run_booking_lifecycle_email_sweep(db, now=now)
        second = ota.run_booking_lifecycle_email_sweep(db, now=now + timedelta(minutes=15))

        assert first == {"pre_arrival_sent": 1, "review_invites_sent": 1}
        assert second == {"pre_arrival_sent": 0, "review_invites_sent": 0}
        assert mock_pre.call_count == 1
        assert mock_pre.call_args.kwargs["booking_reference"] == "STY-UPCOMING"
        assert mock_rev.call_count == 1
        assert mock_rev.call_args.kwargs["booking_reference"] == "STY-COMPLETED"


def test_confirmed_stay_bell_preview_copy_and_email_math(db):
    user = User(
        email="stayguest@example.com",
        full_name="Stay Guest",
        country="Sri Lanka",
        role=UserRole.TOURIST,
        is_active=True,
    )
    db.add(user)
    db.flush()

    inq = BookingInquiry(
        reference="STY-MATH1",
        first_name="Stay",
        last_name="Guest",
        email="stayguest@example.com",
        phone="+94770000000",
        nationality="Sri Lanka",
        number_of_travelers=4,
        cart_items=[{
            "listing_id": str(uuid4()),
            "title": "Payment Testing Resort",
            "type": "stay",
            "travel_date": "2026-12-25T09:00:00",
            "travel_date_end": "2026-12-27T11:00:00",
            "travel_count": 2,
            "passengers": 4,
            "variant_name": "2x Deluxe Room",
            "selected_rooms": [{"roomName": "Deluxe Room", "qty": 2, "price": 10000}],
            "price": 20000,
            "base_currency": "LKR",
        }],
        subtotal=Decimal("40000.00"),
        total=Decimal("44800.00"),
        currency=CurrencyCode.LKR,
        payment_method=PaymentMethod.PAY_AT_PROPERTY,
        status=InquiryStatus.CONVERTED_TO_BOOKING,
    )
    db.add(inq)
    db.commit()

    notif_svc = NotificationService(db)
    notif = notif_svc.create_booking_status_notification(inq, "converted_to_booking")
    assert notif is not None
    preview = notif_svc.get_confirmation_preview(notif.id, user)
    assert preview is not None
    notes_joined = " ".join(preview.important_notes).lower()
    assert "subject to availability" not in notes_joined
    assert "pickup location" not in notes_joined
    assert preview.support.get("phone") != "+94 77 123 4567"

    # Verify Stay customer email does NOT double-count 2 rooms (20,000 * 2 nights = 40,000, NOT 20,000 * 2 rooms = 40k for 1 night or 80k)
    from app.services.booking_inquiry_service import BookingInquiryService

    detailed = BookingInquiryService(db).get_inquiry_by_id(inq.id)
    captured = {}

    def _capture_smtp(msg):
        captured["subject"] = msg["Subject"]
        decoded_parts = []
        for part in msg.walk():
            raw = part.get_payload(decode=True)
            if raw:
                decoded_parts.append(raw.decode("utf-8", errors="replace"))
        captured["payload"] = "\n".join(decoded_parts)

    with (
        patch.object(email_provider, "smtp_configured", True),
        patch.object(email_provider, "email_from", "noreply@trt.lk"),
        patch.object(email_provider, "_send_message_smtp", side_effect=_capture_smtp),
    ):
        assert email_provider.send_booking_inquiry_customer_confirmation(detailed) is True

    assert "Booking Confirmed" in captured["subject"]
    assert "40,000.00 LKR" in captured["payload"]
    assert "2 nights" in captured["payload"]
    assert "TOTAL ESTIMATED" not in captured["payload"]
    assert "123-456-789" not in captured["payload"]
