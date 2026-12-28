"""Upgrade reviews table for verified Booking.com-style guest reviews & vendor replies.

Revision ID: 20261228_verified_reviews
Revises: 20261227_ota_notif_suspend
Create Date: 2026-12-28 11:30:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20261228_verified_reviews"
down_revision = "20261227_ota_notif_suspend"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Allow reviews linked to BookingInquiry checkouts (not only legacy bookings table)
    op.alter_column("reviews", "booking_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True)

    op.add_column("reviews", sa.Column("inquiry_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("reviews", sa.Column("booking_reference", sa.String(length=64), nullable=True))
    op.add_column("reviews", sa.Column("reviewer_name", sa.String(length=140), nullable=True))
    op.add_column("reviews", sa.Column("comment", sa.Text(), nullable=True))
    op.add_column("reviews", sa.Column("vendor_reply", sa.Text(), nullable=True))
    op.add_column("reviews", sa.Column("vendor_replied_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "reviews",
        sa.Column("is_verified_booking", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )

    op.create_foreign_key(
        "fk_reviews_inquiry_id_booking_inquiries",
        "reviews",
        "booking_inquiries",
        ["inquiry_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_reviews_inquiry_id", "reviews", ["inquiry_id"], unique=False)
    op.create_index("ix_reviews_booking_reference", "reviews", ["booking_reference"], unique=False)
    op.create_index("ix_reviews_listing_status", "reviews", ["listing_id", "status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_reviews_listing_status", table_name="reviews")
    op.drop_index("ix_reviews_booking_reference", table_name="reviews")
    op.drop_index("ix_reviews_inquiry_id", table_name="reviews")
    op.drop_constraint("fk_reviews_inquiry_id_booking_inquiries", "reviews", type_="foreignkey")

    op.drop_column("reviews", "is_verified_booking")
    op.drop_column("reviews", "vendor_replied_at")
    op.drop_column("reviews", "vendor_reply")
    op.drop_column("reviews", "comment")
    op.drop_column("reviews", "reviewer_name")
    op.drop_column("reviews", "booking_reference")
    op.drop_column("reviews", "inquiry_id")
    op.alter_column("reviews", "booking_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False)
