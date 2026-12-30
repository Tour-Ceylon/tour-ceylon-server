"""Add drivers.rejection_reason

Revision ID: 20261230_driver_rejection
Revises: 20261228_verified_reviews
"""

from alembic import op
import sqlalchemy as sa

revision = "20261230_driver_rejection"
down_revision = "20261228_verified_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("drivers", sa.Column("rejection_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("drivers", "rejection_reason")
