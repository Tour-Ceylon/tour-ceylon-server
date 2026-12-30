"""Driver sign-up: which accounts may be changed, and by whom."""
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app.api import deps
from app.api.v1 import auth as auth_api
from app.config.database import get_db
from app.core.auth import clerk
from app.models.base import Base
from app.models.driver import Driver
from app.models.enum import UserRole
from app.models.user import User

_REAL_LOOKUP = clerk.get_clerk_verified_email


@compiles(PGUUID, "sqlite")
def _uuid(_t, _c, **_kw):
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _jsonb(_t, _c, **_kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
def _array(_t, _c, **_kw):
    return "JSON"


TABLES = (
    "users", "vehicle_categories", "vehicle_model_presets", "luggage_size_types", "drivers",
    "driver_luggage_capacity", "driver_profile_change_requests", "driver_avatar_submissions",
    "transport_bookings",
)


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    import app.models  # noqa: F401

    Base.metadata.create_all(engine, tables=[Base.metadata.tables[n] for n in TABLES])
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture(autouse=True)
def clerk_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(clerk, "create_clerk_user", lambda **kwargs: calls.append(("create", kwargs)))
    monkeypatch.setattr(
        clerk, "sync_user_metadata_to_clerk", lambda **kwargs: calls.append(("sync", kwargs)) or True
    )
    return calls


@pytest.fixture(autouse=True)
def verified_emails(monkeypatch):
    """What Clerk holds for each account id."""
    emails = {}
    monkeypatch.setattr(clerk, "get_clerk_verified_email", lambda clerk_id: emails.get(clerk_id, ""))
    return emails


def _client(db, signed_in=None):
    app = FastAPI()
    app.include_router(auth_api.router, prefix="/auth")
    app.dependency_overrides[get_db] = lambda: db
    if signed_in is not None:
        app.dependency_overrides[deps.get_optional_user] = lambda: signed_in
    return TestClient(app)


@pytest.fixture
def make_user(db, verified_emails):
    def make(email, role=UserRole.TOURIST):
        clerk_id = f"clerk_{uuid4().hex}"
        user = User(
            clerk_user_id=clerk_id, email=email, full_name="Original Name", role=role,
            business_profile={"phone": "111"}, is_active=True,
        )
        db.add(user)
        db.commit()
        verified_emails[clerk_id] = email
        return user

    return make


def _form(email, **extra):
    return {
        "full_name": "New Name", "nic_number": "NIC-1", "email": email, "phone": "222",
        "vehicle_make": "Honda", "vehicle_model": "Vezel", "vehicle_plate_number": "CP-1", **extra,
    }


def _assert_unchanged(db, user, role):
    db.refresh(user)
    assert (user.role, user.full_name, user.business_profile) == (role, "Original Name", {"phone": "111"})
    assert db.execute(select(Driver)).first() is None


def _signup(db, email, signed_in=None, **extra):
    return _client(db, signed_in).post("/auth/driver/signup", data=_form(email, **extra))


@pytest.mark.parametrize("email", ["rider@example.com", "new@example.com"])
def test_sign_up_without_login_returns_401(db, make_user, clerk_calls, email):
    user = make_user("rider@example.com")
    response = _signup(db, email)
    assert response.status_code == 401, response.text
    assert "sign in" in response.json()["detail"]
    assert clerk_calls == []
    _assert_unchanged(db, user, UserRole.TOURIST)


@pytest.mark.parametrize("email", ["rider@example.com", "nobody@example.com"])
def test_email_of_another_account_returns_409(db, make_user, clerk_calls, email):
    user = make_user("rider@example.com")
    other = make_user("other@example.com")
    response = _signup(db, email, signed_in=other)
    assert response.status_code == 409
    assert "signed in to" in response.json()["detail"]
    assert clerk_calls == []
    _assert_unchanged(db, user, UserRole.TOURIST)
    _assert_unchanged(db, other, UserRole.TOURIST)


def test_sign_up_uses_the_clerk_email(db, make_user, verified_emails):
    user = make_user("rider@example.com")
    verified_emails[user.clerk_user_id] = "real@example.com"
    assert _signup(db, "rider@example.com", signed_in=user).status_code == 409
    _assert_unchanged(db, user, UserRole.TOURIST)


def test_unverified_email_returns_409(db, make_user, verified_emails):
    user = make_user("rider@example.com")
    verified_emails[user.clerk_user_id] = ""
    response = _signup(db, "rider@example.com", signed_in=user)
    assert response.status_code == 409
    assert "verify" in response.json()["detail"]
    _assert_unchanged(db, user, UserRole.TOURIST)


def test_unreachable_clerk_returns_503(db, make_user, monkeypatch):
    user = make_user("rider@example.com")
    monkeypatch.setattr(clerk, "get_clerk_verified_email", lambda clerk_id: None)
    assert _signup(db, "rider@example.com", signed_in=user).status_code == 503
    _assert_unchanged(db, user, UserRole.TOURIST)


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.VENDOR])
def test_staff_accounts_are_never_changed(db, make_user, role):
    user = make_user("staff@example.com", role)
    response = _signup(db, "staff@example.com", signed_in=user)
    assert response.status_code == 409
    assert "cannot be registered as a driver" in response.json()["detail"]
    _assert_unchanged(db, user, role)


