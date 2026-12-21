"""Vendor Finance models: bank accounts, immutable ledger, admin payouts, and commission settlements."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.models.base import Base

_JSON_TYPE = JSON().with_variant(JSONB(), "postgresql")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class VendorBankAccount(Base):
    """Payout bank account details saved by a vendor for CEFT bank transfers."""

    __tablename__ = "vendor_bank_accounts"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    vendor_id = Column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    bank_name = Column(String(120), nullable=False)
    branch_name = Column(String(120), nullable=False)
    account_holder_name = Column(String(160), nullable=False)
    account_number = Column(String(64), nullable=False)
    swift_code = Column(String(32), nullable=True)
    notes = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class VendorLedgerEntry(Base):
    """Immutable append-only accounting ledger entry per vendor and currency.

    entry_type values:
      - online_earning                (+85% of captured online booking; locked in escrow until available_at)
      - onsite_commission_due         (-15% commission owed by vendor on a Pay-at-Property booking collected on site)
      - refund_reversal               (-85% reversal when an online booking is refunded 100% or 50%)
      - commission_settlement_payhere (+amount credited when vendor settles owed commission via PayHere)
      - commission_settlement_bank    (+amount credited when admin verifies vendor's bank deposit receipt)
      - payout_debit                  (-amount debited when admin marks a vendor bank payout as paid)
      - manual_adjustment             (+/- audited admin adjustment)
    """

    __tablename__ = "vendor_ledger_entries"
    __table_args__ = (
        UniqueConstraint(
            "vendor_id", "source_type", "source_id", "entry_type",
            name="ux_vendor_ledger_idempotent",
        ),
        Index("ix_vendor_ledger_vendor_currency", "vendor_id", "currency"),
        Index("ix_vendor_ledger_available_at", "available_at"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    vendor_id = Column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    currency = Column(String(3), nullable=False)
    entry_type = Column(String(40), nullable=False, index=True)

    # Signed amount affecting the vendor's balance (+ = Tour Ceylon owes vendor, - = vendor owes Tour Ceylon / paid out).
    amount = Column(Numeric(12, 2), nullable=False)
    gross_amount = Column(Numeric(12, 2), nullable=True)
    commission_rate = Column(Numeric(5, 2), nullable=True)

    source_type = Column(String(40), nullable=False)
    source_id = Column(Uuid(as_uuid=True), nullable=False)
    booking_reference = Column(String(64), nullable=True, index=True)

    # Escrow unlock timestamp: available_at <= NOW() means Available; available_at > NOW() means Pending (Escrow).
    available_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    description = Column(String(300), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VendorPayout(Base):
    """A bank payout from Tour Ceylon to a vendor."""

    __tablename__ = "vendor_payouts"
    __table_args__ = (
        Index("ix_vendor_payouts_vendor_status", "vendor_id", "status"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reference = Column(String(40), nullable=False, unique=True, index=True)
    vendor_id = Column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    currency = Column(String(3), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    # pending | processing | paid | failed
    status = Column(String(20), nullable=False, default="pending", index=True)
    bank_snapshot = Column(_JSON_TYPE, nullable=True)
    bank_reference = Column(String(120), nullable=True)
    receipt_url = Column(String(500), nullable=True)
    receipt_sha256 = Column(String(64), nullable=True, index=True)
    notes = Column(Text, nullable=True)
    paid_by = Column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class VendorCommissionSettlement(Base):
    """A vendor settling owed commission to Tour Ceylon via PayHere online or Bank Deposit receipt."""

    __tablename__ = "vendor_commission_settlements"
    __table_args__ = (
        Index("ix_vendor_settlements_vendor_status", "vendor_id", "status"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reference = Column(String(40), nullable=False, unique=True, index=True)
    vendor_id = Column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    currency = Column(String(3), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    # payhere | bank_deposit
    method = Column(String(24), nullable=False, default="payhere")
    # pending | submitted | verified | rejected | paid | failed | cancelled
    status = Column(String(24), nullable=False, default="pending", index=True)
    bank_reference = Column(String(120), nullable=True)
    transfer_date = Column(String(16), nullable=True)
    receipt_url = Column(String(500), nullable=True)
    receipt_sha256 = Column(String(64), nullable=True, index=True)
    notes = Column(Text, nullable=True)
    reviewed_by = Column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)
