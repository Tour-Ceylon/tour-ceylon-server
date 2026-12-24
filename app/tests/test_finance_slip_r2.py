"""Finance slips are stored in R2 under a per-direction / month / vendor prefix."""
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

from app.api.v1 import finance
from app.integrations import storage


def _upload(content_type="application/pdf", name="slip.pdf"):
    return UploadFile(file=BytesIO(b"%PDF-1.4 x"), filename=name, headers=Headers({"content-type": content_type}))


def test_slip_key_layout_and_direction_separation():
    vendor = uuid4()
    when = datetime(2026, 12, 14, tzinfo=timezone.utc)
    a = storage.build_finance_slip_key("incoming", vendor, "pdf", when=when)
    b = storage.build_finance_slip_key("outgoing", vendor, ".PNG", when=when)
    assert a.rsplit("/", 1)[0].endswith(f"/finance-slips/incoming/2026-12/{vendor}")
    assert b.rsplit("/", 1)[0].endswith(f"/finance-slips/outgoing/2026-12/{vendor}")
    assert a.endswith(".pdf") and b.endswith(".png")
    assert a != storage.build_finance_slip_key("incoming", vendor, "pdf", when=when)  # unique per upload
    with pytest.raises(ValueError):
        storage.build_finance_slip_key("sideways", vendor, "pdf")


def test_slip_key_sanitises_vendor_segment():
    key = storage.build_finance_slip_key("incoming", "../../etc/passwd", "pdf")
    assert ".." not in key.split("/")
    assert "/finance-slips/incoming/" in key


def test_store_slip_uploads_to_r2_and_reports_folder(monkeypatch):
    seen = {}

    def fake_put(data, key, content_type):
        seen.update(data=data, key=key, content_type=content_type)
        return SimpleNamespace(url="https://cdn.example/" + key, key=key)

    monkeypatch.setattr(finance.storage, "put", fake_put)
    vendor = uuid4()
    out = finance._store_slip(_upload(), b"%PDF-1.4 x", "incoming", vendor, "bank slip")
    assert seen["content_type"] == "application/pdf" and seen["key"].endswith(".pdf")
    assert out["url"] == "https://cdn.example/" + seen["key"]
    assert out["folder"] == seen["key"].rsplit("/", 1)[0]
    assert f"/finance-slips/incoming/" in out["folder"] and str(vendor) in out["folder"]


def test_store_slip_maps_storage_failure_to_502(monkeypatch):
    def boom(*a, **k):
        raise storage.StorageError("R2 upload failed")

    monkeypatch.setattr(finance.storage, "put", boom)
    with pytest.raises(HTTPException) as exc:
        finance._store_slip(_upload(), b"x", "outgoing", uuid4(), "payout slip")
    assert exc.value.status_code == 502