def test_nothing_is_uploaded_for_a_refused_sign_up(db, monkeypatch):
    uploads = []
    monkeypatch.setattr(auth_api.storage, "put", lambda *a, **k: uploads.append(a))
    response = _client(db).post(
        "/auth/driver/signup",
        data=_form("rider@example.com"),
        files={"license_photo": ("a.png", b"\x89PNG" + b"0" * 20, "image/png")},
    )
    assert response.status_code == 401
    assert uploads == []


def test_customer_with_own_login_becomes_driver(db, make_user, clerk_calls):
    user = make_user("rider@example.com")
    response = _signup(db, "Rider@Example.com", signed_in=user)
    assert response.status_code == 201, response.text
    db.refresh(user)
    assert (user.role, user.full_name, user.country) == (UserRole.DRIVER, "New Name", "Sri Lanka")
    assert clerk_calls == [
        ("sync", {"clerk_user_id": user.clerk_user_id, "role": "DRIVER", "vendor_status": "pending"})
    ]


@pytest.mark.parametrize("previous", [None, "approved", "rejected"])
def test_new_driver_starts_as_pending(db, make_user, previous):
    user = make_user("rider@example.com")
    user.vendor_status = previous
    db.commit()
    assert _signup(db, "rider@example.com", signed_in=user).status_code == 201
    db.refresh(user)
    assert user.vendor_status == "pending"


def test_brand_new_login_with_no_local_row_can_sign_up(db, verified_emails, monkeypatch):
    verified_emails["clerk_fresh"] = "fresh@example.com"
    monkeypatch.setenv("CLERK_SECRET_KEY", "test")
    monkeypatch.setattr(deps, "_decode_and_verify_clerk_token", lambda token: {"sub": "clerk_fresh"})
    monkeypatch.setattr(
        deps, "_fetch_clerk_user",
        lambda subject: {"email_addresses": [{"id": "e1", "email_address": "fresh@example.com"}]},
    )
    response = _client(db).post(
        "/auth/driver/signup", data=_form("fresh@example.com"), headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 201, response.text
    user = db.execute(select(User).where(User.email == "fresh@example.com")).scalar_one()
    assert (user.role, user.clerk_user_id) == (UserRole.DRIVER, "clerk_fresh")


@pytest.mark.parametrize("verification, expected", [("verified", "a@example.com"), ("unverified", "")])
def test_only_a_verified_primary_email_is_returned(monkeypatch, verification, expected):
    account = {
        "primary_email_address_id": "e1",
        "email_addresses": [
            {"id": "e0", "email_address": "other@example.com", "verification": {"status": "verified"}},
            {"id": "e1", "email_address": "a@example.com", "verification": {"status": verification}},
        ],
    }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            assert url.endswith("/users/clerk_1")
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: account)

    monkeypatch.setattr(clerk.settings, "CLERK_SECRET_KEY", "test")
    monkeypatch.setattr(clerk.httpx, "Client", FakeClient)
    assert _REAL_LOOKUP("clerk_1") == expected


@pytest.mark.parametrize("field", ["nic_number", "vehicle_plate_number", "luggage"])
def test_refused_details_change_nothing(db, make_user, field):
    first = make_user("first@example.com")
    second = make_user("second@example.com")
    assert _signup(db, "first@example.com", signed_in=first).status_code == 201
    extra = {"nic_number": "NIC-2", "vehicle_plate_number": "CP-2"}
    if field == "luggage":
        extra["luggage_capacities"] = '[{"luggage_size_type_id": "%s", "quantity": 1}]' % uuid4()
    else:
        del extra[field]
    response = _signup(db, "second@example.com", signed_in=second, **extra)
    assert response.status_code == 400, response.text
    db.refresh(second)
    assert (second.role, second.full_name) == (UserRole.TOURIST, "Original Name")


def test_registered_driver_gets_400(db, make_user):
    user = make_user("rider@example.com")
    assert _signup(db, "rider@example.com", signed_in=user).status_code == 201
    response = _signup(db, "rider@example.com", signed_in=user)
    assert response.status_code == 400
    assert response.json()["detail"] == "A driver with this email already exists."
