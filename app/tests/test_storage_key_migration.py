import importlib.util
from pathlib import Path

from app.models.driver import DriverAvatarSubmission
from app.models.media import MediaAsset
from app.models.storage_url_rewrite_log import StorageUrlRewriteLog

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_revision_chain():
    mig = _load("20261216_cloudinary_to_storage_key")
    prev = _load("20261103_add_internal_notes_and_platform_fee")
    assert mig.down_revision == prev.revision
    assert callable(mig.upgrade) and callable(mig.downgrade)


def test_single_head():
    revs, downs = set(), set()
    for f in VERSIONS.glob("*.py"):
        m = _load(f.stem)
        revs.add(m.revision)
        if m.down_revision:
            downs.add(m.down_revision)
    assert revs - downs == {"20261216_storage_key"}


def test_models_expose_storage_key():
    assert "storage_key" in MediaAsset.__table__.c
    assert MediaAsset.__table__.c.storage_key.unique
    assert "cloudinary_public_id" not in MediaAsset.__table__.c
    assert "storage_key" in DriverAvatarSubmission.__table__.c
    assert "cloudinary_public_id" not in DriverAvatarSubmission.__table__.c


def test_rewrite_log_model():
    cols = StorageUrlRewriteLog.__table__.c
    assert set(cols.keys()) == {
        "id", "table_name", "pk", "column_name", "json_path", "old_value", "new_value", "rewritten_at",
    }
    assert cols.json_path.nullable
