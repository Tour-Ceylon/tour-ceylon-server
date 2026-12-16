from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError

from app.integrations.storage import StorageError, StoredObject
from app.services import driver_avatar_service as mod
from app.services.driver_avatar_service import DriverAvatarService

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


@pytest.fixture
def svc():
    s = DriverAvatarService.__new__(DriverAvatarService)
    s.db = MagicMock()
    s.repo = MagicMock()
    s.driver = SimpleNamespace(id=uuid4(), status="approved")
    s.repo.get_driver_by_user_id.return_value = s.driver
    return s


@pytest.fixture
def store(monkeypatch):
    m = MagicMock()
    m.build_key.side_effect = lambda kind, owner, ext: f"pfx/{kind}/{owner}/k.{ext}"
    m.put.side_effect = lambda data, key, ct: StoredObject(
        key=key, url=f"https://cdn/{key}", bytes=len(data), width=None, height=None, format="png", content_type=ct
    )
    monkeypatch.setattr(mod, "storage", m)
    return m


def _pending(svc, monkeypatch, row):
    monkeypatch.setattr(svc, "_pending_or_503", lambda driver_id: row)


def test_upload_stores_key_and_url(svc, store, monkeypatch):
    _pending(svc, monkeypatch, None)
    sub = svc.submit(uuid4(), PNG, "image/png")
    store.build_key.assert_called_once_with("driver-avatars", svc.driver.id, "png")
    store.put.assert_called_once()
    assert sub.storage_key == f"pfx/driver-avatars/{svc.driver.id}/k.png"
    assert sub.image_url == f"https://cdn/{sub.storage_key}"
    store.delete.assert_not_called()


def test_replace_deletes_previous_object(svc, store, monkeypatch):
    prev = SimpleNamespace(status=mod.PENDING, storage_key="old/key.png")
    _pending(svc, monkeypatch, prev)
    svc.submit(uuid4(), PNG, "image/png")
    assert prev.status == mod.WITHDRAWN
    store.delete.assert_called_once_with("old/key.png")


def test_replace_tolerates_null_previous_key(svc, store, monkeypatch):
    prev = SimpleNamespace(status=mod.PENDING, storage_key=None)
    _pending(svc, monkeypatch, prev)
    svc.submit(uuid4(), PNG, "image/png")
    store.delete.assert_not_called()


def test_withdraw_deletes_object(svc, store, monkeypatch):
    pending = SimpleNamespace(status=mod.PENDING, storage_key="k/a.png")
    _pending(svc, monkeypatch, pending)
    svc.withdraw(uuid4())
    assert pending.status == mod.WITHDRAWN
    store.delete.assert_called_once_with("k/a.png")


def test_withdraw_null_key_tolerated(svc, store, monkeypatch):
    pending = SimpleNamespace(status=mod.PENDING, storage_key=None)
    _pending(svc, monkeypatch, pending)
    svc.withdraw(uuid4())
    store.delete.assert_not_called()


def test_withdraw_cleanup_failure_does_not_fail_flow(svc, store, monkeypatch):
    pending = SimpleNamespace(status=mod.PENDING, storage_key="k/a.png")
    _pending(svc, monkeypatch, pending)
    store.delete.side_effect = StorageError("boom")
    assert svc.withdraw(uuid4()) is pending
    assert pending.status == mod.WITHDRAWN


def test_replace_cleanup_failure_does_not_fail_flow(svc, store, monkeypatch):
    prev = SimpleNamespace(status=mod.PENDING, storage_key="old.png")
    _pending(svc, monkeypatch, prev)
    store.delete.side_effect = StorageError("boom")
    svc.submit(uuid4(), PNG, "image/png")


def test_storage_failure_gives_502_and_no_row(svc, store, monkeypatch):
    _pending(svc, monkeypatch, None)
    store.put.side_effect = StorageError("down")
    with pytest.raises(HTTPException) as e:
        svc.submit(uuid4(), PNG, "image/png")
    assert e.value.status_code == 502
    svc.db.add.assert_not_called()
    svc.db.commit.assert_not_called()


def test_db_failure_cleans_up_uploaded_object(svc, store, monkeypatch):
    prev = SimpleNamespace(status=mod.PENDING, storage_key="old.png")
    _pending(svc, monkeypatch, prev)
    svc.db.commit.side_effect = RuntimeError("db down")
    with pytest.raises(RuntimeError):
        svc.submit(uuid4(), PNG, "image/png")
    svc.db.rollback.assert_called()
    store.delete.assert_called_once_with(f"pfx/driver-avatars/{svc.driver.id}/k.png")


def test_missing_table_cleans_up_and_503(svc, store, monkeypatch):
    _pending(svc, monkeypatch, None)
    svc.db.commit.side_effect = OperationalError("x", {}, Exception("y"))
    with pytest.raises(HTTPException) as e:
        svc.submit(uuid4(), PNG, "image/png")
    assert e.value.status_code == 503
    store.delete.assert_called_once()
