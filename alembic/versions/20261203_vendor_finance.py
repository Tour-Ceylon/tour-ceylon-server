"""Add vendor_bank_accounts, vendor_ledger_entries, vendor_payouts, and vendor_commission_settlements.

Revision ID: 20261203_vendor_finance
Revises: 20261130_payment_hold
Create Date: 2026-12-03
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261203_vendor_finance"
down_revision = "20261130_payment_hold"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "vendor_bank_accounts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("vendor_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("bank_name", sa.String(120), nullable=False),
        sa.Column("branch_name", sa.String(120), nullable=False),
        sa.Column("account_holder_name", sa.String(160), nullable=False),
        sa.Column("account_number", sa.String(64), nullable=False),
        sa.Column("swift_code", sa.String(32), nullable=True),
        sa.Column("notes", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("vendor_id", name="uq_vendor_bank_accounts_vendor_id"),
    )
    op.create_index("ix_vendor_bank_accounts_vendor_id", "vendor_bank_accounts", ["vendor_id"])

    op.create_table(
        "vendor_ledger_entries",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("vendor_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("entry_type", sa.String(40), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("gross_amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("commission_rate", sa.Numeric(5, 2), nullable=True),
        sa.Column("source_type", sa.String(40), nullable=False),
        sa.Column("source_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("booking_reference", sa.String(64), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("description", sa.String(300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "vendor_id", "source_type", "source_id", "entry_type",
            name="ux_vendor_ledger_idempotent",
        ),
    )
    op.create_index("ix_vendor_ledger_vendor_id", "vendor_ledger_entries", ["vendor_id"])
    op.create_index("ix_vendor_ledger_entry_type", "vendor_ledger_entries", ["entry_type"])
    op.create_index("ix_vendor_ledger_vendor_currency", "vendor_ledger_entries", ["vendor_id", "currency"])
    op.create_index("ix_vendor_ledger_available_at", "vendor_ledger_entries", ["available_at"])
    op.create_index("ix_vendor_ledger_booking_reference", "vendor_ledger_entries", ["booking_reference"])

    op.create_table(
        "vendor_payouts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("reference", sa.String(40), nullable=False, unique=True),
        sa.Column("vendor_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("bank_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("bank_reference", sa.String(120), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("paid_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_vendor_payouts_vendor_id", "vendor_payouts", ["vendor_id"])
    op.create_index("ix_vendor_payouts_status", "vendor_payouts", ["status"])
    op.create_index("ix_vendor_payouts_vendor_status", "vendor_payouts", ["vendor_id", "status"])

    op.create_table(
        "vendor_commission_settlements",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("reference", sa.String(40), nullable=False, unique=True),
        sa.Column("vendor_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("method", sa.String(24), nullable=False, server_default="payhere"),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("bank_reference", sa.String(120), nullable=True),
        sa.Column("receipt_url", sa.String(500), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_vendor_settlements_vendor_id", "vendor_commission_settlements", ["vendor_id"])
    op.create_index("ix_vendor_settlements_status", "vendor_commission_settlements", ["status"])
    op.create_index("ix_vendor_settlements_vendor_status", "vendor_commission_settlements", ["vendor_id", "status"])


def downgrade() -> None:
    op.drop_table("vendor_commission_settlements")
    op.drop_table("vendor_payouts")
    op.drop_table("vendor_ledger_entries")
    op.drop_table("vendor_bank_accounts")
