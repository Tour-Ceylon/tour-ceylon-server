"""Rewrite stored Cloudinary URLs to Cloudflare R2 URLs (MIGRATION_PLAN.md task 10).

Usage (run from the repo root, with DATABASE_URL and R2_* in the environment/.env):

    # 1. Dry run (default). Read-only. Prints per-column diff counts and samples.
    python scripts/storage/rewrite_urls.py
    python scripts/storage/rewrite_urls.py --limit 50 --only media_assets,drivers

    # 2. Apply. Needs R2_PUBLIC_BASE_URL set and --yes. HEADs every target key
    #    in R2 first (disable with --no-verify-exists).
    python scripts/storage/rewrite_urls.py --apply --yes

    # 3. Roll back using storage_url_rewrite_log.
    python scripts/storage/rewrite_urls.py --revert --yes

Options: --batch-size 500, --limit N (max candidate rows examined per target),
--checkpoint PATH (resume file for --apply; --restart ignores it), --only a,b.

Mapping (see urlmap.py): key = path after /upload/(v123/)?, URL-decoded;
new URL = R2_PUBLIC_BASE_URL + "/" + quoted key. URLs with transformation or
signature segments are reported and left alone.

Behaviour
- One DB transaction per batch (default 500 rows, ordered by primary key);
  every changed value is inserted into storage_url_rewrite_log in the SAME
  transaction as the UPDATE. If a batch fails, it is retried row by row and the
  failing rows are reported.
- Idempotent: only values still containing res.cloudinary.com are touched, so
  a re-run changes nothing. Objects missing in R2 are reported and the whole
  value (and its sibling key) is left untouched.
- media_assets / driver_avatar_submissions: the URL column is rewritten and
  storage_key is set to the FULL key (with extension). media_assets rows whose
  storage_key starts with 'listing-projection/' or 'legacy/' keep their key
  (media_service delete logic depends on that prefix); only secure_url changes.
- JSONB (users.business_profile.documents[], stay_properties.media[],
  stay_room_types.images[]): a deep copy is mutated and assigned back as a new
  object. Items get storageKey = key; stay media/room images also get the
  deprecated alias cloudinaryPublicId = key. One log row per changed json_path
  (paths are relative to the column value, e.g. "[2].url" or "documents[0].url").

Revert semantics (--revert)
- Log rows are replayed newest first. For each row the current value is checked:
  if it still equals new_value it is set back to old_value and the log row is
  DELETED in the same transaction; if it has changed since (edited by someone
  else) or the row no longer exists, it is left alone, the log row is kept and
  it is reported as a conflict. Re-running a revert is therefore idempotent.
- old_value '' means the column/field was NULL and is restored to NULL (this is
  how a previously empty storage_key is logged).
- storageKey keys that were ADDED to JSON items (no previous value) are not
  logged and not removed on revert; they are harmless to old code. Existing
  values of storageKey / cloudinaryPublicId that were overwritten ARE logged
  and restored.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.storage.urlmap import CANDIDATE_LIKE, is_cloudinary_url, map_cloudinary_url  # noqa: E402

PROTECTED_KEY_PREFIXES = ("listing-projection/", "legacy/")
DEFAULT_CHECKPOINT = Path(__file__).with_name(".rewrite_urls_checkpoint.json")
PLACEHOLDER_BASE = "https://R2_PUBLIC_BASE_URL.invalid"

# --------------------------------------------------------------------------- #
# Lightweight table definitions (independent of the app models so they work on
# SQLite in tests; types match Postgres closely enough for Core statements).
# --------------------------------------------------------------------------- #
_META = sa.MetaData()
_UUID = sa.Uuid(as_uuid=False)
_JSON = sa.JSON().with_variant(JSONB(), "postgresql")


def _table(name: str, *cols: sa.Column) -> sa.Table:
    return sa.Table(name, _META, sa.Column("id", _UUID, primary_key=True), *cols)


TABLES: dict[str, sa.Table] = {
    "media_assets": _table(
        "media_assets", sa.Column("secure_url", sa.String), sa.Column("storage_key", sa.String)
    ),
    "driver_avatar_submissions": _table(
        "driver_avatar_submissions", sa.Column("image_url", sa.Text), sa.Column("storage_key", sa.String)
    ),
    "drivers": _table(
        "drivers",
        sa.Column("license_photo_url", sa.Text),
        sa.Column("nic_photo_url", sa.Text),
        sa.Column("vehicle_registration_doc_url", sa.Text),
        sa.Column("insurance_doc_url", sa.Text),
        sa.Column("police_clearance_doc_url", sa.Text),
    ),
    "listing_media": _table("listing_media", sa.Column("url", sa.String)),
    "vehicle_categories": _table("vehicle_categories", sa.Column("image_url", sa.Text)),
    "vendor_commission_settlements": _table(
        "vendor_commission_settlements", sa.Column("receipt_url", sa.String)
    ),
    "users": _table("users", sa.Column("business_profile", _JSON)),
    "stay_properties": _table("stay_properties", sa.Column("media", _JSON)),
    "stay_room_types": _table("stay_room_types", sa.Column("images", _JSON)),
}

LOG = sa.Table(
    "storage_url_rewrite_log",
    _META,
    sa.Column("id", sa.BigInteger().with_variant(sa.Integer, "sqlite"), primary_key=True, autoincrement=True),
    sa.Column("table_name", sa.Text, nullable=False),
    sa.Column("pk", sa.Text, nullable=False),
    sa.Column("column_name", sa.Text, nullable=False),
    sa.Column("json_path", sa.Text),
    sa.Column("old_value", sa.Text, nullable=False),
    sa.Column("new_value", sa.Text, nullable=False),
    sa.Column("rewritten_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
)


@dataclass(frozen=True)
class ScalarTarget:
    table: str
    url_columns: tuple[str, ...]
    key_column: str | None = None  # storage_key, derived from url_columns[0]

    kind = "scalar"

    @property
    def name(self) -> str:
        return self.table

    @property
    def columns(self) -> tuple[str, ...]:
        return self.url_columns + ((self.key_column,) if self.key_column else ())


@dataclass(frozen=True)
class JsonTarget:
    table: str
    column: str
    list_key: str | None  # None: column value is the list; else column is a dict holding it
    alias: bool  # also write deprecated cloudinaryPublicId alias

    kind = "json"

    @property
    def name(self) -> str:
        return self.table

    @property
    def columns(self) -> tuple[str, ...]:
        return (self.column,)


TARGETS: tuple[ScalarTarget | JsonTarget, ...] = (
    ScalarTarget("media_assets", ("secure_url",), "storage_key"),
    ScalarTarget("driver_avatar_submissions", ("image_url",), "storage_key"),
    ScalarTarget(
        "drivers",
        (
            "license_photo_url",
            "nic_photo_url",
            "vehicle_registration_doc_url",
            "insurance_doc_url",
            "police_clearance_doc_url",
        ),
    ),
    JsonTarget("users", "business_profile", "documents", False),
    JsonTarget("stay_properties", "media", None, True),
    JsonTarget("stay_room_types", "images", None, True),
    ScalarTarget("listing_media", ("url",)),
    ScalarTarget("vehicle_categories", ("image_url",)),
    ScalarTarget("vendor_commission_settlements", ("receipt_url",)),
)


# --------------------------------------------------------------------------- #
# Planning (pure; no DB writes)
# --------------------------------------------------------------------------- #
@dataclass
class Change:
    table: str
    pk: str
    column: str
    json_path: str | None
    old: str
    new: str

    @property
    def label(self) -> str:
        return f"{self.table}.{self.column}" + (f"{self.json_path}" if self.json_path else "")


@dataclass
class Issue:
    table: str
    pk: str
    column: str
    where: str
    value: str
    # missing_in_r2 | transformation | signed | empty_key | unrecognized_cloudinary_url
    # | too_long | duplicate_target_key | key_already_exists | changed_concurrently
    reason: str


@dataclass
class RowPlan:
    pk: str
    changes: list[Change] = field(default_factory=list)
    scalar_updates: dict[str, Any] = field(default_factory=dict)
    json_updates: dict[str, Any] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    snapshot: dict[str, Any] = field(default_factory=dict)  # column values the plan was made from


# Column length limits (String(n)) that a rewritten value must fit in.
MAX_LENGTHS: dict[tuple[str, str], int] = {
    ("driver_avatar_submissions", "storage_key"): 255,
    ("vendor_commission_settlements", "receipt_url"): 500,
}


ExistsFn = Callable[[str], bool]


def _resolve(url: Any, base: str, exists_fn: ExistsFn | None):
    """-> (mapping | None, issue_reason | None)."""
    m = map_cloudinary_url(url, base)
    if m is None:
        if is_cloudinary_url(url):  # fetch/private/authenticated, res-N hosts, embedded in text...
            return None, "unrecognized_cloudinary_url"
        return None, None
    if not m.ok:
        return None, m.skip_reason
    if exists_fn is not None and not exists_fn(m.key):
        return None, "missing_in_r2"
    return m, None


def plan_scalar_row(
    target: ScalarTarget, row: Mapping[str, Any], base: str, exists_fn: ExistsFn | None = None
) -> RowPlan:
    pk = str(row["id"])
    plan = RowPlan(pk=pk, snapshot={c: row[c] for c in target.columns})
    for idx, col in enumerate(target.url_columns):
        old = row[col]
        m, reason = _resolve(old, base, exists_fn)
        if reason:
            plan.issues.append(Issue(target.table, pk, col, col, old, reason))
            continue
        if m is None:
            continue
        new_key = None
        if idx == 0 and target.key_column:
            old_key = row[target.key_column]
            protected = isinstance(old_key, str) and old_key.startswith(PROTECTED_KEY_PREFIXES)
            if not protected and old_key != m.key:
                new_key = m.key
        too_long = [
            (c, v)
            for c, v in ((col, m.new_url), (target.key_column, new_key))
            if v is not None and len(v) > MAX_LENGTHS.get((target.table, c), 10**9)
        ]
        if too_long:  # skip the url and its sibling key together
            plan.issues.append(Issue(target.table, pk, too_long[0][0], too_long[0][0], too_long[0][1], "too_long"))
            continue
        plan.scalar_updates[col] = m.new_url
        plan.changes.append(Change(target.table, pk, col, None, old, m.new_url))
        if new_key is not None:
            plan.scalar_updates[target.key_column] = new_key
            plan.changes.append(Change(target.table, pk, target.key_column, None, old_key or "", new_key))
    return plan


def rewrite_json_items(
    items: Any,
    base: str,
    *,
    path_prefix: str = "",
    alias: bool,
    exists_fn: ExistsFn | None = None,
) -> tuple[Any, list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """Rewrite Cloudinary URLs in a JSON list of media items (dicts or bare URL strings).

    Returns (new_items, changes, issues). ``changes`` = [(json_path, old, new)],
    ``issues`` = [(json_path, value, reason)]. The input is never mutated; if
    nothing changed the returned object equals (but is a copy of) the input.
    """

    out = copy.deepcopy(items)
    changes: list[tuple[str, str, str]] = []
    issues: list[tuple[str, str, str]] = []
    if not isinstance(out, list):
        return out, changes, issues

    for i, item in enumerate(out):
        base_path = f"{path_prefix}[{i}]"
        if isinstance(item, str):
            m, reason = _resolve(item, base, exists_fn)
            if reason:
                issues.append((base_path, item, reason))
            elif m:
                out[i] = m.new_url
                changes.append((base_path, item, m.new_url))
            continue
        if not isinstance(item, dict):
            continue
        old = item.get("url")
        m, reason = _resolve(old, base, exists_fn)
        if reason:
            issues.append((f"{base_path}.url", old, reason))
            continue
        if m is None:
            continue
        item["url"] = m.new_url
        changes.append((f"{base_path}.url", old, m.new_url))
        field_names = ["storageKey"]
        if alias:
            field_names.append("cloudinaryPublicId")
        if "cloudinary_public_id" in item:
            field_names.append("cloudinary_public_id")
        for name in field_names:
            prev = item.get(name)
            if prev != m.key:
                item[name] = m.key
                if isinstance(prev, str) and prev:  # only overwritten values are logged
                    changes.append((f"{base_path}.{name}", prev, m.key))
    return out, changes, issues


def _cloudinary_leaves(obj: Any, path: str = "") -> list[tuple[str, str]]:
    """(json_path, value) for every string leaf mentioning cloudinary.com (paths as in Change.json_path)."""
    if isinstance(obj, str):
        return [(path, obj)] if "cloudinary.com" in obj.lower() else []
    out: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += _cloudinary_leaves(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += _cloudinary_leaves(v, f"{path}[{i}]")
    return out


def plan_json_row(
    target: JsonTarget, row: Mapping[str, Any], base: str, exists_fn: ExistsFn | None = None
) -> RowPlan:
    pk = str(row["id"])
    plan = RowPlan(pk=pk, snapshot={target.column: copy.deepcopy(row[target.column])})
    value = row[target.column]
    if target.list_key is None:
        new_value, changes, issues = rewrite_json_items(value, base, alias=target.alias, exists_fn=exists_fn)
    else:
        new_value = copy.deepcopy(value)
        changes, issues = [], []
        if isinstance(value, dict) and isinstance(value.get(target.list_key), list):
            sub, changes, issues = rewrite_json_items(
                value[target.list_key],
                base,
                path_prefix=target.list_key,
                alias=target.alias,
                exists_fn=exists_fn,
            )
            new_value[target.list_key] = sub
    for path, old, new in changes:
        plan.changes.append(Change(target.table, pk, target.column, path, old, new))
    for path, val, reason in issues:
        plan.issues.append(Issue(target.table, pk, target.column, path, val, reason))
    # Any Cloudinary reference still left in the new JSON that no issue already covers
    # (e.g. a thumbnail field) is reported; the rest of the row is still rewritten.
    covered = {path for path, _, _ in issues}
    for path, leaf in _cloudinary_leaves(new_value):
        if path not in covered:
            plan.issues.append(Issue(target.table, pk, target.column, path, leaf, "leftover_cloudinary_url"))
    if changes:
        plan.json_updates[target.column] = new_value
    return plan


def plan_row(target, row, base, exists_fn=None) -> RowPlan:
    fn = plan_scalar_row if target.kind == "scalar" else plan_json_row
    return fn(target, row, base, exists_fn)


# --------------------------------------------------------------------------- #
# Apply
# --------------------------------------------------------------------------- #
def _candidate_filter(target, table: sa.Table):
    conds = []
    for col in target.columns if target.kind == "json" else target.url_columns:
        c = table.c[col]
        expr = sa.cast(c, sa.Text) if target.kind == "json" else c
        conds.append(expr.ilike(CANDIDATE_LIKE))
    return sa.or_(*conds)


def write_plan(session, target, plan: RowPlan) -> None:
    """UPDATE the row and insert its log rows. Caller owns the transaction."""
    if not plan.changes:
        return
    table = TABLES[target.table]
    values = {**plan.scalar_updates, **plan.json_updates}
    session.execute(sa.update(table).where(table.c.id == plan.pk).values(**values))
    session.execute(
        sa.insert(LOG),
        [
            {
                "table_name": c.table,
                "pk": c.pk,
                "column_name": c.column,
                "json_path": c.json_path,
                "old_value": c.old,
                "new_value": c.new,
            }
            for c in plan.changes
        ],
    )


@dataclass
class Stats:
    examined: int = 0
    changed_rows: int = 0
    changes: dict[str, int] = field(default_factory=dict)  # "table.column" -> count
    samples: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    failed_rows: list[tuple[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def record(self, plan: RowPlan, sample_size: int = 3) -> None:
        if plan.changes:
            self.changed_rows += 1
        for c in plan.changes:
            key = f"{c.table}.{c.column}"
            self.changes[key] = self.changes.get(key, 0) + 1
            bucket = self.samples.setdefault(key, [])
            if len(bucket) < sample_size:
                bucket.append((c.old, c.new))
        self.issues.extend(plan.issues)


def load_checkpoint(path: Path | None) -> dict[str, str]:
    if path and path.exists():
        try:
            return dict(json.loads(path.read_text()))
        except (OSError, ValueError):
            return {}
    return {}


def save_checkpoint(path: Path | None, data: dict[str, str]) -> None:
    if not path:
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def checkpoint_key(ident: str, target) -> str:
    return f"{ident}|{target.name}" if ident else target.name


def _snapshot_matches(current: Mapping[str, Any], plan: RowPlan) -> bool:
    return all(current[c] == v for c, v in plan.snapshot.items())


def _drop_changes(plan: RowPlan, reason: str, table: str, column: str, value: str) -> None:
    plan.changes.clear()
    plan.scalar_updates.clear()
    plan.json_updates.clear()
    plan.issues.append(Issue(table, plan.pk, column, column, value, reason))


def check_key_collisions(session, target, plans: list[RowPlan], seen: dict[str, str]) -> None:
    """Leave rows alone whose new storage_key duplicates another planned key or an existing one.

    ``seen`` maps new_key -> pk across all batches of this run. Read-only.
    """
    kc = getattr(target, "key_column", None)
    if not kc:
        return
    table = TABLES[target.table]
    pending: dict[str, RowPlan] = {}
    for p in plans:
        key = p.scalar_updates.get(kc)
        if key is None:
            continue
        if seen.get(key, p.pk) != p.pk or pending.get(key, p) is not p:
            _drop_changes(p, "duplicate_target_key", target.table, kc, key)
            continue
        seen[key] = p.pk
        pending[key] = p
    if not pending:
        return
    rows = session.execute(
        sa.select(table.c.id, table.c[kc]).where(table.c[kc].in_(list(pending)))
    ).all()
    for rid, key in rows:
        p = pending[key]
        if str(rid) != p.pk:
            _drop_changes(p, "key_already_exists", target.table, kc, key)


def process_target(
    session_factory,
    target,
    base: str,
    *,
    apply: bool,
    exists_fn: ExistsFn | None,
    batch_size: int = 500,
    limit: int | None = None,
    checkpoint_path: Path | None = None,
    resume: bool = True,
    ident: str = "",
) -> Stats:
    """Plan (and with apply=True, write) one target table, batch by batch.

    Read phase: unlocked SELECT + planning (R2 HEADs happen here, holding no
    locks). Write phase: new transaction, each row re-selected FOR UPDATE and
    compared with the plan's snapshot; rows that changed meanwhile are reported
    (changed_concurrently) and skipped.
    """
    table = TABLES[target.table]
    stats = Stats()
    ckey = checkpoint_key(ident, target)
    ckpt = load_checkpoint(checkpoint_path) if (apply and resume) else {}
    last = ckpt.get(ckey)
    if last is not None:
        msg = f"resumed {target.name} from checkpoint {last} ({checkpoint_path})"
        stats.notes.append(msg)
        print(f"WARNING: {msg}", file=sys.stderr)
    cols = [table.c.id] + [table.c[c] for c in target.columns]
    completed = False
    seen_keys: dict[str, str] = {}

    while True:
        n = batch_size if limit is None else min(batch_size, limit - stats.examined)
        if n <= 0:
            break
        session = session_factory()
        try:
            stmt = sa.select(*cols).where(_candidate_filter(target, table)).order_by(table.c.id).limit(n)
            if last is not None:
                stmt = stmt.where(table.c.id > last)
            rows = session.execute(stmt).mappings().all()
            if not rows:
                session.rollback()
                completed = True
                break
            # Planning may call R2 (HEAD); a StorageError here propagates and aborts
            # the run before any write for this batch. No locks are held.
            plans = [plan_row(target, r, base, exists_fn) for r in rows]
            check_key_collisions(session, target, plans, seen_keys)
            session.rollback()
            if apply:
                _write_batch(session, target, plans, stats)
            else:
                for p in plans:
                    stats.record(p)
            stats.examined += len(rows)
            last = str(rows[-1]["id"])
            if apply:
                ckpt[ckey] = last
                save_checkpoint(checkpoint_path, ckpt)
        finally:
            session.close()
        if len(rows) < n:
            completed = n == batch_size
            break
    if apply and completed and ckey in ckpt:
        # Finished the whole table: drop the resume point so later runs rescan it.
        ckpt.pop(ckey)
        save_checkpoint(checkpoint_path, ckpt)
    return stats


def _write_locked(session, target, plan: RowPlan, stats: Stats) -> bool:
    """Re-select the row FOR UPDATE, verify it is unchanged, write. Caller commits."""
    if not plan.changes:
        stats.record(plan)
        return True
    table = TABLES[target.table]
    current = (
        session.execute(
            sa.select(*[table.c[c] for c in target.columns]).where(table.c.id == plan.pk).with_for_update()
        )
        .mappings()
        .first()
    )
    if current is None or not _snapshot_matches(current, plan):
        stats.issues.extend(plan.issues)
        stats.issues.append(
            Issue(target.table, plan.pk, ",".join(target.columns), "", "", "changed_concurrently")
        )
        return False
    write_plan(session, target, plan)
    stats.record(plan)
    return True


def _write_batch(session, target, plans: list[RowPlan], stats: Stats) -> None:
    recorded_before = (stats.changed_rows, dict(stats.changes), len(stats.issues))
    try:
        for p in plans:
            _write_locked(session, target, p, stats)
        session.commit()
        return
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        msg = f"batch of {len(plans)} {target.table} rows failed ({type(exc).__name__}: {exc}); retrying row by row"
        logging.getLogger(__name__).warning(msg, exc_info=True)
        stats.notes.append(msg)
        # undo the optimistic bookkeeping of the failed batch
        stats.changed_rows, stats.changes, _ = recorded_before[0], recorded_before[1], None
        del stats.issues[recorded_before[2]:]
        stats.samples = {k: v for k, v in stats.samples.items() if k in stats.changes}
    for p in plans:
        try:
            _write_locked(session, target, p, stats)
            session.commit()
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            session.rollback()
            stats.failed_rows.append((f"{target.table}:{p.pk}", f"{type(exc).__name__}: {exc}"))
            stats.issues.extend(p.issues)


# --------------------------------------------------------------------------- #
# Revert
# --------------------------------------------------------------------------- #
_PATH_TOKEN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")


def parse_json_path(path: str) -> list[str | int]:
    tokens: list[str | int] = []
    for part in path.split("."):
        for m in _PATH_TOKEN.finditer(part):
            tokens.append(m.group(1) if m.group(1) else int(m.group(2)))
    return tokens


def _get_path(obj: Any, tokens: list[str | int]) -> Any:
    for t in tokens:
        obj = obj[t]
    return obj


def _set_path(obj: Any, tokens: list[str | int], value: Any) -> None:
    parent = _get_path(obj, tokens[:-1])
    parent[tokens[-1]] = value


def _restore_scalar(old: str) -> str | None:
    return None if old == "" else old


@dataclass
class RevertStats:
    reverted: int = 0
    conflicts: list[str] = field(default_factory=list)


def revert_batch(session, log_rows: list[Mapping[str, Any]], stats: RevertStats) -> None:
    """Revert one batch of log rows (newest first). Caller commits."""
    groups: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for r in log_rows:
        groups.setdefault((r["table_name"], r["pk"], r["column_name"]), []).append(r)

    for (tname, pk, cname), rows in groups.items():
        table = TABLES.get(tname)
        if table is None or cname not in table.c:
            stats.conflicts.extend(f"log#{r['id']} unknown target {tname}.{cname}" for r in rows)
            continue
        current = session.execute(
            sa.select(table.c[cname]).where(table.c.id == pk).with_for_update()
        ).first()
        if current is None:
            stats.conflicts.extend(f"log#{r['id']} row {tname}:{pk} no longer exists" for r in rows)
            continue
        value = current[0]
        done: list[int] = []
        if rows[0]["json_path"] is None:
            for r in rows:  # normally exactly one
                if value == r["new_value"]:
                    value = _restore_scalar(r["old_value"])
                    done.append(r["id"])
                else:
                    stats.conflicts.append(f"log#{r['id']} {tname}.{cname}[{pk}] changed since rewrite")
        else:
            value = copy.deepcopy(value)
            for r in rows:
                try:
                    tokens = parse_json_path(r["json_path"])
                    if _get_path(value, tokens) == r["new_value"]:
                        _set_path(value, tokens, r["old_value"])
                        done.append(r["id"])
                        continue
                except (KeyError, IndexError, TypeError):
                    pass
                stats.conflicts.append(
                    f"log#{r['id']} {tname}.{cname}{r['json_path']}[{pk}] changed since rewrite"
                )
        if done:
            session.execute(sa.update(table).where(table.c.id == pk).values({cname: value}))
            session.execute(sa.delete(LOG).where(LOG.c.id.in_(done)))
            stats.reverted += len(done)


def run_revert(session_factory, *, batch_size: int = 500, limit: int | None = None, only: set[str] | None = None) -> RevertStats:
    stats = RevertStats()
    cursor: int | None = None
    seen = 0
    while True:
        n = batch_size if limit is None else min(batch_size, limit - seen)
        if n <= 0:
            break
        session = session_factory()
        try:
            stmt = sa.select(LOG).order_by(LOG.c.id.desc()).limit(n)
            if cursor is not None:
                stmt = stmt.where(LOG.c.id < cursor)
            if only:
                stmt = stmt.where(LOG.c.table_name.in_(only))
            rows = session.execute(stmt).mappings().all()
            if not rows:
                session.rollback()
                break
            try:
                revert_batch(session, rows, stats)
                session.commit()
            except Exception:
                session.rollback()
                raise
            cursor = rows[-1]["id"]
            seen += len(rows)
        finally:
            session.close()
        if len(rows) < n:
            break
    return stats


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _print_stats(name: str, s: Stats) -> None:
    print(f"\n== {name}: examined {s.examined} candidate rows, {s.changed_rows} rows to change")
    for col, n in sorted(s.changes.items()):
        print(f"   {col}: {n} change(s)")
        for old, new in s.samples.get(col, []):
            print(f"      - {old}\n      + {new}")
    reasons: dict[str, int] = {}
    for i in s.issues:
        reasons[i.reason] = reasons.get(i.reason, 0) + 1
    for reason, n in sorted(reasons.items()):
        print(f"   ! {reason}: {n} value(s) left unchanged")
    for i in s.issues[:10]:
        print(f"      {i.reason}: {i.table}:{i.pk} {i.where} {i.value}")
    for note in s.notes:
        print(f"   note: {note}")
    for ident, err in s.failed_rows:
        print(f"   !! FAILED {ident}: {err}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Rewrite Cloudinary URLs to R2 URLs (dry-run by default).")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write changes (needs --yes)")
    mode.add_argument("--revert", action="store_true", help="restore old values from storage_url_rewrite_log (needs --yes)")
    p.add_argument("--yes", action="store_true", help="confirm --apply / --revert")
    p.add_argument("--batch-size", type=int, default=500)
    p.add_argument("--limit", type=int, default=None, help="max candidate rows examined per target")
    p.add_argument("--only", default=None, help="comma-separated table names")
    p.add_argument(
        "--verify-exists",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="HEAD each target key in R2 (default: on for --apply, off for dry-run)",
    )
    p.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    p.add_argument("--restart", action="store_true", help="ignore an existing checkpoint")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.batch_size < 1:
        print("--batch-size must be >= 1", file=sys.stderr)
        return 2
    only = {t.strip() for t in args.only.split(",")} if args.only else None
    if only and not only <= set(TABLES):
        print(f"Unknown table(s): {sorted(only - set(TABLES))}", file=sys.stderr)
        return 2

    from app.config.database import SessionLocal  # lazy: needs DATABASE_URL
    from app.config.settings import settings

    if args.revert:
        if not args.yes:
            print("Refusing to --revert without --yes", file=sys.stderr)
            return 2
        rs = run_revert(SessionLocal, batch_size=args.batch_size, limit=args.limit, only=only)
        if args.checkpoint.exists():
            args.checkpoint.unlink()  # a stale resume point would skip reverted rows
        print(f"Reverted {rs.reverted} value(s); {len(rs.conflicts)} conflict(s) left in the log.")
        for c in rs.conflicts[:20]:
            print("  conflict:", c)
        return 1 if rs.conflicts else 0

    base = (settings.R2_PUBLIC_BASE_URL or "").strip()
    if args.apply:
        if not base:
            print("Refusing to --apply: R2_PUBLIC_BASE_URL is not set", file=sys.stderr)
            return 2
        if not args.yes:
            print("Refusing to --apply without --yes", file=sys.stderr)
            return 2
    elif not base:
        print(f"[dry-run] R2_PUBLIC_BASE_URL not set; previewing with {PLACEHOLDER_BASE}", file=sys.stderr)
        base = PLACEHOLDER_BASE

    verify = args.verify_exists if args.verify_exists is not None else args.apply
    exists_fn: ExistsFn | None = None
    if verify:
        from app.integrations import storage

        cache: dict[str, bool] = {}

        def exists_fn(key: str) -> bool:  # noqa: F811
            if key not in cache:
                cache[key] = storage.exists(key)
            return cache[key]

    try:
        db_ident = str(SessionLocal.kw["bind"].url)  # password is masked by str()
    except Exception:  # noqa: BLE001
        db_ident = "db"
    ident = f"{db_ident}|{'apply' if args.apply else 'dry-run'}|{base}"
    print(f"Mode: {'APPLY' if args.apply else 'DRY-RUN'}; base={base}; verify-exists={bool(verify)}")
    total_failed = 0
    concurrent = 0
    for target in TARGETS:
        if only and target.name not in only:
            continue
        stats = process_target(
            SessionLocal,
            target,
            base,
            apply=args.apply,
            exists_fn=exists_fn,
            batch_size=args.batch_size,
            limit=args.limit,
            checkpoint_path=args.checkpoint,
            resume=not args.restart,
            ident=ident,
        )
        _print_stats(target.name, stats)
        total_failed += len(stats.failed_rows)
        concurrent += sum(1 for i in stats.issues if i.reason == "changed_concurrently")
    if total_failed:
        return 1
    if concurrent:
        print(
            f"\n{concurrent} row(s) changed while the script was running and were skipped "
            "(changed_concurrently): re-run to pick these up. Exiting with status 3.",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
