"""Tests for scripts/storage (urlmap, rewrite_urls, census). Mock/in-memory only."""

import copy
import io
import sys
import types
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from scripts.storage import census, rewrite_urls as rw
from scripts.storage.urlmap import map_cloudinary_url

BASE = "https://media.example.com/"
CL = "https://res.cloudinary.com/demo"


# ----------------------------- urlmap ------------------------------------- #
@pytest.mark.parametrize(
    "url,key",
    [
        (f"{CL}/image/upload/v123/tour-ceylon/listings/a/b.jpg", "tour-ceylon/listings/a/b.jpg"),
        (f"{CL}/image/upload/tour-ceylon/x.png", "tour-ceylon/x.png"),
        ("http://res.cloudinary.com/demo/raw/upload/v9/tour-ceylon/drivers/a/nic.pdf", "tour-ceylon/drivers/a/nic.pdf"),
        (f"{CL}/video/upload/v1/driver_avatars/1/v.mp4", "driver_avatars/1/v.mp4"),
        (f"{CL}/image/upload/v1/tour-ceylon/a%20b%C3%A9.jpg?_a=xyz#f", "tour-ceylon/a bé.jpg"),
    ],
)
def test_map_ok(url, key):
    m = map_cloudinary_url(url, BASE)
    assert m.ok and m.key == key
    assert m.new_url.startswith("https://media.example.com/") and "//" not in m.new_url[8:]


def test_map_quotes_key():
    m = map_cloudinary_url(f"{CL}/image/upload/v1/tour-ceylon/a%20b.jpg", BASE)
    assert m.new_url == "https://media.example.com/tour-ceylon/a%20b.jpg"


@pytest.mark.parametrize(
    "url,reason",
    [
        (f"{CL}/image/upload/w_300,h_200,c_fill/v1/tour-ceylon/a.jpg", "transformation"),
        (f"{CL}/image/upload/f_auto/tour-ceylon/a.jpg", "transformation"),
        (f"{CL}/image/upload/s--abc123--/v1/tour-ceylon/a.jpg", "signed"),
        (f"{CL}/image/upload/v1/", "empty_key"),
        (f"{CL}/image/upload/v1/../etc/passwd", "empty_key"),
    ],
)
def test_map_skips(url, reason):
    m = map_cloudinary_url(url, BASE)
    assert not m.ok and m.skip_reason == reason and m.key is None


@pytest.mark.parametrize(
    "url",
    [
        None,
        5,
        "",
        "https://example.com/a.jpg",
        "https://media.example.com/tour-ceylon/a.jpg",
        f"{CL}/image/fetch/https://x/y.jpg",
        f"{CL}/image/private/v1/a.jpg",
    ],
)
def test_map_non_cloudinary(url):
    assert map_cloudinary_url(url, BASE) is None


# ----------------------------- JSON rewrite -------------------------------- #
def _stay_media():
    return [
        {
            "url": f"{CL}/image/upload/v1/tour-ceylon/vendor-stays/u/a.jpg",
            "cloudinaryPublicId": "tour-ceylon/vendor-stays/u/a",
            "alt": "x",
        },
        {
            "url": "https://media.example.com/tour-ceylon/stays/u/new.jpg",
            "storageKey": "tour-ceylon/stays/u/new.jpg",
            "cloudinaryPublicId": "tour-ceylon/stays/u/new.jpg",
        },
        f"{CL}/image/upload/v2/tour-ceylon/s.jpg",
        {"url": f"{CL}/image/upload/w_10/v2/tour-ceylon/t.jpg"},
        {"nourl": True},
        7,
    ]


