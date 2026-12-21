"""DATA-5: photos are uploaded on selection and only URLs are saved (R2 storage)."""
import base64
import os
import uuid
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.api.v1 import vendor_stays
from app.integrations import storage
from app.integrations.storage import StorageError, StoredObject
from app.models.user import User
from app.repositories.stay_repo import StayRepository

USER_ID = "00000000-0000-0000-0000-000000000001"
app = FastAPI()
app.include_router(vendor_stays.router, prefix="/vendor/stays")
app.dependency_overrides[vendor_stays.require_stay_vendor] = lambda: User(id=USER_ID)
client = TestClient(app)
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _fake_put_factory(calls):
    def fake_put(data, key, content_type):
        calls.append((len(data), key, content_type))
        return StoredObject(
            key=key, url=f"https://cdn.test/{key}", bytes=len(data), width=10, height=10,
            format=key.rsplit(".", 1)[-1], content_type=content_type,
        )

    return fake_put


def test_uploads_return_urls_and_keys(monkeypatch):
    calls = []
    monkeypatch.setattr(storage, "put", _fake_put_factory(calls))
    monkeypatch.setattr(storage, "build_key", lambda kind, owner, ext: f"{kind}/{owner}/{len(calls)}.{ext}")
    response = client.post("/vendor/stays/images", files=[("files", ("a.png", PNG, "image/png")), ("files", ("b.png", PNG, "image/png"))])
    assert response.status_code == 200
    images = response.json()["images"]
    assert [i["url"] for i in images] == [f"https://cdn.test/vendor-stays/{USER_ID}/0.png", f"https://cdn.test/vendor-stays/{USER_ID}/1.png"]
    for image in images:
        assert image["storageKey"] == image["cloudinaryPublicId"]
        assert image["storageKey"].startswith(f"vendor-stays/{USER_ID}/")
        assert (image["width"], image["height"], image["bytes"]) == (10, 10, len(PNG))
    assert all("tour-ceylon" not in key for _, key, _ in calls)


def test_rejects_non_images(monkeypatch):
    monkeypatch.setattr(storage, "put", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not upload")))
    response = client.post("/vendor/stays/images", files=[("files", ("x.pdf", b"%PDF", "application/pdf"))])
    assert response.status_code == 415


def test_rejects_oversized_and_empty(monkeypatch):
    monkeypatch.setattr(vendor_stays, "MAX_UPLOAD_IMAGE_BYTES", 100)
    monkeypatch.setattr(storage, "put", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not upload")))
    assert client.post("/vendor/stays/images", files=[("files", ("big.png", b"0" * 500, "image/png"))]).status_code == 413
    assert client.post("/vendor/stays/images", files=[("files", ("e.png", b"", "image/png"))]).status_code == 400


def test_storage_failure_is_a_502(monkeypatch):
    def boom(*a, **k):
        raise StorageError("down")

    monkeypatch.setattr(storage, "put", boom)
    assert client.post("/vendor/stays/images", files=[("files", ("a.png", PNG, "image/png"))]).status_code == 502


# ---- repository / room-type normalisation ----

def _data_url(payload=PNG, mime="image/png"):
    return f"data:{mime};base64," + base64.b64encode(payload).decode()


def test_data_url_is_uploaded_and_item_has_both_keys(monkeypatch):
    calls = []
    monkeypatch.setattr(storage, "put", _fake_put_factory(calls))
    vendor_id = uuid.uuid4()
    repo = StayRepository(db=None)
    out = repo._normalize_media_payload([{"url": _data_url(), "role": "cover"}], vendor_id)
    assert len(calls) == 1 and calls[0][2] == "image/png"
    item = out[0]
    assert item["url"] == f"https://cdn.test/{item['storageKey']}"
    assert item["storageKey"] == item["cloudinaryPublicId"]
    assert f"vendor-stays/{vendor_id}/" in item["storageKey"] and item["storageKey"].endswith(".png")
    assert item["role"] == "cover" and item["contentType"] == "image/png" and item["sortOrder"] == 0


def test_http_urls_pass_through_untouched(monkeypatch):
    monkeypatch.setattr(storage, "put", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not upload")))
    item = {"url": "https://res.cloudinary.com/x/old.jpg", "cloudinaryPublicId": "old", "role": "gallery"}
    out = StayRepository(db=None)._normalize_media_payload([item], uuid.uuid4())
    assert out == [item]


def test_room_type_images_use_same_helper(monkeypatch):
    from app.services.stay_inventory_service import StayInventoryService

    calls = []
    monkeypatch.setattr(storage, "put", _fake_put_factory(calls))
    service = StayInventoryService.__new__(StayInventoryService)
    service.db = None
    prop = SimpleNamespace(vendor_id=uuid.uuid4())
    out = service._upload_room_images(prop, [{"url": _data_url(mime="image/jpeg")}, {"url": "https://x/y.jpg"}])
    assert out[0]["storageKey"] == out[0]["cloudinaryPublicId"] and out[0]["storageKey"].endswith(".jpg")
    assert out[1] == {"url": "https://x/y.jpg"}
    assert len(calls) == 1


def test_storage_failure_propagates_from_normalize(monkeypatch):
    import pytest

    monkeypatch.setattr(storage, "put", lambda *a, **k: (_ for _ in ()).throw(StorageError("x")))
    with pytest.raises(StorageError):
        StayRepository(db=None)._normalize_media_payload([{"url": _data_url()}], uuid.uuid4())


def _project(items):
    added = []

    class FakeDB:
        def delete(self, obj): pass
        def flush(self): pass
        def add(self, obj):
            obj.id = obj.id or uuid.uuid4()
            added.append(obj)

    listing = SimpleNamespace(id=uuid.uuid4(), cover_media_id=None, media_assets=[])
    prop = SimpleNamespace(name="Villa", media=items)
    StayRepository(db=FakeDB())._create_listing_media_assets(listing, prop)
    return listing, added


def test_projection_keeps_listing_projection_prefix():
    listing, added = _project([{"url": "https://cdn.test/k.png", "storageKey": "vendor-stays/u/k.png", "cloudinaryPublicId": "vendor-stays/u/k.png"}])
    assert added[0].storage_key == f"listing-projection/{listing.id}/vendor-stays/u/k.png"
    assert added[0].storage_key.startswith(("listing-projection/",))
    from app.services.media_service import MediaService
    assert added[0].storage_key.startswith(MediaService.NON_OWNED_KEY_PREFIXES)


def test_projection_reads_legacy_keys():
    listing, added = _project([
        {"url": "https://a/1.png", "cloudinaryPublicId": "legacy1"},
        {"url": "https://a/2.png", "cloudinary_public_id": "legacy2"},
    ])
    assert [m.storage_key.rsplit("/", 1)[-1] for m in added] == ["legacy1", "legacy2"]
