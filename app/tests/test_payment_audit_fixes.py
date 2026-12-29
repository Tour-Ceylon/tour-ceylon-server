"""Regression tests for all BA + QA Payment & Finance audit fixes (P0 + P1)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import uuid
from unittest.mock import patch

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
from app.models.stay import StayBooking, StayProperty
from app.models.user import User
from app.models.vendor_finance import (
    VendorBankAccount,
    VendorCommissionSettlement,
    VendorLedgerEntry,
    VendorPayout,
)
from app.payments import service as payment_service
from app.payments.base import (
    CaptureResult,
    CheckoutInstructions,
    CheckoutRequest,
    NormalizedPaymentEvent,
    PaymentProvider,
    ProviderPaymentLookup,
)
from app.payments.constants import PaymentMode, PaymentStatus, TargetType
from app.payments.models import Payment, PaymentEvent
from app.payments.providers.payhere import PayHereProvider
from app.services import vendor_finance_service as finance_svc


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(
        bind=engine,
        tables=[
            AdminSettings.__table__,
            User.__table__,
            Destination.__table__,
            Listing.__table__,
            StayProperty.__table__,
            Booking.__table__,
            StayBooking.__table__,
            BookingInquiry.__table__,
            Payment.__table__,
            PaymentEvent.__table__,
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


def _make_user(db, *, role: UserRole, email: str, name: str = "Test User") -> User:
    u = User(
        id=uuid.uuid4(),
        email=email,
        full_name=name,
        role=role,
        vendor_status="approved" if role == UserRole.VENDOR else None,
    )
    db.add(u)
    db.commit()
    return u


def _make_listing(db, vendor: User, *, title: str = "Ceylon Villa") -> Listing:
    lst = Listing(
        id=uuid.uuid4(),
        destination_id=uuid.uuid4(),
        vendor_id=vendor.id,
        title=title,
        slug=f"villa-{uuid.uuid4().hex[:6]}",
        listing_type=ListingType.HOTEL,
        is_active=True,
        status=ListingStatus.PUBLISHED,
        base_currency=CurrencyCode.LKR,
    )
    db.add(lst)
    db.commit()
    return lst


def _make_inquiry(
    db,
    listing: Listing,
    *,
    subtotal: Decimal = Decimal("100000.00"),
    taxes: Decimal = Decimal("12000.00"),
    total: Decimal = Decimal("112000.00"),
    currency: CurrencyCode = CurrencyCode.LKR,
    payment_method: str = "online",
    status_val: InquiryStatus = InquiryStatus.CONVERTED_TO_BOOKING,
) -> BookingInquiry:
    inq = BookingInquiry(
        id=uuid.uuid4(),
        reference=f"STY-{uuid.uuid4().hex[:8].upper()}",
        first_name="Nimal",
        last_name="Perera",
        email="guest@example.com",
        phone="+94771234567",
        nationality="Sri Lanka",
        number_of_travelers=2,
        cart_items=[
            {
                "listing_id": str(listing.id),
                "title": listing.title,
                "travel_date": (datetime.now(timezone.utc) + timedelta(days=5)).date().isoformat(),
                "travel_date_end": (datetime.now(timezone.utc) + timedelta(days=7)).date().isoformat(),
                "travel_count": 2,
                "price": float(subtotal / 2),
                "base_currency": currency.value,
            }
        ],
        subtotal=subtotal,
        total=total,
        currency=currency,
        payment_method=payment_method,
        status=status_val,
    )
    db.add(inq)
    db.commit()
    return inq


class _FakeProvider(PaymentProvider):
    name = "payhere"
    supports_hold = True

    def __init__(self):
        self.refunds: list[tuple[str, Decimal, str]] = []
        self.captures: list[tuple[str, Decimal]] = []
        self.voids: list[str] = []
        self.lookup_result: ProviderPaymentLookup | None = None

    def create_checkout(self, request: CheckoutRequest) -> CheckoutInstructions:
        return CheckoutInstructions(url="https://sandbox.payhere.lk/pay/checkout", method="POST", fields={})

    def parse_and_verify_webhook(self, raw_body: bytes, headers):
        raise NotImplementedError

    def capture(self, authorization_token: str, amount: Decimal, note: str = "", order_id: str = "") -> CaptureResult:
        self.captures.append((authorization_token, amount))
        return CaptureResult(provider_payment_id="PH-CAP-999", message="captured")

    def void(self, authorization_token: str, reason: str = "") -> None:
        self.voids.append(authorization_token)

    def refund(self, provider_payment_id: str, amount: Decimal, reason: str = "") -> None:
        self.refunds.append((provider_payment_id, amount, reason))

    def search_payment(self, order_id: str) -> ProviderPaymentLookup:
        assert self.lookup_result is not None
        return self.lookup_result


def test_lkr_pre_tax_ledger_auto_offset_and_partial_refund(db):
    """Online USD payment (incl 12% tax) + Pay-at-Property LKR booking both settle pre-tax in LKR and auto-offset."""
    vendor = _make_user(db, role=UserRole.VENDOR, email="hotel@example.com")
    listing = _make_listing(db, vendor)

    # 1. Online stay: Subtotal 100,000 LKR + 12% tax 12,000 LKR = 112,000 LKR -> paid via PayHere as USD 350.00 (@ 320)
    online_inq = _make_inquiry(db, listing, payment_method="online")
    past_start = datetime.now(timezone.utc) - timedelta(days=3)
    entries = finance_svc.record_online_booking_earning(
        db, online_inq, Decimal("350.00"), "USD", service_start_at=past_start
    )
    db.commit()
    assert len(entries) == 1
    assert entries[0].currency == "LKR"
    assert entries[0].gross_amount == Decimal("100000.00")
    assert entries[0].amount == Decimal("85000.00")  # 85% of pre-tax 100,000 LKR (NOT 95,200)

    # 2. Pay-at-Property stay: Subtotal 100,000 LKR + 12% tax = 112,000 LKR -> -15% of pre-tax = -15,000 LKR
    pap_inq = _make_inquiry(db, listing, payment_method="pay_at_property")
    pap_entries = finance_svc.record_onsite_collection(db, pap_inq)
    assert len(pap_entries) == 1
    assert pap_entries[0].currency == "LKR"
    assert pap_entries[0].amount == Decimal("-15000.00")

    # 3. Single LKR balance auto-offsets: 85,000 - 15,000 = 70,000 LKR available for payout!
    balances = finance_svc.get_vendor_balances(db, vendor.id)
    assert "USD" not in balances
    assert balances["LKR"]["available_for_payout"] == 70000.0
    assert balances["LKR"]["commission_owed"] == 0.0

    # 4. 50% late-cancel refund (USD 175.00) reverses exact 50% of 85,000 LKR = -42,500 LKR
    rev = finance_svc.record_online_booking_refund(db, online_inq, Decimal("175.00"), "USD")
    db.commit()
    assert rev[0].currency == "LKR"
    assert rev[0].amount == Decimal("-42500.00")
    assert finance_svc.get_vendor_balances(db, vendor.id)["LKR"]["available_for_payout"] == 27500.0


def test_double_credit_blocked_on_payhere_settlement(db):
    """Admin cannot manually approve a PayHere settlement; webhook cannot credit an already-verified settlement."""
    vendor = _make_user(db, role=UserRole.VENDOR, email="v@example.com")
    admin = _make_user(db, role=UserRole.ADMIN, email="admin@example.com")
    listing = _make_listing(db, vendor)
    pap_inq = _make_inquiry(db, listing, payment_method="pay_at_property")
    finance_svc.record_onsite_collection(db, pap_inq)

    settlement = finance_svc.create_payhere_commission_settlement(db, vendor, currency="LKR")
    assert settlement.method == "payhere"
    assert settlement.status == "pending"

    # Admin reviewing a PayHere settlement must be blocked (409)
    with pytest.raises(HTTPException) as exc:
        finance_svc.review_bank_deposit_settlement(db, settlement.id, admin, approve=True)
    assert exc.value.status_code == 409

    # Even if status were somehow 'verified', PayHere webhook must not double-credit
    settlement.status = "verified"
    db.commit()
    finance_svc.mark_payhere_settlement_paid(db, settlement)
    db.commit()
    ledger_count = db.query(VendorLedgerEntry).filter(VendorLedgerEntry.source_id == settlement.id).count()
    assert ledger_count == 0


def test_vendor_can_view_own_settlement_payment_and_not_others(db):
    """Fixes P0 404 bug on vendor PayHere settlement status polling & closes partner@tourceylon.com fallback."""
    v1 = _make_user(db, role=UserRole.VENDOR, email="v1@example.com")
    v2 = _make_user(db, role=UserRole.VENDOR, email="v2@example.com")
    settlement = VendorCommissionSettlement(
        reference="SET-ABCD1234",
        vendor_id=v1.id,
        currency="LKR",
        amount=Decimal("5000.00"),
        method="payhere",
        status="pending",
    )
    db.add(settlement)
    db.flush()
    payment = Payment(
        target_type=TargetType.VENDOR_SETTLEMENT.value,
        target_id=settlement.id,
        provider="payhere",
        order_id="TRT-SET-ABCD1234-1111",
        amount=Decimal("5000.00"),
        currency="LKR",
        status=PaymentStatus.INITIATED.value,
    )
    db.add(payment)
    db.commit()

    assert payment_service.can_view_payment(payment, db, v1, None) is True
    assert payment_service.can_view_payment(payment, db, v2, None) is False
    assert payment_service.can_view_payment(payment, db, None, "partner@tourceylon.com") is False
    assert payment_service.can_view_payment(payment, db, None, "v1@example.com") is True


def test_admin_partial_then_second_refund_and_sync_and_payout_cancel(db):
    """Verify Admin partial->full refund, PayHere sync recovery, cancel pending payout, and manual adjustment."""
    vendor = _make_user(db, role=UserRole.VENDOR, email="host@example.com")
    admin = _make_user(db, role=UserRole.ADMIN, email="admin2@example.com")
    listing = _make_listing(db, vendor)
    inq = _make_inquiry(db, listing, payment_method="online")

    # 1. Start stuck initiated payment -> sync with PayHere -> marks succeeded & credits vendor LKR ledger
    fake = _FakeProvider()
    p = Payment(
        target_type=TargetType.BOOKING_INQUIRY.value,
        target_id=inq.id,
        provider="payhere",
        order_id=f"TRT-{inq.reference}-SYNC1",
        amount=Decimal("350.00"),
        currency="USD",
        status=PaymentStatus.INITIATED.value,
    )
    db.add(p)
    db.commit()

    fake.lookup_result = ProviderPaymentLookup(
        found=True,
        order_id=p.order_id,
        provider_payment_id="PH-SYNC-777",
        status=PaymentStatus.SUCCEEDED,
        status_code="2",
        amount=Decimal("350.00"),
        currency="USD",
    )
    with patch("app.payments.service.get_provider", return_value=fake):
        sync_res = payment_service.admin_sync_payment(db, p.id, admin_user=admin)
        assert sync_res["changed"] is True
        assert sync_res["payment"].status == PaymentStatus.SUCCEEDED.value
        assert sync_res["payment"].provider_payment_id == "PH-SYNC-777"

        # 2. Admin issues partial refund ($100), then a second refund for remaining ($250)
        p1, _ = payment_service.admin_refund_payment(db, p.id, amount=Decimal("100.00"), reason="Goodwill", admin_user=admin)
        assert p1.status == PaymentStatus.PARTIALLY_REFUNDED.value
        assert p1.refunded_amount == Decimal("100.00")

        p2, _ = payment_service.admin_refund_payment(db, p.id, reason="Full cancel", admin_user=admin)
        assert p2.status == PaymentStatus.REFUNDED.value
        assert p2.refunded_amount == Decimal("350.00")
        assert len(fake.refunds) == 2

    # 3. Manual adjustment + Payout creation + Cancel pending payout unlocks balance
    adj = finance_svc.create_manual_ledger_adjustment(
        db, vendor_id=vendor.id, currency="LKR", amount=Decimal("20000.00"), reason="Opening bonus", admin_user=admin
    )
    assert adj.entry_type == "manual_adjustment"
    payout = finance_svc.create_admin_payout(db, vendor_id=vendor.id, currency="LKR", amount=Decimal("15000.00"))
    assert payout.status == "pending"

    cancelled = finance_svc.cancel_admin_payout(db, payout.id, admin, reason="Wrong bank account")
    assert cancelled.status == "cancelled"
    # Full 20,000 LKR is unlocked again
    payout2 = finance_svc.create_admin_payout(db, vendor_id=vendor.id, currency="LKR", amount=Decimal("20000.00"))
    assert payout2.amount == Decimal("20000.00")


def test_payhere_return_url_params_and_event_redaction():
    """PayHere checkout form appends payment_id & ref to return_url; _redact strips tokens & card PII."""
    with patch("app.payments.providers.payhere.settings") as mock_settings:
        mock_settings.PUBLIC_API_URL = "https://api.example.com"
        mock_settings.CLIENT_RETURN_URL = "https://app.example.com/payment/return"
        mock_settings.CLIENT_CANCEL_URL = "https://app.example.com/payment/cancel"
        mock_settings.API_V1_PREFIX = "/api/v1"

        provider = PayHereProvider(merchant_id="1211149", merchant_secret="secret123", mode="sandbox")
        from app.payments.base import CheckoutCustomer

        req = CheckoutRequest(
            order_id="TRT-STY1-AAAA",
            amount=Decimal("36.75"),
            currency="USD",
            description="Test Stay",
            customer=CheckoutCustomer("Nimal", "Perera", "nimal@example.com", "0771234567"),
            internal_reference="STY-12345678",
            internal_payment_id="11111111-2222-3333-4444-555555555555",
            return_url="https://portal.example.com/hotel/finance?settlement_ref=SET-1",
        )
        instructions = provider.create_checkout(req)
        ret = instructions.fields["return_url"]
        assert "settlement_ref=SET-1" in ret
        assert "payment_id=11111111-2222-3333-4444-555555555555" in ret
        assert "ref=STY-12345678" in ret

    redacted = payment_service._redact(
        {
            "order_id": "TRT-1",
            "status_code": "2",
            "merchant_secret": "topsecret",
            "authorization_token": "tok_123",
            "md5sig": "ABCDEF",
            "card_no": "4242****4242",
            "card_holder_name": "Nimal Perera",
        }
    )
    assert redacted == {"order_id": "TRT-1", "status_code": "2"}