def test_rewrite_json_items_mixed():
    src = _stay_media()
    snapshot = copy.deepcopy(src)
    out, changes, issues = rw.rewrite_json_items(src, BASE, alias=True)
    assert src == snapshot  # input not mutated
    assert out is not src and out[0] is not src[0]
    assert out[0]["url"] == "https://media.example.com/tour-ceylon/vendor-stays/u/a.jpg"
    assert out[0]["storageKey"] == out[0]["cloudinaryPublicId"] == "tour-ceylon/vendor-stays/u/a.jpg"
    assert out[0]["alt"] == "x"
    assert out[1] == src[1]  # already rewritten: untouched
    assert out[2] == "https://media.example.com/tour-ceylon/s.jpg"
    assert out[3] == src[3] and out[4] == src[4] and out[5] == 7
    assert changes == [
        ("[0].url", src[0]["url"], out[0]["url"]),
        ("[0].cloudinaryPublicId", "tour-ceylon/vendor-stays/u/a", "tour-ceylon/vendor-stays/u/a.jpg"),
        ("[2]", src[2], out[2]),
    ]
    assert issues == [("[3].url", src[3]["url"], "transformation")]


def test_rewrite_json_items_idempotent_and_no_alias():
    out, _, _ = rw.rewrite_json_items(_stay_media(), BASE, alias=True)
    out2, changes2, _ = rw.rewrite_json_items(out, BASE, alias=True)
    assert changes2 == [] and out2 == out
    d, _, _ = rw.rewrite_json_items([{"url": f"{CL}/raw/upload/v1/a/b.pdf"}], BASE, alias=False)
    assert d == [{"url": "https://media.example.com/a/b.pdf", "storageKey": "a/b.pdf"}]


def test_rewrite_json_exists_fn_leaves_missing():
    out, changes, issues = rw.rewrite_json_items(
        _stay_media(), BASE, alias=True, exists_fn=lambda k: k.endswith("s.jpg")
    )
    assert out[0] == _stay_media()[0]
    assert out[2].startswith("https://media.example.com")
    assert ("[0].url", _stay_media()[0]["url"], "missing_in_r2") in issues
    assert len(changes) == 1


# ----------------------------- scalar plan --------------------------------- #
def test_plan_media_asset_keys():
    t = rw.TARGETS[0]
    url = f"{CL}/image/upload/v1/tour-ceylon/listings/1/a.jpg"
    p = rw.plan_scalar_row(t, {"id": "1", "secure_url": url, "storage_key": "tour-ceylon/listings/1/a"}, BASE)
    assert p.scalar_updates == {
        "secure_url": "https://media.example.com/tour-ceylon/listings/1/a.jpg",
        "storage_key": "tour-ceylon/listings/1/a.jpg",
    }
    assert [c.column for c in p.changes] == ["secure_url", "storage_key"]
    for pref in ("listing-projection/", "legacy/"):
        p = rw.plan_scalar_row(t, {"id": "2", "secure_url": url, "storage_key": pref + "abc"}, BASE)
        assert list(p.scalar_updates) == ["secure_url"]
    p = rw.plan_scalar_row(t, {"id": "3", "secure_url": "https://media.example.com/x.jpg", "storage_key": "x"}, BASE)
    assert not p.changes
    p = rw.plan_scalar_row(rw.TARGETS[1], {"id": "4", "image_url": url, "storage_key": None}, BASE)
    assert p.changes[1].old == "" and p.changes[1].new == "tour-ceylon/listings/1/a.jpg"


def test_plan_drivers_columns_independent():
    t = rw.TARGETS[2]
    row = {c: None for c in t.url_columns}
    row.update(
        id="d",
        nic_photo_url=f"{CL}/raw/upload/v1/tour-ceylon/drivers/e/nic.pdf",
        insurance_doc_url=f"{CL}/image/upload/c_fill/a.jpg",
    )
    p = rw.plan_scalar_row(t, row, BASE, exists_fn=lambda k: True)
    assert list(p.scalar_updates) == ["nic_photo_url"]
    assert [i.reason for i in p.issues] == ["transformation"]


# ----------------------------- DB (SQLite) --------------------------------- #
@pytest.fixture
def factory():
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    rw._META.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


def _id():
    return str(uuid.uuid4())


