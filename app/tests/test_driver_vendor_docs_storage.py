import io
import os
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.config.settings import settings

settings.CLERK_JWT_PUBLIC_KEY = settings.CLERK_JWT_PUBLIC_KEY or "test-key"
settings.CLERK_ISSUER = settings.CLERK_ISSUER or "https://test.clerk.example"

from app.api.v1 import auth as auth_mod
from app.api.v1 import users as users_mod
from app.integrations.storage import StorageError, StoredObject

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
PDF = b"%PDF-1.4\n" + b"0" * 20


def _upload(name, data=PNG, ct="image/png"):
    return UploadFile(file=io.BytesIO(data), filename=name, headers=Headers({"content-type": ct}))


@pytest.fixture
def store(monkeypatch):
    m = MagicMock()
    counter = {"n": 0}

    def _build(kind, owner, ext):
        counter["n"] += 1
        return f"pfx/{kind}/{owner}/{counter['n']}.{ext}"

    m.build_key.side_effect = _build
    m.put.side_effect = lambda data, key, ct: StoredObject(
        key=key, url=f"https://cdn/{key}", bytes=len(data), width=None, height=None, format=None, content_type=ct
    )
    monkeypatch.setattr(auth_mod, "storage", m)
    monkeypatch.setattr(users_mod, "storage", m)
    return m


def _signup(monkeypatch, **files):
    captured = {}

    class FakeService:
        def __init__(self, db):
            pass

        def check_signup_account(self, email, current_user):
            return None

        def signup_driver(self, payload, current_user=None):
            captured["payload"] = payload
            if captured.get("fail"):
                raise captured["fail"]
            return {"ok": True}

    monkeypatch.setattr(auth_mod, "DriverService", FakeService)
    # Default: no committed driver row references the uploads.
    monkeypatch.setattr(auth_mod, "_committed_driver_uses_docs", lambda db, urls: False)
    return captured, FakeService


def _call_signup(**files):
    kwargs = dict(
        full_name="Nimal", nic_number="1999", email="nimal.s@example.com", phone="+9471",
        password=None, country="Sri Lanka", vehicle_model_preset_id=None,
        vehicle_make="Honda", vehicle_model="Vezel", vehicle_plate_number="CP 1", seats=4,
        luggage_capacities="[]", license_number=None, license_photo_url=None, nic_photo_url=None,
        vehicle_registration_doc_url=None, insurance_doc_url=None, police_clearance_doc_url=None,
        license_photo=None, nic_photo=None, vehicle_registration_doc=None, insurance_doc=None,
        police_clearance_doc=None, db=MagicMock(), current_user=None,
    )
    kwargs.update(files)
    return auth_mod.driver_signup(**kwargs)


def _five():
    return dict(
        license_photo=_upload("a.png"),
        nic_photo=_upload("b.png"),
        vehicle_registration_doc=_upload("c.pdf", PDF, "application/pdf"),
        insurance_doc=_upload("d.png"),
        police_clearance_doc=_upload("e.png"),
    )


def test_signup_uploads_all_docs_and_stores_urls(store, monkeypatch):
    captured, _ = _signup(monkeypatch)
    assert _call_signup(**_five()) == {"ok": True}
    assert store.put.call_count == 5
    store.delete.assert_not_called()
    p = captured["payload"]
    assert p.license_photo_url.startswith("https://cdn/pfx/driver-docs/")
    owner = p.license_photo_url.split("/")[5]
    assert len(owner) == 16 and owner != "nimal_s"
    # One random owner segment per request, shared by all docs, and not derived from the email.
    assert all(c.args[1].split("/")[2] == owner for c in store.put.call_args_list)
    assert all("nimal" not in c.args[1] for c in store.put.call_args_list)
    assert auth_mod._new_owner_segment() != auth_mod._new_owner_segment()
    assert p.vehicle_registration_doc_url.endswith(".pdf")
    assert p.police_clearance_doc_url.startswith("https://cdn/")
    assert store.put.call_args_list[2].args[2] == "application/pdf"


