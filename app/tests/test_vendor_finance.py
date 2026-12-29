"""Unit & integration tests for Vendor Finance:
1. Online booking capture -> +85% Pending (Escrow) -> unlocks to Available after Check-In + 24h
2. On-site (Pay at Property) collection -> -15% Commission Owed -> auto-offset against online earnings
3. Vendor PayHere commission settlement -> PayHere webhook clears balance to 0 (idempotent)
4. Vendor Bank Deposit receipt -> Admin verifies & approves -> clears balance to 0
5. Admin CEFT Payout -> debits available balance, blocks over-payout, records bank reference
6. Refund reversal -> reverses vendor's 85% share proportionally on 100% / 50% refund
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from fastapi import HTTPException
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

from app.models.admin_dashboard import AdminSettings
from app.models.base import Base
from app.models.booking import Booking
from app.models.bookingInquiry import BookingInquiry
from app.models.destination import Destination
from app.models.enum import CurrencyCode, InquiryStatus, ListingStatus, ListingType, PaymentMethod, UserRole
from app.models.listing import Listing
from app.models.notification import ClientNotification
from app.models.stay import StayBooking, StayProperty
from app.models.user import User
from app.models.vendor_finance import (
    VendorBankAccount,
    VendorCommissionSettlement,
    VendorLedgerEntry,
    VendorPayout,
)
from app.payments.models import Payment
from app.services import vendor_finance_service as svc


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[
            AdminSettings.__table__,
            User.__table__,
            Destination.__table__,
            Listing.__table__,
            StayProperty.__table__,
            Booking.__table__,
            StayBooking.__table__,
            BookingInquiry.__table__,
            ClientNotification.__table__,
            Payment.__table__,
            VendorBankAccount.__table__,
            VendorLedgerEntry.__table__,
            VendorPayout.__table__,
            VendorCommissionSettlement.__table__,
        ],
    )
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


def _make_vendor_and_listing(db):
    vendor = User(
        id=uuid.uuid4(),
        email=f"vendor-{uuid.uuid4().hex[:6]}@example.com",
        full_name="Ella Eco Resort",
        role=UserRole.VENDOR,
    )
    admin = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex[:6]}@example.com",
        full_name="TRT Admin",
        role=UserRole.ADMIN,
    )
    db.add_all([vendor, admin])
    db.flush()

    listing = Listing(
        id=uuid.uuid4(),
        destination_id=uuid.uuid4(),
        vendor_id=vendor.id,
        title="Misty Ridge Villa",
        slug=f"misty-ridge-{uuid.uuid4().hex[:6]}",
        listing_type=ListingType.HOTEL,
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
        is_active=True,
    )
    db.add(listing)
    db.commit()
    return vendor, admin, listing


def _make_inquiry(db, listing, *, payment_method=PaymentMethod.ONLINE, total=Decimal("10000.00"), status=InquiryStatus.CONVERTED_TO_BOOKING):
    inq = BookingInquiry(
        id=uuid.uuid4(),
        reference=f"STY-{uuid.uuid4().hex[:8].upper()}",
        first_name="Guest",
        last_name="One",
        email="guest@example.com",
        phone="+94771234567",
        nationality="Sri Lanka",
        number_of_travelers=2,
        subtotal=total,
        total=total,
        currency=CurrencyCode.LKR,
        payment_method=payment_method,
        status=status,
        cart_items=[
            {
                "listing_id": str(listing.id),
                "title": listing.title,
                "price": float(total),
                "travel_count": 1,
                "base_currency": "LKR",
            }
        ],
    )
    db.add(inq)
    db.commit()
    return inq


def test_online_earning_escrow_and_idempotency(db):
    vendor, _, listing = _make_vendor_and_listing(db)
    inq = _make_inquiry(db, listing, payment_method=PaymentMethod.ONLINE, total=Decimal("10000.00"))

    # Future check-in (+5 days) -> stays in Pending (Escrow)
    future_start = datetime.now(timezone.utc) + timedelta(days=5)
    entries = svc.record_online_booking_earning(db, inq, Decimal("10000.00"), "LKR", service_start_at=future_start)
    db.commit()
    assert len(entries) == 1
    assert entries[0].amount == Decimal("8500.00")

    # Calling again is 100% idempotent (no duplicate row)
    svc.record_online_booking_earning(db, inq, Decimal("10000.00"), "LKR", service_start_at=future_start)
    db.commit()
    assert db.query(VendorLedgerEntry).count() == 1

    bal = svc.get_vendor_balances(db, vendor.id)["LKR"]
    assert bal["pending_escrow"] == 8500.0
    assert bal["available_for_payout"] == 0.0
    assert bal["commission_owed"] == 0.0

    # Once available_at passes (Check-In + 24h), escrow automatically becomes Available for Payout
    entries[0].available_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.commit()
    bal2 = svc.get_vendor_balances(db, vendor.id)["LKR"]
    assert bal2["pending_escrow"] == 0.0
    assert bal2["available_for_payout"] == 8500.0


def test_onsite_collection_auto_offset_and_payout(db):
    vendor, admin, listing = _make_vendor_and_listing(db)

    # 1) Online booking already past check-in -> +8,500 available
    inq_online = _make_inquiry(db, listing, payment_method=PaymentMethod.ONLINE, total=Decimal("10000.00"))
    past_start = datetime.now(timezone.utc) - timedelta(days=2)
    svc.record_online_booking_earning(db, inq_online, Decimal("10000.00"), "LKR", service_start_at=past_start)
    db.commit()

    # 2) Pay-at-Property booking marked Paid On Site -> -1,500 commission due
    inq_cash = _make_inquiry(db, listing, payment_method=PaymentMethod.PAY_AT_PROPERTY, total=Decimal("10000.00"))
    svc.record_onsite_collection(db, inq_cash)

    # Auto-offset: 8,500 - 1,500 = 7,000 available for payout!
    bal = svc.get_vendor_balances(db, vendor.id)["LKR"]
    assert bal["available_for_payout"] == 7000.0
    assert bal["commission_owed"] == 0.0

    # 3) Save bank account & test over-payout guard + valid CEFT payout
    svc.upsert_vendor_bank_account(
        db,
        vendor.id,
        {
            "bank_name": "Commercial Bank",
            "branch_name": "Ella",
            "account_holder_name": "Ella Eco Resort Pvt Ltd",
            "account_number": "1000998877",
        },
    )
    with pytest.raises(HTTPException):
        svc.create_admin_payout(db, vendor_id=vendor.id, currency="LKR", amount=Decimal("7500.00"))

    payout = svc.create_admin_payout(db, vendor_id=vendor.id, currency="LKR", amount=Decimal("7000.00"))
    assert payout.bank_snapshot["bank_name"] == "Commercial Bank"

    svc.mark_payout_paid(db, payout.id, admin, bank_reference="CEFT-20261203-001")
    bal_after = svc.get_vendor_balances(db, vendor.id)["LKR"]
    assert bal_after["available_for_payout"] == 0.0
    assert bal_after["total_paid_out"] == 7000.0


def test_vendor_commission_settlement_payhere_and_bank_deposit(db):
    vendor, admin, listing = _make_vendor_and_listing(db)

    # Two Pay-at-Property bookings -> owes 3,000 LKR commission
    inq1 = _make_inquiry(db, listing, payment_method=PaymentMethod.PAY_AT_PROPERTY, total=Decimal("10000.00"))
    inq2 = _make_inquiry(db, listing, payment_method=PaymentMethod.PAY_AT_PROPERTY, total=Decimal("10000.00"))
    svc.record_onsite_collection(db, inq1)
    svc.record_onsite_collection(db, inq2)

    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["commission_owed"] == 3000.0

    # Settle 1,500 via PayHere online
    ph_set = svc.create_payhere_commission_settlement(db, vendor, currency="LKR", amount=Decimal("1500.00"))
    svc.mark_payhere_settlement_paid(db, ph_set)
    db.commit()
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["commission_owed"] == 1500.0

    # Settle remaining 1,500 via Bank Deposit receipt -> Admin approves
    dep_set = svc.submit_bank_deposit_settlement(
        db,
        vendor,
        currency="LKR",
        amount=Decimal("1500.00"),
        bank_reference="SLIP-998877",
        receipt_url="https://example.com/slip.jpg",
    )
    assert dep_set.status == "submitted"
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["commission_owed"] == 1500.0  # Not credited until verified!

    svc.review_bank_deposit_settlement(db, dep_set.id, admin, approve=True, notes="Verified on Sampath statement")
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["commission_owed"] == 0.0
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["available_for_payout"] == 0.0


def test_refund_reversal_adjusts_vendor_balance(db):
    vendor, _, listing = _make_vendor_and_listing(db)
    inq = _make_inquiry(db, listing, payment_method=PaymentMethod.ONLINE, total=Decimal("10000.00"))
    past_start = datetime.now(timezone.utc) - timedelta(days=2)
    svc.record_online_booking_earning(db, inq, Decimal("10000.00"), "LKR", service_start_at=past_start)
    db.commit()
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["available_for_payout"] == 8500.0

    # 50% late cancellation refund (5,000 refunded -> vendor share reversed by 4,250)
    svc.record_online_booking_refund(db, inq, Decimal("5000.00"), "LKR")
    db.commit()
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["available_for_payout"] == 4250.0


def test_admin_can_preview_vendor_summary_and_vendors_stay_isolated(db):
    from app.api.v1.finance import get_vendor_finance_summary

    vendor, admin, listing = _make_vendor_and_listing(db)
    other_vendor = User(
        id=uuid.uuid4(),
        email="other-vendor@example.com",
        full_name="Other Vendor",
        role=UserRole.VENDOR,
    )
    db.add(other_vendor)
    db.commit()

    inq = _make_inquiry(db, listing, payment_method=PaymentMethod.ONLINE, total=Decimal("10000.00"))
    past_start = datetime.now(timezone.utc) - timedelta(days=2)
    svc.record_online_booking_earning(db, inq, Decimal("10000.00"), "LKR", service_start_at=past_start)
    db.commit()

    # 1. Admin inspecting the vendor's listing sees the vendor's ledger in read-only preview mode
    admin_preview = get_vendor_finance_summary(
        limit=50, vendor_id=None, listing_id=listing.id, current_user=admin, db=db
    )
    assert admin_preview["viewing_vendor"]["id"] == str(vendor.id)
    assert admin_preview["viewing_vendor"]["is_admin_preview"] is True
    assert admin_preview["balances"]["LKR"]["available_for_payout"] == 8500.0
    assert len(admin_preview["ledger"]) == 1

    # 2. Vendor inspecting their own account sees their own ledger (is_admin_preview=False)
    vendor_self = get_vendor_finance_summary(
        limit=50, vendor_id=None, listing_id=listing.id, current_user=vendor, db=db
    )
    assert vendor_self["viewing_vendor"]["id"] == str(vendor.id)
    assert vendor_self["viewing_vendor"]["is_admin_preview"] is False
    assert vendor_self["balances"]["LKR"]["available_for_payout"] == 8500.0

    # 3. Another vendor passing vendor_id is strictly blocked with 403
    with pytest.raises(HTTPException) as exc:
        get_vendor_finance_summary(
            limit=50, vendor_id=vendor.id, listing_id=None, current_user=other_vendor, db=db
        )
    assert exc.value.status_code == 403

    # 4. Another vendor passing listing_id still only ever sees their own empty ledger
    other_res = get_vendor_finance_summary(
        limit=50, vendor_id=None, listing_id=listing.id, current_user=other_vendor, db=db
    )
    assert other_res["viewing_vendor"]["id"] == str(other_vendor.id)
    assert other_res["viewing_vendor"]["is_admin_preview"] is False
    assert other_res["balances"] == {}
    assert other_res["ledger"] == []


def test_finance_slip_folders_duplicate_guards_and_verified_amount(db):
    from app.integrations.storage import build_finance_slip_key

    vendor, admin, listing = _make_vendor_and_listing(db)

    # 1. Incoming & outgoing R2 key prefixes ("folders") are strictly separated by direction + YYYY-MM + vendor_id
    dt = datetime(2026, 12, 14, tzinfo=timezone.utc)
    incoming_key = build_finance_slip_key("incoming", vendor.id, "pdf", when=dt)
    outgoing_key = build_finance_slip_key("outgoing", vendor.id, "pdf", when=dt)
    incoming_folder = incoming_key.rsplit("/", 1)[0]
    outgoing_folder = outgoing_key.rsplit("/", 1)[0]
    assert incoming_folder.endswith(f"/finance-slips/incoming/2026-12/{vendor.id}")
    assert outgoing_folder.endswith(f"/finance-slips/outgoing/2026-12/{vendor.id}")
    assert incoming_folder != outgoing_folder
    assert incoming_key.endswith(".pdf") and incoming_key != build_finance_slip_key("incoming", vendor.id, "pdf", when=dt)

    # Create LKR 1,500 owed commission
    inq = _make_inquiry(db, listing, payment_method=PaymentMethod.PAY_AT_PROPERTY, total=Decimal("10000.00"))
    svc.record_onsite_collection(db, inq)
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["commission_owed"] == 1500.0

    # 2. Submit incoming bank deposit slip with transfer_date & SHA-256 fingerprint
    slip_hash = "a" * 64
    dep1 = svc.submit_bank_deposit_settlement(
        db,
        vendor,
        currency="LKR",
        amount=Decimal("1500.00"),
        bank_reference="CEFT-20261214-001",
        transfer_date="2026-12-14",
        receipt_url="https://res.cloudinary.com/demo/image/upload/v1/finance-slips/incoming/2026-12/slip1.png",
        receipt_sha256=slip_hash,
    )
    assert dep1.transfer_date == "2026-12-14"
    assert dep1.receipt_sha256 == slip_hash

    # 3. Duplicate bank_reference (different case) must be blocked with 409
    with pytest.raises(HTTPException) as dup_ref_exc:
        svc.submit_bank_deposit_settlement(
            db,
            vendor,
            currency="LKR",
            amount=Decimal("1500.00"),
            bank_reference="ceft-20261214-001",
            receipt_sha256="b" * 64,
        )
    assert dup_ref_exc.value.status_code == 409

    # 4. Re-uploading the exact same slip file (same SHA-256) with a NEW ref must also be blocked with 409
    with pytest.raises(HTTPException) as dup_sha_exc:
        svc.submit_bank_deposit_settlement(
            db,
            vendor,
            currency="LKR",
            amount=Decimal("1500.00"),
            bank_reference="CEFT-20261214-FAKE-NEW",
            receipt_sha256=slip_hash,
        )
    assert dup_sha_exc.value.status_code == 409

    # 5. Admin confirms only LKR 1,000 landed in the bank statement -> credits 1,000, leaves 500 owed!
    reviewed = svc.review_bank_deposit_settlement(
        db,
        dep1.id,
        admin,
        approve=True,
        verified_amount=Decimal("1000.00"),
        notes="Partial credit received on Commercial Bank statement",
    )
    assert reviewed.status == "verified"
    assert reviewed.amount == Decimal("1000.00")
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["commission_owed"] == 500.0

    # 6. Outgoing CEFT payout slip URL + SHA-256 are saved on VendorPayout
    online_inq = _make_inquiry(db, listing, payment_method=PaymentMethod.ONLINE, total=Decimal("10000.00"))
    past_start = datetime.now(timezone.utc) - timedelta(days=2)
    svc.record_online_booking_earning(db, online_inq, Decimal("10000.00"), "LKR", service_start_at=past_start)
    db.commit()
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["available_for_payout"] == 8000.0

    payout = svc.create_admin_payout(db, vendor_id=vendor.id, currency="LKR", amount=Decimal("8000.00"))
    paid = svc.mark_payout_paid(
        db,
        payout.id,
        admin,
        bank_reference="CEFT-OUT-20261214-99",
        receipt_url="https://res.cloudinary.com/demo/image/upload/v1/finance-slips/outgoing/2026-12/out1.pdf",
        receipt_sha256="c" * 64,
    )
    assert paid.status == "paid"
    assert paid.receipt_url.endswith("/out1.pdf")
    assert paid.receipt_sha256 == "c" * 64
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["available_for_payout"] == 0.0

    # 7. Vendor may submit with slip ONLY (no bank_reference), and Admin records the real bank statement ref on approval
    dep_no_ref = svc.submit_bank_deposit_settlement(
        db,
        vendor,
        currency="LKR",
        amount=Decimal("500.00"),
        bank_reference=None,
        transfer_date="2026-12-14",
        receipt_url="https://res.cloudinary.com/demo/image/upload/v1/finance-slips/incoming/2026-12/slip2.jpg",
        receipt_sha256="d" * 64,
    )
    assert dep_no_ref.bank_reference is None
    # Entering an already-verified ref during Admin approval is blocked with 409
    with pytest.raises(HTTPException) as admin_dup_exc:
        svc.review_bank_deposit_settlement(
            db,
            dep_no_ref.id,
            admin,
            approve=True,
            bank_reference="CEFT-20261214-001",
        )
    assert admin_dup_exc.value.status_code == 409
    # Entering a fresh real bank statement ref succeeds and saves on the settlement
    approved_no_ref = svc.review_bank_deposit_settlement(
        db,
        dep_no_ref.id,
        admin,
        approve=True,
        bank_reference="COMB-STMT-20261214-77",
    )
    assert approved_no_ref.status == "verified"
    assert approved_no_ref.bank_reference == "COMB-STMT-20261214-77"


def _make_dated_pay_at_property_inquiry(db, listing, *, check_in: str, check_out: str, total=Decimal("10000.00"), status=InquiryStatus.CONVERTED_TO_BOOKING):
    inq = BookingInquiry(
        id=uuid.uuid4(),
        reference=f"STY-{uuid.uuid4().hex[:8].upper()}",
        first_name="Amina",
        last_name="Perera",
        email="amina.guest@example.com",
        phone="+94771234567",
        nationality="Sri Lanka",
        number_of_travelers=2,
        subtotal=total,
        total=total,
        currency=CurrencyCode.LKR,
        payment_method=PaymentMethod.PAY_AT_PROPERTY.value,
        status=status,
        cart_items=[
            {
                "listing_id": str(listing.id),
                "title": listing.title,
                "price": float(total),
                "travel_count": 1,
                "base_currency": "LKR",
                "travelDate": check_in,
                "travelDateEnd": check_out,
            }
        ],
    )
    db.add(inq)
    db.commit()
    return inq


def test_no_show_date_window_guards_audit_and_guest_email(db):
    from fastapi import BackgroundTasks
    from app.api.v1.vendor_booking_inquiries import mark_booking_no_show

    vendor, _, listing = _make_vendor_and_listing(db)
    today_sl = (datetime.now(timezone.utc) + svc.SRI_LANKA_UTC_OFFSET).date()

    # 1. Blocked BEFORE check-in date (tomorrow)
    future_inq = _make_dated_pay_at_property_inquiry(
        db,
        listing,
        check_in=(today_sl + timedelta(days=2)).isoformat(),
        check_out=(today_sl + timedelta(days=4)).isoformat(),
    )
    with pytest.raises(HTTPException) as early_exc:
        mark_booking_no_show(future_inq.id, BackgroundTasks(), current_user=vendor, db=db)
    assert early_exc.value.status_code == 409
    assert "starting on the check-in" in early_exc.value.detail

    # 2. Blocked AFTER 48h post-checkout window (ended 5 days ago)
    expired_inq = _make_dated_pay_at_property_inquiry(
        db,
        listing,
        check_in=(today_sl - timedelta(days=7)).isoformat(),
        check_out=(today_sl - timedelta(days=5)).isoformat(),
    )
    with pytest.raises(HTTPException) as late_exc:
        mark_booking_no_show(expired_inq.id, BackgroundTasks(), current_user=vendor, db=db)
    assert late_exc.value.status_code == 409
    assert "48-hour post-checkout" in late_exc.value.detail

    # 3. Blocked if already marked Paid On Site (commission recorded)
    paid_inq = _make_dated_pay_at_property_inquiry(
        db,
        listing,
        check_in=today_sl.isoformat(),
        check_out=(today_sl + timedelta(days=1)).isoformat(),
    )
    svc.record_onsite_collection(db, paid_inq)
    with pytest.raises(HTTPException) as paid_exc:
        mark_booking_no_show(paid_inq.id, BackgroundTasks(), current_user=vendor, db=db)
    assert paid_exc.value.status_code == 409
    assert "already been marked paid" in paid_exc.value.detail

    # 4. Succeeds within [check-in, check-out + 48h]: cancels, writes audit note, queues guest email
    valid_inq = _make_dated_pay_at_property_inquiry(
        db,
        listing,
        check_in=today_sl.isoformat(),
        check_out=(today_sl + timedelta(days=1)).isoformat(),
    )
    bg = BackgroundTasks()
    res = mark_booking_no_show(valid_inq.id, bg, current_user=vendor, db=db)
    assert res["status"] == "cancelled"
    assert res["guestNotified"] is True
    assert len(bg.tasks) == 1
    assert bg.tasks[0].func.__name__ == "send_guest_no_show_alert"
    assert bg.tasks[0].kwargs["guest_email"] == "amina.guest@example.com"
    assert bg.tasks[0].kwargs["booking_reference"] == valid_inq.reference

    db.refresh(valid_inq)
    assert valid_inq.status == InquiryStatus.CANCELLED
    assert "[NO-SHOW reported by" in (valid_inq.internal_notes or "")


def test_auto_bill_completed_pay_at_property_bookings(db):
    vendor, _, listing = _make_vendor_and_listing(db)
    today_sl = (datetime.now(timezone.utc) + svc.SRI_LANKA_UTC_OFFSET).date()

    # Completed 5 days ago (> 48h after checkout) -> MUST be auto-billed -15% (-1,500 LKR)
    past_completed = _make_dated_pay_at_property_inquiry(
        db,
        listing,
        check_in=(today_sl - timedelta(days=7)).isoformat(),
        check_out=(today_sl - timedelta(days=5)).isoformat(),
        total=Decimal("10000.00"),
    )
    # Checked out today (still inside 48h No-Show grace window) -> MUST NOT be billed
    in_grace = _make_dated_pay_at_property_inquiry(
        db,
        listing,
        check_in=(today_sl - timedelta(days=1)).isoformat(),
        check_out=today_sl.isoformat(),
        total=Decimal("10000.00"),
    )
    # Future booking -> MUST NOT be billed
    future_booking = _make_dated_pay_at_property_inquiry(
        db,
        listing,
        check_in=(today_sl + timedelta(days=3)).isoformat(),
        check_out=(today_sl + timedelta(days=5)).isoformat(),
        total=Decimal("10000.00"),
    )
    # Already cancelled (No-Show) 5 days ago -> MUST NOT be billed
    cancelled_noshow = _make_dated_pay_at_property_inquiry(
        db,
        listing,
        check_in=(today_sl - timedelta(days=7)).isoformat(),
        check_out=(today_sl - timedelta(days=5)).isoformat(),
        total=Decimal("10000.00"),
        status=InquiryStatus.CANCELLED,
    )

    billed_refs = svc.auto_bill_completed_pay_at_property_bookings(db)
    assert billed_refs == [past_completed.reference]

    bal = svc.get_vendor_balances(db, vendor.id)["LKR"]
    assert bal["commission_owed"] == 1500.0

    db.refresh(past_completed)
    assert "[AUTO-BILLED commission" in (past_completed.internal_notes or "")
    assert not svc.has_onsite_commission_billed(db, in_grace.id)
    assert not svc.has_onsite_commission_billed(db, future_booking.id)
    assert not svc.has_onsite_commission_billed(db, cancelled_noshow.id)

    # Re-running sweeper is 100% idempotent
    billed_again = svc.auto_bill_completed_pay_at_property_bookings(db)
    assert billed_again == []
    assert svc.get_vendor_balances(db, vendor.id)["LKR"]["commission_owed"] == 1500.0