def _seed(factory):
    ids = {k: _id() for k in ("m1", "m2", "m3", "m4", "a1", "d1", "u1", "s1", "r1")}
    T = rw.TABLES
    with factory() as s:
        s.execute(
            sa.insert(T["media_assets"]),
            [
                {"id": ids["m1"], "secure_url": f"{CL}/image/upload/v1/tour-ceylon/listings/1/a.jpg",
                 "storage_key": "tour-ceylon/listings/1/a"},
                {"id": ids["m2"], "secure_url": f"{CL}/image/upload/v1/tour-ceylon/vendor-stays/u/p.jpg",
                 "storage_key": "listing-projection/xyz"},
                {"id": ids["m3"], "secure_url": "https://media.example.com/new.jpg", "storage_key": "new.jpg"},
                {"id": ids["m4"], "secure_url": f"{CL}/image/upload/v1/tour-ceylon/gone.jpg",
                 "storage_key": "tour-ceylon/gone"},
            ],
        )
        s.execute(
            sa.insert(T["driver_avatar_submissions"]),
            [{"id": ids["a1"], "image_url": f"{CL}/image/upload/v3/driver_avatars/9/x.png", "storage_key": None}],
        )
        s.execute(
            sa.insert(T["drivers"]),
            [{"id": ids["d1"], "nic_photo_url": f"{CL}/raw/upload/v1/tour-ceylon/drivers/e/nic.pdf"}],
        )
        s.execute(
            sa.insert(T["users"]),
            [{"id": ids["u1"], "business_profile": {"name": "V", "documents": [
                {"url": f"{CL}/raw/upload/v1/tour-ceylon/vendors/1/d.pdf", "name": "d"}]}}],
        )
        s.execute(sa.insert(T["stay_properties"]), [{"id": ids["s1"], "media": _stay_media()}])
        s.execute(sa.insert(T["stay_room_types"]), [{"id": ids["r1"], "images": ["x"]}])
        s.commit()
    return ids


def _dump(factory):
    out = {}
    with factory() as s:
        for name, t in rw.TABLES.items():
            out[name] = sorted((dict(r) for r in s.execute(sa.select(t)).mappings()), key=lambda r: r["id"])
    return copy.deepcopy(out)


def _run(factory, apply, **kw):
    kw.setdefault("exists_fn", None)
    return {t.name: rw.process_target(factory, t, BASE, apply=apply, **kw) for t in rw.TARGETS}


def _log(factory):
    with factory() as s:
        return [dict(r) for r in s.execute(sa.select(rw.LOG).order_by(rw.LOG.c.id)).mappings()]


def test_dry_run_writes_nothing(factory):
    _seed(factory)
    before = _dump(factory)
    res = _run(factory, False)
    assert _dump(factory) == before and _log(factory) == []
    assert res["media_assets"].changes == {"media_assets.secure_url": 3, "media_assets.storage_key": 2}
    assert res["stay_properties"].changes["stay_properties.media"] == 3  # url, alias, bare string


