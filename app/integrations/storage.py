from __future__ import annotations

import io
import logging
import mimetypes
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import quote
from uuid import uuid4

from app.config.settings import settings

logger = logging.getLogger("app.storage")

CACHE_CONTROL = "public, max-age=31536000, immutable"

_UNSAFE_SEGMENT = re.compile(r"[^A-Za-z0-9_-]+")


class StorageError(Exception):
    """Raised when R2 storage configuration or operations fail."""


@dataclass
class StoredObject:
    key: str
    url: str
    bytes: int
    width: int | None
    height: int | None
    format: str | None
    content_type: str


def _require_config() -> None:
    if not (
        settings.R2_ACCOUNT_ID
        and settings.R2_ACCESS_KEY_ID
        and settings.R2_SECRET_ACCESS_KEY
        and settings.R2_BUCKET
    ):
        raise StorageError("R2 storage credentials are not fully configured")


@lru_cache
def _get_client():
    _require_config()
    try:
        import boto3  # type: ignore
        from botocore.config import Config  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise StorageError("boto3 is not installed") from exc

    config_kwargs = {
        "signature_version": "s3v4",
        "connect_timeout": 15,
        "read_timeout": 60,
        "retries": {"max_attempts": 4, "mode": "standard"},
        # Required for boto3/botocore >= 1.36 compatibility with Cloudflare R2
        # (avoids automatic x-amz-checksum-crc32 / streaming checksum rejections).
        "request_checksum_calculation": "when_required",
        "response_checksum_validation": "when_required",
    }
    try:
        client_config = Config(**config_kwargs)
    except TypeError:
        config_kwargs.pop("request_checksum_calculation", None)
        config_kwargs.pop("response_checksum_validation", None)
        client_config = Config(**config_kwargs)

    return boto3.client(
        "s3",
        endpoint_url=f"https://{settings.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=settings.R2_ACCESS_KEY_ID,
        aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=client_config,
    )


def _client_errors() -> tuple[type[Exception], ...]:
    try:
        from botocore.exceptions import BotoCoreError, ClientError  # type: ignore
    except ImportError:  # pragma: no cover
        return ()
    return (ClientError, BotoCoreError)


def _measure(data: bytes) -> tuple[int | None, int | None]:
    try:
        import imagesize  # type: ignore

        width, height = imagesize.get(io.BytesIO(data))
    except Exception:
        return None, None
    if not width or not height or width < 0 or height < 0:
        return None, None
    return int(width), int(height)


def _format_from(content_type: str, key: str) -> str | None:
    if "." in key.rsplit("/", 1)[-1]:
        fmt = key.rsplit(".", 1)[1].lower()
        if fmt:
            return "jpg" if fmt == "jpeg" else fmt
    ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) if content_type else None
    if ext:
        fmt = ext.lstrip(".").lower()
        return "jpg" if fmt in {"jpe", "jpeg"} else fmt
    return None


def _normalize_key(key: str) -> str:
    normalized = str(key).lstrip("/")
    if not normalized or ".." in normalized.split("/"):
        raise StorageError("Invalid storage key")
    return normalized


def public_url(key: str) -> str:
    base = settings.R2_PUBLIC_BASE_URL
    if not base:
        raise StorageError("R2_PUBLIC_BASE_URL is not configured")
    return base.rstrip("/") + "/" + quote(_normalize_key(key), safe="/")


def build_key(kind: str, owner_id: object, ext: str) -> str:
    safe_kind = _UNSAFE_SEGMENT.sub("", str(kind)) or "misc"
    safe_owner = _UNSAFE_SEGMENT.sub("", str(owner_id)) or "unknown"
    safe_ext = _UNSAFE_SEGMENT.sub("", str(ext).strip().lstrip(".").lower()) or "bin"
    prefix = str(settings.STORAGE_KEY_PREFIX).strip("/")
    parts = [prefix, safe_kind, safe_owner, f"{uuid4().hex}.{safe_ext}"]
    return "/".join(part for part in parts if part)


def build_finance_slip_key(
    direction: str,
    vendor_id: object,
    ext: str,
    when: datetime | None = None,
) -> str:
    """Key for a bank slip, grouped like a folder tree in R2 (R2 has no real folders; the prefix is the folder).

    - incoming: {prefix}/finance-slips/incoming/{YYYY-MM}/{vendor_id}/{uuid}.{ext}
      (vendor bank deposit receipts paying commission to Travel Ready Tours)
    - outgoing: {prefix}/finance-slips/outgoing/{YYYY-MM}/{vendor_id}/{uuid}.{ext}
      (admin CEFT payout slips proving Travel Ready Tours paid a vendor)
    """
    if direction not in ("incoming", "outgoing"):
        raise ValueError("direction must be 'incoming' or 'outgoing'")
    month_bucket = (when or datetime.now(timezone.utc)).strftime("%Y-%m")
    safe_vendor = _UNSAFE_SEGMENT.sub("", str(vendor_id)) or "unknown"
    safe_ext = _UNSAFE_SEGMENT.sub("", str(ext).strip().lstrip(".").lower()) or "bin"
    prefix = str(settings.STORAGE_KEY_PREFIX).strip("/")
    parts = [prefix, "finance-slips", direction, month_bucket, safe_vendor, f"{uuid4().hex}.{safe_ext}"]
    return "/".join(part for part in parts if part)


def put(data: bytes, key: str, content_type: str) -> StoredObject:
    """Upload bytes to R2 and return object metadata."""

    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise StorageError("Upload data must be bytes")
    content_type = content_type or "application/octet-stream"
    key = _normalize_key(key)
    url = public_url(key)
    client = _get_client()
    try:
        client.put_object(
            Bucket=settings.R2_BUCKET,
            Key=key,
            Body=data,
            ContentType=content_type,
            CacheControl=CACHE_CONTROL,
        )
    except _client_errors() as exc:
        logger.error(
            "R2 upload failed (bucket=%s key=%s bytes=%s content_type=%s): %s",
            settings.R2_BUCKET,
            key,
            len(data),
            content_type,
            exc,
        )
        raise StorageError("R2 upload failed") from exc

    width = height = None
    if content_type.lower().startswith("image/"):
        width, height = _measure(data)

    return StoredObject(
        key=key,
        url=url,
        bytes=len(data),
        width=width,
        height=height,
        format=_format_from(content_type, key),
        content_type=content_type,
    )


def delete(key: str) -> None:
    """Delete an object from R2 by key."""

    key = _normalize_key(key)
    client = _get_client()
    try:
        client.delete_object(Bucket=settings.R2_BUCKET, Key=key)
    except _client_errors() as exc:
        raise StorageError("R2 delete failed") from exc


def exists(key: str) -> bool:
    """Return True if an object with this key exists in R2 (HEAD request)."""

    key = _normalize_key(key)
    client = _get_client()
    try:
        client.head_object(Bucket=settings.R2_BUCKET, Key=key)
    except _client_errors() as exc:
        response = getattr(exc, "response", None) or {}
        code = str(response.get("Error", {}).get("Code", ""))
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
            return False
        raise StorageError("R2 head failed") from exc
    return True
