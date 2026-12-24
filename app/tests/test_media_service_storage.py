import io
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import UploadFile

from app.api.errors import AdminAPIError
from app.integrations.storage import StorageError, StoredObject
from app.models.enum import MediaOwnerType
from app.services import media_service
from app.services.media_service import MediaService


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setattr(media_service.settings, "R2_PUBLIC_BASE_URL", "https://cdn")
    service = MediaService.__new__(MediaService)
    service.db = MagicMock()
    service.media_repo = MagicMock()
    service.listing_repo = MagicMock()
    service.media_repo.get_cover_media.return_value = None
    service.media_repo.list_by_owner.return_value = []
    service.media_repo.create_media.side_effect = lambda **kw: SimpleNamespace(id=uuid4(), **kw)
    return service


@pytest.fixture
def store(monkeypatch):
    m = MagicMock()
    m.build_key.side_effect = lambda kind, owner, ext: f"pfx/{kind}/{owner}/k.{ext}"
    monkeypatch.setattr(media_service, "storage", m)
    return m


def _upload(content=b"img", ctype="image/png"):
    return UploadFile(file=io.BytesIO(content), filename="a", headers={"content-type": ctype})


def _stored(key):
    return StoredObject(key=key, url=f"https://cdn/{key}", bytes=3, width=10, height=20, format="png", content_type="image/png")


def test_upload_stores_key_url_metadata(svc, store):
    owner = SimpleNamespace(id=uuid4())
    store.put.side_effect = lambda data, key, ct: _stored(key)
    svc._upload_media(MediaOwnerType.LISTING, owner, [_upload()], None, False, None)
    store.build_key.assert_called_once_with("listings", owner.id, "png")
    kw = svc.media_repo.create_media.call_args.kwargs
    assert kw["storage_key"] == f"pfx/listings/{owner.id}/k.png"
    assert kw["secure_url"] == f"https://cdn/{kw['storage_key']}"
    assert (kw["format"], kw["width"], kw["height"], kw["bytes"]) == ("png", 10, 20, 3)
    assert kw["resource_type"] == "image"
    svc.db.commit.assert_called_once()


def test_batch_failure_cleans_up_uploaded(svc, store):
    owner = SimpleNamespace(id=uuid4())
    calls = []

    def put(data, key, ct):
        calls.append(key)
        if len(calls) == 2:
            raise StorageError("boom")
        return _stored(key)

    store.put.side_effect = put
    store.build_key.side_effect = lambda kind, o, ext: f"pfx/{len(calls)}.{ext}"
    with pytest.raises(AdminAPIError) as exc:
        svc._upload_media(MediaOwnerType.LISTING, owner, [_upload(), _upload()], None, False, None)
    assert exc.value.status_code == 502
    svc.db.rollback.assert_called_once()
    store.delete.assert_called_once_with("pfx/0.png")


def _media(key, url=None):
    return SimpleNamespace(id=uuid4(), storage_key=key, is_primary=False,
                           secure_url=url if url is not None else f"https://cdn/{key}")


def _delete(svc, key, url=None):
    owner = SimpleNamespace(id=uuid4(), cover_media_id=None, cover_image=None, gallery=[])
    media = _media(key, url)
    svc._get_owner = lambda *a: owner
    svc._get_owner_media_or_404 = lambda *a: media
    svc.delete_media(MediaOwnerType.LISTING, owner.id, media.id)
    return media


@pytest.mark.parametrize("key", ["listing-projection/abc/xyz", "legacy/old"])
def test_delete_skips_non_owned(svc, store, key):
    media = _delete(svc, key)
    store.delete.assert_not_called()
    svc.media_repo.delete_media.assert_called_once_with(media)


def test_delete_skips_legacy_cloudinary_row(svc, store):
    media = _delete(svc, "tour-ceylon/listings/1/a", "https://res.cloudinary.com/x/image/upload/v1/tour-ceylon/listings/1/a.jpg")
    store.delete.assert_not_called()
    svc.media_repo.delete_media.assert_called_once_with(media)


def test_delete_normal_calls_storage(svc, store):
    _delete(svc, "pfx/listings/1/k.png")
    store.delete.assert_called_once_with("pfx/listings/1/k.png")
    svc.media_repo.delete_media.assert_called_once()


def test_delete_storage_error_502(svc, store):
    store.delete.side_effect = StorageError("x")
    with pytest.raises(AdminAPIError) as exc:
        _delete(svc, "pfx/listings/1/k.png")
    assert exc.value.status_code == 502
    svc.media_repo.delete_media.assert_not_called()


def test_non_storage_error_after_put_cleans_up_and_reraises(svc, store):
    owner = SimpleNamespace(id=uuid4())
    store.put.side_effect = lambda data, key, ct: _stored(key)
    store.build_key.side_effect = lambda kind, o, ext: f"pfx/first.{ext}"
    bad = _upload(ctype="text/plain")
    with pytest.raises(AdminAPIError) as exc:
        svc._upload_media(MediaOwnerType.LISTING, owner, [_upload(), bad], None, False, None)
    assert exc.value.status_code == 400
    svc.db.rollback.assert_called_once()
    store.delete.assert_called_once_with("pfx/first.png")


def test_cleanup_failure_logs_warning(svc, store, caplog):
    store.delete.side_effect = StorageError("x")
    with caplog.at_level("WARNING", logger="app.media"):
        svc._cleanup_uploaded_assets(["pfx/a.png"])
    assert "pfx/a.png" in caplog.text


def test_delete_cover_releases_listing_fk_before_deleting_row(svc, store):
    """listings.cover_media_id references media_assets.id: it must be cleared before the row is deleted."""
    media = _media("tour-ceylon/listings/1/a", "https://res.cloudinary.com/x/image/upload/v1/a.jpg")
    media.is_primary = True
    owner = SimpleNamespace(id=uuid4(), cover_media_id=media.id, cover_image=None, gallery=[])
    svc._get_owner = lambda *a: owner
    svc._get_owner_media_or_404 = lambda *a: media
    svc.media_repo.get_next_cover_candidate.return_value = None
    order = MagicMock()
    order.attach_mock(svc.listing_repo.update_cover_media, "update_cover")
    order.attach_mock(svc.media_repo.delete_media, "delete_row")

    svc.delete_media(MediaOwnerType.LISTING, owner.id, media.id)

    names = [c[0] for c in order.mock_calls]
    assert names.index("update_cover") < names.index("delete_row")
    assert order.mock_calls[names.index("update_cover")].args == (owner, None)