def test_apply_log_idempotency_and_revert(factory, tmp_path):
    ids = _seed(factory)
    before = _dump(factory)
    ck = tmp_path / "ck.json"
    _run(factory, True, batch_size=2, checkpoint_path=ck)
    after = _dump(factory)
    for t in ("driver_avatar_submissions", "drivers", "users"):
        assert not any("res.cloudinary.com" in str(v) for r in after[t] for v in r.values())
    T = rw.TABLES
    with factory() as s:
        def get(t, i, c):
            return s.execute(sa.select(T[t].c[c]).where(T[t].c.id == i)).scalar_one()

        assert get("media_assets", ids["m1"], "storage_key") == "tour-ceylon/listings/1/a.jpg"
        assert get("media_assets", ids["m2"], "storage_key") == "listing-projection/xyz"  # preserved
        assert get("media_assets", ids["m2"], "secure_url") == (
            "https://media.example.com/tour-ceylon/vendor-stays/u/p.jpg"
        )
        assert get("driver_avatar_submissions", ids["a1"], "storage_key") == "driver_avatars/9/x.png"
        doc = get("users", ids["u1"], "business_profile")["documents"][0]
        assert doc["storageKey"] == "tour-ceylon/vendors/1/d.pdf" and doc["url"].startswith(BASE)
    log = _log(factory)
    assert {(r["table_name"], r["column_name"], r["json_path"]) for r in log} >= {
        ("media_assets", "secure_url", None),
        ("media_assets", "storage_key", None),
        ("users", "business_profile", "documents[0].url"),
        ("stay_properties", "media", "[0].url"),
        ("stay_properties", "media", "[0].cloudinaryPublicId"),
        ("stay_properties", "media", "[2]"),
    }
    avatar = [r for r in log if r["table_name"] == "driver_avatar_submissions" and r["column_name"] == "storage_key"][0]
    assert avatar["old_value"] == "" and avatar["pk"] == ids["a1"]

    # idempotent: re-run changes nothing, no new log rows
    n = len(log)
    res = _run(factory, True, batch_size=2, checkpoint_path=ck, resume=False)
    assert all(s.changed_rows == 0 for s in res.values()) and len(_log(factory)) == n
    assert _dump(factory) == after

    # revert restores exact old values (except added storageKey keys, documented)
    rs = rw.run_revert(factory, batch_size=3)
    assert rs.conflicts == [] and rs.reverted == n and _log(factory) == []
    restored = _dump(factory)
    for t in ("media_assets", "driver_avatar_submissions", "drivers"):
        assert restored[t] == before[t]

    def strip(m):
        return [{k: v for k, v in i.items() if k != "storageKey"} if isinstance(i, dict) else i for i in m]

    assert strip(restored["stay_properties"][0]["media"]) == strip(before["stay_properties"][0]["media"])
    assert restored["users"][0]["business_profile"]["documents"][0]["url"] == (
        before["users"][0]["business_profile"]["documents"][0]["url"]
    )
    # revert is idempotent
    assert rw.run_revert(factory).reverted == 0
    # and a fresh apply works again
    _run(factory, True, resume=False, checkpoint_path=None)
    assert len(_log(factory)) == n


def test_revert_conflict_keeps_log(factory):
    ids = _seed(factory)
    _run(factory, True)
    t = rw.TABLES["media_assets"]
    with factory() as s:
        s.execute(sa.update(t).where(t.c.id == ids["m1"]).values(secure_url="https://other/x.jpg"))
        s.commit()
    rs = rw.run_revert(factory)
    assert len(rs.conflicts) == 1 and "changed since rewrite" in rs.conflicts[0]
    left = _log(factory)
    assert [(r["table_name"], r["column_name"]) for r in left] == [("media_assets", "secure_url")]


def test_verify_exists_missing_left_alone(factory):
    ids = _seed(factory)
    res = _run(factory, True, exists_fn=lambda k: "gone" not in k)
    assert [i.reason for i in res["media_assets"].issues] == ["missing_in_r2"]
    t = rw.TABLES["media_assets"]
    with factory() as s:
        row = s.execute(sa.select(t).where(t.c.id == ids["m4"])).mappings().one()
    assert row["secure_url"].startswith("https://res.cloudinary.com") and row["storage_key"] == "tour-ceylon/gone"


def test_batch_failure_falls_back_row_by_row(factory, monkeypatch):
    ids = _seed(factory)
    orig = rw.write_plan

    def flaky(session, target, plan):
        if plan.pk == ids["m1"]:
            raise RuntimeError("boom")
        return orig(session, target, plan)

    monkeypatch.setattr(rw, "write_plan", flaky)
    res = rw.process_target(factory, rw.TARGETS[0], BASE, apply=True, exists_fn=None, batch_size=10)
    assert [f[0] for f in res.failed_rows] == [f"media_assets:{ids['m1']}"]
    t = rw.TABLES["media_assets"]
    with factory() as s:
        urls = dict(s.execute(sa.select(t.c.id, t.c.secure_url)).all())
    assert "cloudinary" in urls[ids["m1"]] and "cloudinary" not in urls[ids["m2"]]


def test_checkpoint_resume_and_limit(factory, tmp_path):
    _seed(factory)
    ck = tmp_path / "ck.json"
    t = rw.TARGETS[0]
    s1 = rw.process_target(factory, t, BASE, apply=True, exists_fn=None, batch_size=1, limit=1, checkpoint_path=ck)
    assert s1.examined == 1 and rw.load_checkpoint(ck)["media_assets"]
    s2 = rw.process_target(factory, t, BASE, apply=True, exists_fn=None, batch_size=1, checkpoint_path=ck)
    assert s2.examined == 2  # the two remaining Cloudinary rows
    assert "media_assets" not in rw.load_checkpoint(ck)  # completed -> cleared


