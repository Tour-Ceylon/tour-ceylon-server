import struct
import zlib
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from app.integrations import storage
from app.integrations.storage import StorageError


def _png(w: int, h: int) -> bytes:
    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


@pytest.fixture
def cfg(monkeypatch):
    s = storage.settings
    monkeypatch.setattr(s, "R2_ACCOUNT_ID", "acct")
    monkeypatch.setattr(s, "R2_ACCESS_KEY_ID", "ak")
    monkeypatch.setattr(s, "R2_SECRET_ACCESS_KEY", "sk")
    monkeypatch.setattr(s, "R2_BUCKET", "bkt")
    monkeypatch.setattr(s, "R2_PUBLIC_BASE_URL", "https://media.example.com/")
    monkeypatch.setattr(s, "STORAGE_KEY_PREFIX", "pfx")
    clear = storage._get_client.cache_clear
    clear()
    yield s
    clear()


@pytest.fixture
def client(cfg, monkeypatch):
    c = MagicMock()
    monkeypatch.setattr(storage, "_get_client", lambda: c)
    return c


def test_put_image_success_and_args(client):
    data = _png(40, 30)
    obj = storage.put(data, "pfx/listings/1/a.png", "image/png")
    client.put_object.assert_called_once_with(
        Bucket="bkt",
        Key="pfx/listings/1/a.png",
        Body=data,
        ContentType="image/png",
        CacheControl="public, max-age=31536000, immutable",
    )
    assert obj.key == "pfx/listings/1/a.png"
    assert obj.url == "https://media.example.com/pfx/listings/1/a.png"
    assert obj.bytes == len(data)
    assert (obj.width, obj.height) == (40, 30)
    assert obj.format == "png"
    assert obj.content_type == "image/png"


def test_put_corrupt_image_dimensions_none(client):
    obj = storage.put(b"not an image", "pfx/x/1/a.jpg", "image/jpeg")
    assert obj.width is None and obj.height is None
    assert obj.format == "jpg"


def test_put_non_image(client):
    obj = storage.put(b"%PDF-1.4", "pfx/docs/1/a.pdf", "application/pdf")
    assert obj.width is None and obj.height is None
    assert obj.format == "pdf"
    assert obj.bytes == 8


def test_delete(client):
    storage.delete("pfx/a/b/c.png")
    client.delete_object.assert_called_once_with(Bucket="bkt", Key="pfx/a/b/c.png")


def test_public_url_trailing_slash(cfg, monkeypatch):
    assert storage.public_url("/k/a.png") == "https://media.example.com/k/a.png"
    monkeypatch.setattr(cfg, "R2_PUBLIC_BASE_URL", "https://m.example.com")
    assert storage.public_url("k/a.png") == "https://m.example.com/k/a.png"


def test_public_url_unset(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "R2_PUBLIC_BASE_URL", None)
    with pytest.raises(StorageError):
        storage.public_url("k")


def test_missing_config_raises(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "R2_BUCKET", None)
    with pytest.raises(StorageError):
        storage.put(b"x", "k.png", "image/png")
    with pytest.raises(StorageError):
        storage.delete("k")


def test_client_factory_settings(cfg, monkeypatch):
    import boto3

    created = MagicMock()
    fake = MagicMock(return_value=created)
    monkeypatch.setattr(boto3, "client", fake)
    assert storage._get_client() is created
    assert storage._get_client() is created  # cached
    assert fake.call_count == 1
    kwargs = fake.call_args.kwargs
    assert kwargs["endpoint_url"] == "https://acct.r2.cloudflarestorage.com"
    assert kwargs["region_name"] == "auto"
    cfg_obj = kwargs["config"]
    assert cfg_obj.signature_version == "s3v4"
    assert cfg_obj.connect_timeout == 15
    assert cfg_obj.read_timeout == 60
    assert cfg_obj.retries == {"max_attempts": 4, "mode": "standard"}


def _err():
    return ClientError({"Error": {"Code": "500", "Message": "boom"}}, "PutObject")


def test_put_client_error(client):
    client.put_object.side_effect = _err()
    with pytest.raises(StorageError):
        storage.put(b"x", "k.png", "image/png")


def test_delete_client_error(client):
    client.delete_object.side_effect = _err()
    with pytest.raises(StorageError):
        storage.delete("k")


