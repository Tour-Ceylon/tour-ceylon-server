"""Driver sign-up: which accounts may be changed, and by whom."""
import os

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

    def create(**kwargs):
        calls.append(kwargs)
        return "clerk_new"

    monkeypatch.setattr(clerk, "create_clerk_user", create)
    return calls


def _client(db, signed_in=None):
    app = FastAPI()
    app.include_router(auth_api.router, prefix="/auth")
    app.dependency_overrides[get_db] = lambda: db
    if signed_in is not None:
        app.dependency_overrides[deps.get_optional_user] = lambda: signed_in
    return TestClient(app)


def _user(db, email, role=UserRole.TOURIST):
    user = User(email=email, full_name="Original Name", role=role, business_profile={"phone": "111"}, is_active=True)
    db.add(user)
    db.commit()
    return user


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


def test_existing_account_without_login_returns_401(db):
    user = _user(db, "rider@example.com")
    for email in ("rider@example.com", "Rider@Example.com"):
        response = _signup(db, email)
        assert response.status_code == 401, response.text
        assert "sign in" in response.json()["detail"]
    _assert_unchanged(db, user, UserRole.TOURIST)


def test_existing_account_with_another_login_returns_409(db):
    user = _user(db, "rider@example.com")
    other = _user(db, "other@example.com")
    response = _signup(db, "rider@example.com", signed_in=other)
    assert response.status_code == 409
    assert "different account" in response.json()["detail"]
    _assert_unchanged(db, user, UserRole.TOURIST)


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.VENDOR])
def test_staff_accounts_are_never_changed(db, role):
    user = _user(db, "staff@example.com", role)
    response = _signup(db, "staff@example.com", signed_in=user)
    assert response.status_code == 409
    assert "cannot be registered as a driver" in response.json()["detail"]
    _assert_unchanged(db, user, role)


def test_nothing_is_uploaded_for_a_refused_sign_up(db, monkeypatch):
    _user(db, "rider@example.com")
    uploads = []
    monkeypatch.setattr(auth_api.storage, "put", lambda *a, **k: uploads.append(a))
    response = _client(db).post(
        "/auth/driver/signup",
        data=_form("rider@example.com"),
        files={"license_photo": ("a.png", b"\x89PNG" + b"0" * 20, "image/png")},
    )
    assert response.status_code == 401
    assert uploads == []


def test_customer_with_own_login_becomes_driver(db, clerk_calls):
    user = _user(db, "rider@example.com")
    response = _signup(db, "rider@example.com", signed_in=user)
    assert response.status_code == 201, response.text
    db.refresh(user)
    assert (user.role, user.full_name) == (UserRole.DRIVER, "New Name")
    assert clerk_calls == []


def test_new_email_needs_no_login_and_ignores_sent_clerk_id(db, clerk_calls):
    response = _signup(db, "new@example.com", clerk_user_id="clerk_from_request")
    assert response.status_code == 201, response.text
    user = db.execute(select(User).where(User.email == "new@example.com")).scalar_one()
    assert (user.role, user.clerk_user_id) == (UserRole.DRIVER, "clerk_new")
    assert len(clerk_calls) == 1


def test_verified_token_is_resolved_to_its_account(db, monkeypatch):
    user = _user(db, "rider@example.com")
    monkeypatch.setattr(
        deps, "_decode_and_verify_clerk_token",
        lambda token: {"sub": "clerk_rider", "email": "rider@example.com"},
    )
    response = _client(db).post(
        "/auth/driver/signup", data=_form("rider@example.com"), headers={"Authorization": "Bearer test"}
    )
    assert response.status_code == 201, response.text
    db.refresh(user)
    assert user.clerk_user_id == "clerk_rider"