def test_parse_json_path():
    assert rw.parse_json_path("documents[0].url") == ["documents", 0, "url"]
    assert rw.parse_json_path("[12].cloudinaryPublicId") == [12, "cloudinaryPublicId"]


def test_apply_refusals(monkeypatch):
    monkeypatch.setitem(sys.modules, "app.config.database", types.SimpleNamespace(SessionLocal=object()))
    from app.config.settings import settings

    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", None)
    assert rw.main(["--apply", "--yes"]) == 2
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", "https://m.example.com")
    assert rw.main(["--apply"]) == 2
    assert rw.main(["--revert"]) == 2


# ----------------------------- census -------------------------------------- #
def test_census_counts_and_csv(factory):
    _seed(factory)
    engine = factory.kw["bind"]
    with engine.connect() as conn:
        cols = [
            (None, "media_assets", "secure_url"),
            (None, "users", "business_profile"),
            (None, "stay_properties", "media"),
            (None, "stay_room_types", "images"),
        ]
        counts = dict(census.count_cloudinary(conn, cols))
        assert counts == {
            "media_assets.secure_url": 3,
            "users.business_profile": 1,
            "stay_properties.media": 1,
            "stay_room_types.images": 0,
        }
        extras = dict(census.extra_counts(conn))
        assert extras["media_assets.storage_key[prefix=listing-projection/]"] == 1
        assert extras["media_assets.storage_key[prefix=legacy/]"] == 0
        assert extras["driver_avatar_submissions.storage_key[NULL]"] == 1
    buf = io.StringIO()
    census.write_csv([("a.b", 2)], buf)
    assert buf.getvalue() == "column,count\na.b,2\n"


# ----------------------------- review fixes -------------------------------- #
def _set(factory, table, pk, **vals):
    t = rw.TABLES[table]
    with factory() as s:
        s.execute(sa.update(t).where(t.c.id == pk).values(**vals))
        s.commit()


def _insert(factory, table, **vals):
    with factory() as s:
        s.execute(sa.insert(rw.TABLES[table]), [vals])
        s.commit()


def _target(name):
    return next(t for t in rw.TARGETS if t.table == name)


def test_census_excludes_rewrite_log_and_reports_it_informationally(factory):
    _seed(factory)
    _run(factory, True)
    assert len(_log(factory)) > 0
    with factory.kw["bind"].connect() as conn:
        cols = [
            (None, "storage_url_rewrite_log", "old_value"),
            (None, "alembic_version", "version_num"),
            (None, "media_assets", "secure_url"),
        ]
        counts = dict(census.count_cloudinary(conn, cols))
        assert list(counts) == ["media_assets.secure_url"]
        assert census.filter_columns(cols) == [cols[2]]
        extras = dict(census.extra_counts(conn))
        assert extras["storage_url_rewrite_log[rows,informational]"] == len(_log(factory))
    assert "storage_url_rewrite_log" in census.DISCOVERY_SQL.text
    assert "'ARRAY'" in census.DISCOVERY_SQL.text


def test_unrecognized_cloudinary_urls_reported_not_ignored():
    t = _target("listing_media")
    for url in (
        f"{CL}/image/fetch/https://x/y.jpg",
        f"{CL}/image/authenticated/s--a--/v1/x.jpg",
        "https://res-2.cloudinary.com/demo/image/upload/v1/a.jpg",
        "see https://res.cloudinary.com/demo/image/upload/v1/a.jpg now",
    ):
        p = rw.plan_scalar_row(t, {"id": "1", "url": url}, BASE)
        assert not p.changes and [i.reason for i in p.issues] == ["unrecognized_cloudinary_url"]
    _, changes, issues = rw.rewrite_json_items(
        [f"{CL}/image/fetch/x", {"url": f"{CL}/image/private/a.jpg"}], BASE, alias=True
    )
    assert changes == [] and [i[2] for i in issues] == ["unrecognized_cloudinary_url"] * 2


