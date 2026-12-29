"""Add notification_dispatch_logs and vendor_commission_suspensions tables.

Revision ID: 20261227_ota_notif_suspend
Revises: 20261223_finance_slip_cols
Create Date: 2026-12-27
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261227_ota_notif_suspend"
down_revision = "20261223_finance_slip_cols"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_dispatch_logs (
            id UUID PRIMARY KEY,
            event_key VARCHAR(180) NOT NULL UNIQUE,
            event_type VARCHAR(60) NOT NULL,
            recipient_email VARCHAR(255),
            entity_type VARCHAR(40),
            entity_id VARCHAR(64),
            metadata JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS ix_notification_dispatch_logs_event_type
            ON notification_dispatch_logs (event_type);
        CREATE INDEX IF NOT EXISTS ix_notification_dispatch_logs_entity_id
            ON notification_dispatch_logs (entity_id);

        CREATE TABLE IF NOT EXISTS vendor_commission_suspensions (
            id UUID PRIMARY KEY,
            vendor_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            currency VARCHAR(3) NOT NULL DEFAULT 'LKR',
            overdue_amount NUMERIC(12, 2) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            suspended_listing_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            suspended_stay_property_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            reason TEXT,
            suspended_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            resolved_at TIMESTAMPTZ,
            resolved_by_note VARCHAR(300)
        );
        CREATE INDEX IF NOT EXISTS ix_vendor_comm_susp_vendor_status
            ON vendor_commission_suspensions (vendor_id, status);
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS vendor_commission_suspensions;")
    op.execute("DROP TABLE IF EXISTS notification_dispatch_logs;")