def test_signup_failure_deletes_all_uploaded_and_preserves_error(store, monkeypatch):
    captured, _ = _signup(monkeypatch)
    captured["fail"] = HTTPException(status_code=409, detail="exists")
    with pytest.raises(HTTPException) as exc:
        _call_signup(**_five())
    assert exc.value.status_code == 409 and exc.value.detail == "exists"
    uploaded = [c.args[1] for c in store.put.call_args_list]
    assert len(uploaded) == 5
    assert [c.args[0] for c in store.delete.call_args_list] == uploaded


def test_signup_unexpected_error_cleans_up_and_reraises(store, monkeypatch):
    captured, _ = _signup(monkeypatch)
    err = RuntimeError("boom")
    captured["fail"] = err
    with pytest.raises(RuntimeError) as exc:
        _call_signup(**_five())
    assert exc.value is err
    assert store.delete.call_count == 5


def test_signup_cleanup_errors_do_not_mask_original(store, monkeypatch):
    captured, _ = _signup(monkeypatch)
    captured["fail"] = HTTPException(status_code=409, detail="exists")
    store.delete.side_effect = StorageError("nope")
    with pytest.raises(HTTPException) as exc:
        _call_signup(**_five())
    assert exc.value.status_code == 409
    assert store.delete.call_count == 5


def test_storage_failure_on_third_doc_deletes_first_two(store, monkeypatch):
    _signup(monkeypatch)
    real = store.put.side_effect
    calls = {"n": 0}

    def flaky(data, key, ct):
        calls["n"] += 1
        if calls["n"] == 3:
            raise StorageError("down")
        return real(data, key, ct)

    store.put.side_effect = flaky
    with pytest.raises(HTTPException) as exc:
        _call_signup(**_five())
    assert exc.value.status_code == 502
    first_two = [c.args[1] for c in store.put.call_args_list[:2]]
    assert [c.args[0] for c in store.delete.call_args_list] == first_two


# ---------------------------------------------------------------------------
# Vendor documents
# ---------------------------------------------------------------------------

def _vendor_call(user, files, db=None):
    repo = MagicMock()
    repo.get_by_id.return_value = user
    current = SimpleNamespace(id=user.id, role=SimpleNamespace(value="VENDOR"))
    return users_mod.upload_vendor_documents(
        user_id=user.id, files=files, db=db or MagicMock(), user_repo=repo, current_user=current
    )


def test_vendor_upload_stores_url_and_storage_key(store):
    user = SimpleNamespace(id=uuid4(), business_profile={"documents": [{"url": "https://old/x.pdf", "name": "old"}]})
    out = _vendor_call(user, [_upload("a.png"), _upload("b.pdf", PDF, "application/pdf")])
    docs = out.business_profile["documents"]
    assert len(docs) == 3
    assert docs[0] == {"url": "https://old/x.pdf", "name": "old"}  # legacy entry preserved untouched
    assert docs[1]["storageKey"].startswith(f"pfx/vendor-docs/{user.id}/")
    assert docs[1]["url"] == f"https://cdn/{docs[1]['storageKey']}"
    assert docs[2]["storageKey"].endswith(".pdf")
    store.delete.assert_not_called()


def test_vendor_db_failure_deletes_uploaded_keys(store):
    user = SimpleNamespace(id=uuid4(), business_profile=None)
    db = MagicMock()
    db.commit.side_effect = RuntimeError("db down")
    with pytest.raises(HTTPException) as exc:
        _vendor_call(user, [_upload("a.png"), _upload("b.png")], db=db)
    assert exc.value.status_code == 500
    assert store.delete.call_count == 2


def test_vendor_storage_failure_cleans_up_and_502(store):
    user = SimpleNamespace(id=uuid4(), business_profile=None)
    real = store.put.side_effect
    n = {"i": 0}

    def flaky(data, key, ct):
        n["i"] += 1
        if n["i"] == 2:
            raise StorageError("down")
        return real(data, key, ct)

    store.put.side_effect = flaky
    with pytest.raises(HTTPException) as exc:
        _vendor_call(user, [_upload("a.png"), _upload("b.png")])
    assert exc.value.status_code == 502
    assert store.delete.call_count == 1