def test_too_long_values_reported_not_written():
    avatar = rw.TARGETS[1]
    url = f"{CL}/image/upload/v1/driver_avatars/" + "a" * 300 + ".png"
    p = rw.plan_scalar_row(avatar, {"id": "1", "image_url": url, "storage_key": None}, BASE)
    assert not p.changes and [i.reason for i in p.issues] == ["too_long"]
    receipt = _target("vendor_commission_settlements")
    url = f"{CL}/image/upload/v1/" + "%C3%A9" * 100 + ".png"  # percent-encoded URL stays long
    p = rw.plan_scalar_row(receipt, {"id": "1", "receipt_url": url}, BASE)
    assert not p.changes and [i.reason for i in p.issues] == ["too_long"]


def test_candidate_filter_is_case_insensitive(factory):
    _insert(factory, "listing_media", id=_id(), url="https://RES.CLOUDINARY.COM/demo/image/upload/v1/a.jpg")
    res = rw.process_target(factory, _target("listing_media"), BASE, apply=False, exists_fn=None)
    assert res.changed_rows == 1


def test_concurrent_change_during_planning_is_skipped(factory):
    ids = _seed(factory)

    def exists_fn(key):  # runs in the planning phase, no locks held
        if key.endswith("listings/1/a.jpg"):
            _set(factory, "media_assets", ids["m1"], secure_url="https://other/changed.jpg")
        return True

    res = rw.process_target(factory, rw.TARGETS[0], BASE, apply=True, exists_fn=exists_fn)
    assert "changed_concurrently" in [i.reason for i in res.issues] and res.changed_rows == 2
    t = rw.TABLES["media_assets"]
    with factory() as s:
        urls = dict(s.execute(sa.select(t.c.id, t.c.secure_url)).all())
    assert urls[ids["m1"]] == "https://other/changed.jpg"  # not clobbered
    assert urls[ids["m2"]].startswith(BASE)


def test_fallback_reselects_against_fresh_values(factory, monkeypatch, caplog):
    import logging

    ids = _seed(factory)
    orig = rw.write_plan
    state = {"first": True}

    def flaky(session, target, plan):
        if state["first"]:
            state["first"] = False
            # a concurrent writer sneaks in between the batch failure and the retry
            _set(factory, "media_assets", ids["m2"], secure_url="https://other/changed2.jpg")
            raise RuntimeError("boom")
        return orig(session, target, plan)

    monkeypatch.setattr(rw, "write_plan", flaky)
    with caplog.at_level(logging.WARNING):
        res = rw.process_target(factory, rw.TARGETS[0], BASE, apply=True, exists_fn=None, batch_size=10)
    assert any("boom" in r.getMessage() for r in caplog.records)  # original exception logged
    assert any("retrying row by row" in n for n in res.notes)
    assert [i.reason for i in res.issues if i.reason == "changed_concurrently"] == ["changed_concurrently"]
    assert res.failed_rows == []
    t = rw.TABLES["media_assets"]
    with factory() as s:
        urls = dict(s.execute(sa.select(t.c.id, t.c.secure_url)).all())
    assert urls[ids["m2"]] == "https://other/changed2.jpg"
    assert urls[ids["m1"]].startswith(BASE) and urls[ids["m4"]].startswith(BASE)
    assert res.changed_rows == 2 and len(_log(factory)) == 4  # no double bookkeeping / double log