def test_build_key_format(cfg):
    key = storage.build_key("listings", "abc-123", ".JPG")
    parts = key.split("/")
    assert parts[:3] == ["pfx", "listings", "abc-123"]
    name, ext = parts[3].rsplit(".", 1)
    assert ext == "jpg" and len(name) == 32 and int(name, 16) >= 0
    assert storage.build_key("a", "b", "png") != storage.build_key("a", "b", "png")


def test_build_key_sanitizes(cfg):
    key = storage.build_key("../etc/x", "a/../b\\c", "p/ng")
    assert key.count("/") == 3
    assert ".." not in key
    assert "\\" not in key
    assert key.endswith(".png")


def test_put_botocore_error_wrapped(client):
    client.put_object.side_effect = EndpointConnectionError(endpoint_url="https://x")
    with pytest.raises(StorageError):
        storage.put(b"x", "k.png", "image/png")


def test_delete_botocore_error_wrapped(client):
    client.delete_object.side_effect = EndpointConnectionError(endpoint_url="https://x")
    with pytest.raises(StorageError):
        storage.delete("k")


def test_put_no_client_call_when_base_url_unset(client, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "R2_PUBLIC_BASE_URL", None)
    with pytest.raises(StorageError):
        storage.put(b"x", "k.png", "image/png")
    client.put_object.assert_not_called()


def test_build_key_empty_segments(cfg):
    key = storage.build_key("", "", "png")
    assert key.startswith("pfx/misc/unknown/")


def test_build_key_strips_prefix_slashes(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "STORAGE_KEY_PREFIX", "/pfx/")
    assert storage.build_key("a", "b", "png").startswith("pfx/a/b/")


def test_leading_slash_key_normalized(client):
    obj = storage.put(b"x", "/pfx/a/b.png", "image/png")
    assert obj.key == "pfx/a/b.png"
    assert client.put_object.call_args.kwargs["Key"] == "pfx/a/b.png"
    storage.delete("/pfx/a/b.png")
    assert client.delete_object.call_args.kwargs["Key"] == "pfx/a/b.png"


@pytest.mark.parametrize("bad", ["", "/", "a/../b", "../x"])
def test_invalid_keys_rejected(client, bad):
    with pytest.raises(StorageError):
        storage.put(b"x", bad, "image/png")
    with pytest.raises(StorageError):
        storage.delete(bad)
    with pytest.raises(StorageError):
        storage.public_url(bad)
    client.put_object.assert_not_called()


def test_str_data_rejected(client):
    with pytest.raises(StorageError):
        storage.put("text", "k.txt", "text/plain")
    client.put_object.assert_not_called()


def test_format_prefers_key_extension(client):
    assert storage.put(b"x", "a/b.jpeg", "image/jpeg").format == "jpg"
    assert storage.put(b"x", "a/b.pdf", "application/octet-stream").format == "pdf"


def test_build_key_empty_prefix_no_leading_slash(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "STORAGE_KEY_PREFIX", "")
    key = storage.build_key("listings", "abc", "png")
    assert key.startswith("listings/abc/")
    assert not key.startswith("/")


def test_put_none_content_type_defaults_octet_stream(client):
    obj = storage.put(b"data", "pfx/x/a.bin", None)
    assert client.put_object.call_args.kwargs["ContentType"] == "application/octet-stream"
    assert obj.content_type == "application/octet-stream"


def test_exists_true(client):
    assert storage.exists("/pfx/a.png") is True
    client.head_object.assert_called_once_with(Bucket="bkt", Key="pfx/a.png")


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
def test_exists_false_on_not_found(client, code):
    client.head_object.side_effect = ClientError({"Error": {"Code": code}}, "HeadObject")
    assert storage.exists("pfx/a.png") is False


def test_exists_other_errors_wrapped(client):
    client.head_object.side_effect = ClientError(
        {"Error": {"Code": "403"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "HeadObject"
    )
    with pytest.raises(StorageError):
        storage.exists("pfx/a.png")
    client.head_object.side_effect = EndpointConnectionError(endpoint_url="x")
    with pytest.raises(StorageError):
        storage.exists("pfx/a.png")


def test_public_url_percent_encodes_key(cfg):
    assert storage.public_url("a b/é#?.jpg") == "https://media.example.com/a%20b/%C3%A9%23%3F.jpg"
    from scripts.storage.urlmap import r2_url_for_key

    key = "tour-ceylon/a b/é#?.jpg"
    assert storage.public_url(key) == r2_url_for_key(key, "https://media.example.com/")