def test_vendor_cleanup_helper_tolerates_errors(store):
    store.delete.side_effect = StorageError("x")
    users_mod._delete_vendor_doc_keys(["a", "b"])
    assert store.delete.call_count == 2


def test_signup_failure_after_commit_does_not_delete(store, monkeypatch):
    """E.g. response serialization fails after the driver row was committed."""
    captured, _ = _signup(monkeypatch)
    captured["fail"] = RuntimeError("serialize failed")
    monkeypatch.setattr(auth_mod, "_committed_driver_uses_docs", lambda db, urls: True)
    with pytest.raises(RuntimeError):
        _call_signup(**_five())
    store.delete.assert_not_called()


@pytest.fixture
def sqlite_db():
    """Real in-memory SQLite session with just the drivers table (JSONB rendered as JSON)."""
    from sqlalchemy import create_engine
    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy.ext.compiler import compiles
    from sqlalchemy.orm import sessionmaker

    from app.models.driver import Driver

    @compiles(JSONB, "sqlite")
    def _jsonb_sqlite(type_, compiler, **kw):  # pragma: no cover - trivial
        return "JSON"

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Driver.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    yield session, Driver
    session.close()


def _driver(Driver, n, **urls):
    return Driver(
        user_id=uuid4(), nic_number=f"nic{n}", vehicle_make="Honda", vehicle_model="Vezel",
        vehicle_plate_number=f"plate{n}", seats=4, status="pending_review", is_online=False,
        is_active=True, **urls,
    )


def test_committed_check_against_real_sqlite_session(sqlite_db):
    db, Driver = sqlite_db
    # The committed row belongs to a user whose email has a mixed-case domain; the guard
    # matches on uploaded URLs only, so email normalization cannot hide the row.
    db.add(_driver(Driver, 1, license_photo_url="https://cdn/a", police_clearance_doc_url="https://cdn/e"))
    db.add(_driver(Driver, 2, nic_photo_url="https://cdn/other"))
    db.commit()
    check = auth_mod._committed_driver_uses_docs
    assert check(db, ["https://cdn/a", "https://cdn/b"]) is True
    assert check(db, ["https://cdn/zzz", "https://cdn/e"]) is True
    assert check(db, ["https://cdn/zzz"]) is False
    assert check(db, []) is False


def test_committed_check_ignores_uncommitted_and_is_conservative_on_error(sqlite_db):
    db, Driver = sqlite_db
    db.add(_driver(Driver, 1, license_photo_url="https://cdn/pending"))  # never committed
    assert auth_mod._committed_driver_uses_docs(db, ["https://cdn/pending"]) is False
    broken = MagicMock()
    broken.query.side_effect = RuntimeError("db gone")
    assert auth_mod._committed_driver_uses_docs(broken, ["https://cdn/a"]) is True


def test_vendor_refresh_failure_after_commit_does_not_delete(store):
    user = SimpleNamespace(id=uuid4(), business_profile=None)
    db = MagicMock()
    db.refresh.side_effect = RuntimeError("refresh failed")
    out = _vendor_call(user, [_upload("a.png")], db=db)
    assert out is user
    db.commit.assert_called_once()
    store.delete.assert_not_called()


def test_vendor_non_storage_error_in_upload_loop_cleans_up_and_reraises(store):
    user = SimpleNamespace(id=uuid4(), business_profile=None)
    real = store.put.side_effect
    n = {"i": 0}
    err = RuntimeError("unexpected")

    def flaky(data, key, ct):
        n["i"] += 1
        if n["i"] == 3:
            raise err
        return real(data, key, ct)

    store.put.side_effect = flaky
    with pytest.raises(RuntimeError) as exc:
        _vendor_call(user, [_upload("a.png"), _upload("b.png"), _upload("c.png")])
    assert exc.value is err
    assert store.delete.call_count == 2