def test_duplicate_and_existing_target_keys_reported(factory):
    a, b, c = _id(), _id(), _id()
    _insert(factory, "media_assets", id=a, secure_url=f"{CL}/image/upload/v1/tour-ceylon/x.jpg", storage_key="tour-ceylon/x")
    _insert(factory, "media_assets", id=b, secure_url=f"{CL}/image/upload/v2/tour-ceylon/x.jpg", storage_key="tour-ceylon/x2")
    _insert(factory, "media_assets", id=c, secure_url=f"{CL}/image/upload/v1/tour-ceylon/y.jpg", storage_key="tour-ceylon/yy")
    _insert(factory, "media_assets", id=_id(), secure_url="https://media.example.com/z.jpg", storage_key="tour-ceylon/y.jpg")
    before = _dump(factory)
    res = rw.process_target(factory, rw.TARGETS[0], BASE, apply=False, exists_fn=None, batch_size=2)
    assert sorted(i.reason for i in res.issues) == ["duplicate_target_key", "key_already_exists"]
    assert res.changed_rows == 1 and _dump(factory) == before
    # in apply mode the colliding rows are left alone too
    res = rw.process_target(factory, rw.TARGETS[0], BASE, apply=True, exists_fn=None)
    assert res.failed_rows == [] and res.changed_rows == 1


def test_checkpoint_resume_warning_and_identity(factory, tmp_path, capsys):
    _seed(factory)
    ck = tmp_path / "ck.json"
    t = rw.TARGETS[0]
    kw = dict(apply=True, exists_fn=None, batch_size=1, limit=1, checkpoint_path=ck)
    rw.process_target(factory, t, BASE, ident="db1|apply|b", **kw)
    assert list(rw.load_checkpoint(ck)) == ["db1|apply|b|media_assets"]
    capsys.readouterr()
    other = rw.process_target(factory, t, BASE, ident="db2|apply|b", **kw)
    assert "resumed" not in capsys.readouterr().err and not other.notes
    same = rw.process_target(factory, t, BASE, ident="db1|apply|b", **kw)
    assert "resumed media_assets from checkpoint" in capsys.readouterr().err and same.notes


def test_census_matches_res_n_and_uppercase_hosts(factory):
    _insert(factory, "listing_media", id=_id(), url="https://res-1.cloudinary.com/demo/image/upload/v1/a.jpg")
    _insert(factory, "listing_media", id=_id(), url="HTTPS://RES.CLOUDINARY.COM/demo/image/upload/v1/b.jpg")
    _insert(factory, "listing_media", id=_id(), url="https://media.example.com/c.jpg")
    with factory.kw["bind"].connect() as conn:
        counts = dict(census.count_cloudinary(conn, [(None, "listing_media", "url")]))
    assert counts == {"listing_media.url": 2}


def test_leftover_cloudinary_url_in_json_reported():
    t = _target("users")
    row = {"id": "u", "business_profile": {"documents": [
        {"url": f"{CL}/raw/upload/v1/a/d.pdf", "thumb": f"{CL}/image/upload/v1/a/t.jpg"},
        {"url": f"{CL}/image/upload/w_5/v1/a/x.jpg"},
    ], "logo": "https://RES.cloudinary.com/demo/image/upload/v1/l.png"}}
    p = rw.plan_json_row(t, row, BASE)
    assert p.json_updates["business_profile"]["documents"][0]["url"].startswith(BASE)  # still rewritten
    by_reason = {(i.where, i.reason) for i in p.issues}
    assert by_reason == {
        ("documents[1].url", "transformation"),  # not double reported as leftover
        ("documents[0].thumb", "leftover_cloudinary_url"),
        ("logo", "leftover_cloudinary_url"),
    }


def test_main_exit_code_3_when_rows_changed_concurrently(monkeypatch, capsys, tmp_path):
    from app.config.settings import settings

    stats = rw.Stats()
    stats.issues.append(rw.Issue("media_assets", "1", "secure_url", "", "", "changed_concurrently"))
    monkeypatch.setitem(sys.modules, "app.config.database", types.SimpleNamespace(SessionLocal=object()))
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", "https://m.example.com")
    monkeypatch.setattr(rw, "process_target", lambda *a, **k: stats)
    code = rw.main(["--apply", "--yes", "--no-verify-exists", "--only", "media_assets",
                    "--checkpoint", str(tmp_path / "c.json")])
    assert code == 3 and "re-run to pick these up" in capsys.readouterr().err
    stats.issues.clear()
    assert rw.main(["--apply", "--yes", "--no-verify-exists", "--only", "media_assets",
                    "--checkpoint", str(tmp_path / "c.json")]) == 0
