"""rename cloudinary_public_id -> storage_key; add storage_url_rewrite_log

Revision ID: 20261216_storage_key
Revises: 20261103_notes_fee
Create Date: 2026-12-16 00:00:00

NOTE: ``media_assets`` and ``driver_avatar_submissions`` were NOT created by
Alembic (create_all / ad-hoc scripts), so their state in any given database is
unknown. The upgrade/downgrade therefore inspect the live schema and skip a
step when the table is missing or the column is already in the target state.
Constraint/index names on those tables are likewise unknown, so the unique
constraint/index on media_assets is left attached to the column (PostgreSQL
keeps constraints and indexes on a renamed column); only the conventional
auto-generated names are renamed, when they exist.

WARNING: downgrade drops ``storage_url_rewrite_log``. Run
``rewrite_urls --revert`` BEFORE downgrading, otherwise the record of rewritten
URLs is lost and they can no longer be reverted.
"""

from alembic import context, op
import sqlalchemy as sa

revision = "20261216_storage_key"
down_revision = "20261103_notes_fee"
branch_labels = None
depends_on = None

_RENAMES = ("media_assets", "driver_avatar_submissions")
# conventional PG names of the unique constraint on media_assets (create_all)
_UQ_OLD = "media_assets_cloudinary_public_id_key"
_UQ_NEW = "media_assets_storage_key_key"


def _columns(table: str) -> set[str] | None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(table):
        return None
    return {c["name"] for c in insp.get_columns(table)}


def _rename(table: str, src: str, dst: str) -> bool:
    if context.is_offline_mode():  # cannot inspect; emit the unconditional rename
        op.alter_column(table, src, new_column_name=dst)
        return True
    cols = _columns(table)
    if cols is None or src not in cols or dst in cols:
        return False
    op.alter_column(table, src, new_column_name=dst)
    return True


def _rename_unique(old: str, new: str) -> None:
    if context.is_offline_mode():
        op.execute(f'ALTER INDEX IF EXISTS "{old}" RENAME TO "{new}"')
        return
    insp = sa.inspect(op.get_bind())
    names = {u["name"] for u in insp.get_unique_constraints("media_assets")}
    names |= {i["name"] for i in insp.get_indexes("media_assets")}
    if old in names and new not in names:
        op.execute(f'ALTER INDEX "{old}" RENAME TO "{new}"')
        # a unique constraint's backing index shares its name; PG renames the constraint with it


def upgrade() -> None:
    for table in _RENAMES:
        renamed = _rename(table, "cloudinary_public_id", "storage_key")
        if renamed and table == "media_assets":
            _rename_unique(_UQ_OLD, _UQ_NEW)

    if not context.is_offline_mode() and sa.inspect(op.get_bind()).has_table("storage_url_rewrite_log"):
        return

    op.create_table(
        "storage_url_rewrite_log",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("table_name", sa.Text, nullable=False),
        sa.Column("pk", sa.Text, nullable=False),
        sa.Column("column_name", sa.Text, nullable=False),
        sa.Column("json_path", sa.Text, nullable=True),
        sa.Column("old_value", sa.Text, nullable=False),
        sa.Column("new_value", sa.Text, nullable=False),
        sa.Column("rewritten_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    if context.is_offline_mode() or sa.inspect(op.get_bind()).has_table("storage_url_rewrite_log"):
        op.drop_table("storage_url_rewrite_log")

    for table in _RENAMES:
        renamed = _rename(table, "storage_key", "cloudinary_public_id")
        if renamed and table == "media_assets":
            _rename_unique(_UQ_NEW, _UQ_OLD)
