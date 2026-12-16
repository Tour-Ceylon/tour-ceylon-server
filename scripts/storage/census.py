"""Read-only census of Cloudinary URLs left in the database (MIGRATION_PLAN.md task 11).

Usage (run from the repo root; needs DATABASE_URL; PostgreSQL only):

    python scripts/storage/census.py                    # CSV of columns containing res.cloudinary.com
    python scripts/storage/census.py --all              # include zero-count columns
    python scripts/storage/census.py --fail-if-found    # exit 1 if any Cloudinary URL remains (CI / post-rewrite)

Every text / varchar / char / json / jsonb / ARRAY column (cast to text; storage_url_rewrite_log and
alembic_version are excluded) of every base table is
discovered via information_schema (json is cast to text) and the rows
containing '.cloudinary.com' (case-insensitive, so res-N hosts and upper-case hosts count) are counted. Output is CSV on stdout
("column,count" with a header), e.g. "media_assets.secure_url,412".

Extra informational rows (storage_url_rewrite_log[rows,informational] is the number of rewrite-log rows;
never counted for --fail-if-found; the column label is
suffixed with the condition):
    media_assets.storage_key[prefix=listing-projection/]
    media_assets.storage_key[prefix=legacy/]
    driver_avatar_submissions.storage_key[NULL]

Only SELECT statements are issued, and the session is set READ ONLY.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

import sqlalchemy as sa

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.storage.urlmap import CANDIDATE_LIKE  # noqa: E402  (same hosts the rewrite selects)

NEEDLE = "res.cloudinary.com"
# The rewrite log deliberately keeps every old Cloudinary URL, and alembic_version is bookkeeping:
# neither may count towards --fail-if-found. The log is reported as an informational row instead.
EXCLUDED_TABLES = frozenset({"storage_url_rewrite_log", "alembic_version"})

DISCOVERY_SQL = sa.text(
    """
    SELECT c.table_schema, c.table_name, c.column_name
    FROM information_schema.columns c
    JOIN information_schema.tables t
      ON t.table_schema = c.table_schema AND t.table_name = c.table_name
    WHERE t.table_type = 'BASE TABLE'
      AND c.table_schema NOT IN ('pg_catalog', 'information_schema')
      AND c.data_type IN ('text', 'character varying', 'character', 'json', 'jsonb', 'ARRAY')
      AND c.table_name NOT IN ('storage_url_rewrite_log', 'alembic_version')
    ORDER BY c.table_schema, c.table_name, c.ordinal_position
    """
)


def discover_columns(conn) -> list[tuple[str, str, str]]:
    return filter_columns([tuple(r) for r in conn.execute(DISCOVERY_SQL).all()])


def filter_columns(columns):
    return [c for c in columns if c[1] not in EXCLUDED_TABLES]


def label(schema: str | None, table: str, column: str) -> str:
    prefix = f"{schema}." if schema and schema != "public" else ""
    return f"{prefix}{table}.{column}"


def count_cloudinary(conn, columns: list[tuple[str | None, str, str]]) -> list[tuple[str, int]]:
    """Return [(label, count)] for each (schema, table, column)."""
    prep = conn.dialect.identifier_preparer
    out: list[tuple[str, int]] = []
    for schema, table, column in filter_columns(columns):
        qtable = (prep.quote_schema(schema) + "." if schema else "") + prep.quote(table)
        sql = f"SELECT COUNT(*) FROM {qtable} WHERE LOWER(CAST({prep.quote(column)} AS TEXT)) LIKE :needle"
        n = conn.execute(sa.text(sql), {"needle": CANDIDATE_LIKE}).scalar_one()
        out.append((label(schema, table, column), int(n)))
    return out


def extra_counts(conn) -> list[tuple[str, int]]:
    insp = sa.inspect(conn)
    out: list[tuple[str, int]] = []
    if insp.has_table("storage_url_rewrite_log"):
        n = conn.execute(sa.text("SELECT COUNT(*) FROM storage_url_rewrite_log")).scalar_one()
        out.append(("storage_url_rewrite_log[rows,informational]", int(n)))
    if insp.has_table("media_assets"):
        for prefix in ("listing-projection/", "legacy/"):
            n = conn.execute(
                sa.text("SELECT COUNT(*) FROM media_assets WHERE storage_key LIKE :p"), {"p": prefix + "%"}
            ).scalar_one()
            out.append((f"media_assets.storage_key[prefix={prefix}]", int(n)))
    if insp.has_table("driver_avatar_submissions"):
        n = conn.execute(
            sa.text("SELECT COUNT(*) FROM driver_avatar_submissions WHERE storage_key IS NULL")
        ).scalar_one()
        out.append(("driver_avatar_submissions.storage_key[NULL]", int(n)))
    return out


def write_csv(rows: list[tuple[str, int]], stream) -> None:
    w = csv.writer(stream, lineterminator="\n")
    w.writerow(["column", "count"])
    w.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Count Cloudinary URLs per text/JSON column (read-only).")
    p.add_argument("--fail-if-found", action="store_true", help="exit 1 if any Cloudinary URL remains")
    p.add_argument("--all", action="store_true", help="also print columns with zero matches")
    args = p.parse_args(argv)

    from app.config.database import engine  # lazy: needs DATABASE_URL

    with engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(sa.text("SET TRANSACTION READ ONLY"))
        counts = count_cloudinary(conn, discover_columns(conn))
        extras = extra_counts(conn)
        conn.rollback()

    found = [(c, n) for c, n in counts if n > 0]
    write_csv((counts if args.all else found) + extras, sys.stdout)
    total = sum(n for _, n in found)
    print(f"# total_cloudinary_values_in_{len(found)}_columns,{total}", file=sys.stderr)
    return 1 if (args.fail_if_found and found) else 0


if __name__ == "__main__":
    raise SystemExit(main())
