"""Add receipt_url, receipt_sha256, and transfer_date columns to vendor finance tables.

Revision ID: 20261223_finance_slip_cols
Revises: 20261203_vendor_finance
Create Date: 2026-12-23
"""
from alembic import context, op
import sqlalchemy as sa

revision = "20261223_finance_slip_cols"
down_revision = "20261203_vendor_finance"
branch_labels = None
depends_on = None


def _table_columns(table: str) -> set[str] | None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(table):
        return None
    return {c["name"] for c in insp.get_columns(table)}


def _table_indexes(table: str) -> set[str]:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(table):
        return set()
    return {i["name"] for i in insp.get_indexes(table)}


def _add_column_if_missing(table: str, column: sa.Column) -> None:
    if context.is_offline_mode():
        op.add_column(table, column)
        return
    cols = _table_columns(table)
    if cols is not None and column.name not in cols:
        op.add_column(table, column)


def _create_index_if_missing(index_name: str, table: str, cols: list[str]) -> None:
    if context.is_offline_mode():
        op.create_index(index_name, table, cols)
        return
    if index_name not in _table_indexes(table):
        op.create_index(index_name, table, cols)


def upgrade() -> None:
    _add_column_if_missing("vendor_payouts", sa.Column("receipt_url", sa.String(500), nullable=True))
    _add_column_if_missing("vendor_payouts", sa.Column("receipt_sha256", sa.String(64), nullable=True))
    _create_index_if_missing("ix_vendor_payouts_receipt_sha256", "vendor_payouts", ["receipt_sha256"])

    _add_column_if_missing("vendor_commission_settlements", sa.Column("transfer_date", sa.String(16), nullable=True))
    _add_column_if_missing("vendor_commission_settlements", sa.Column("receipt_sha256", sa.String(64), nullable=True))
    _create_index_if_missing(
        "ix_vendor_commission_settlements_receipt_sha256",
        "vendor_commission_settlements",
        ["receipt_sha256"],
    )


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_index("ix_vendor_commission_settlements_receipt_sha256", table_name="vendor_commission_settlements")
        op.drop_column("vendor_commission_settlements", "receipt_sha256")
        op.drop_column("vendor_commission_settlements", "transfer_date")
        op.drop_index("ix_vendor_payouts_receipt_sha256", table_name="vendor_payouts")
        op.drop_column("vendor_payouts", "receipt_sha256")
        op.drop_column("vendor_payouts", "receipt_url")
        return

    if "ix_vendor_commission_settlements_receipt_sha256" in _table_indexes("vendor_commission_settlements"):
        op.drop_index("ix_vendor_commission_settlements_receipt_sha256", table_name="vendor_commission_settlements")
    s_cols = _table_columns("vendor_commission_settlements") or set()
    if "receipt_sha256" in s_cols:
        op.drop_column("vendor_commission_settlements", "receipt_sha256")
    if "transfer_date" in s_cols:
        op.drop_column("vendor_commission_settlements", "transfer_date")

    if "ix_vendor_payouts_receipt_sha256" in _table_indexes("vendor_payouts"):
        op.drop_index("ix_vendor_payouts_receipt_sha256", table_name="vendor_payouts")
    p_cols = _table_columns("vendor_payouts") or set()
    if "receipt_sha256" in p_cols:
        op.drop_column("vendor_payouts", "receipt_sha256")
    if "receipt_url" in p_cols:
        op.drop_column("vendor_payouts", "receipt_url")
