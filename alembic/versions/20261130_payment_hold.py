"""payments: Hold on Card, Idempotency-Key, partial/full refunds, and concurrency guard

Adds:
- Hold on Card columns (`payment_mode`, `authorization_token`, `authorized_at`, `hold_expires_at`,
  `captured_at`, `voided_at`, `void_reason`)
- Booking.com-standard `idempotency_key` (unique when present)
- Refund ledger columns (`refunded_amount`, `refunded_at`, `refund_reason`)
- Widened `ck_payments_status` check constraint (`authorized`, `voided`, `refunded`, `partially_refunded`)
- Partial unique index `ux_payments_one_active_per_target` preventing double-hold / double-charge races

Revision ID: 20261130_payment_hold
Revises: 20261216_storage_key
Create Date: 2026-11-30 00:00:00
"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "20261130_payment_hold"
down_revision = "20261216_storage_key"
branch_labels = None
depends_on = None

NEW_STATUSES = (
    "'initiated', 'pending', 'authorized', 'succeeded', 'failed', "
    "'cancelled', 'chargedback', 'voided', 'refunded', 'partially_refunded'"
)
OLD_STATUSES = "'initiated', 'pending', 'succeeded', 'failed', 'cancelled', 'chargedback'"


def upgrade() -> None:
    op.add_column("payments", sa.Column("payment_mode", sa.String(16), nullable=False, server_default="charge"))
    op.add_column("payments", sa.Column("idempotency_key", sa.String(128), nullable=True))
    op.add_column("payments", sa.Column("authorization_token", sa.String(128), nullable=True))
    op.add_column("payments", sa.Column("authorized_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payments", sa.Column("hold_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payments", sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payments", sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payments", sa.Column("void_reason", sa.String(16), nullable=True))
    op.add_column("payments", sa.Column("refunded_amount", sa.Numeric(12, 2), nullable=True))
    op.add_column("payments", sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payments", sa.Column("refund_reason", sa.String(64), nullable=True))

    op.create_index("ix_payments_hold_expires_at", "payments", ["hold_expires_at"])
    op.create_index(
        "ux_payments_idempotency_key",
        "payments",
        ["idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ux_payments_one_active_per_target",
        "payments",
        ["target_type", "target_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('authorized', 'succeeded')"),
    )

    op.drop_constraint("ck_payments_status", "payments", type_="check")
    op.create_check_constraint("ck_payments_status", "payments", f"status IN ({NEW_STATUSES})")


def downgrade() -> None:
    op.execute("UPDATE payments SET status = 'cancelled' WHERE status IN ('voided', 'refunded', 'partially_refunded')")
    op.execute("UPDATE payments SET status = 'pending' WHERE status = 'authorized'")
    op.drop_constraint("ck_payments_status", "payments", type_="check")
    op.create_check_constraint("ck_payments_status", "payments", f"status IN ({OLD_STATUSES})")

    op.drop_index("ux_payments_one_active_per_target", table_name="payments")
    op.drop_index("ux_payments_idempotency_key", table_name="payments")
    op.drop_index("ix_payments_hold_expires_at", table_name="payments")
    for column in (
        "refund_reason",
        "refunded_at",
        "refunded_amount",
        "void_reason",
        "voided_at",
        "captured_at",
        "hold_expires_at",
        "authorized_at",
        "authorization_token",
        "idempotency_key",
        "payment_mode",
    ):
        op.drop_column("payments", column)
