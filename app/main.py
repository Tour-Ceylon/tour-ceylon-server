import json
import logging
import os
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from app.api.router import api_router
from app.api.errors import AdminAPIError, admin_api_error_handler

from app.config.database import engine
import app.models
from app.models.base import Base
from app.config.settings import settings
from app.payments.registry import validate_payment_config

validate_payment_config()

# Note: Database tables should be created via Alembic migrations
# Base.metadata.create_all(bind=engine) # Removed for serverless deployment

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

request_logger = logging.getLogger("app.request")

_is_prod = str(settings.ENV).lower() == "production"
if _is_prod and settings.SECRET_KEY == "CHANGE_ME_IN_PRODUCTION":
    raise RuntimeError(
        "Refusing to start in production with default SECRET_KEY. Set a strong SECRET_KEY in .env."
    )
app = FastAPI(
    title="Travel Ready Tours",
    docs_url=None if _is_prod else "/docs",
    redoc_url=None if _is_prod else "/redoc",
    openapi_url=None if _is_prod else "/openapi.json",
)
app.add_exception_handler(AdminAPIError, admin_api_error_handler)


@app.get("/")
def root():
    return {"name": "Travel Ready Tours API", "status": "running", "version": "1.0.0"}


@app.get("/health")
def health_check():
    """Live health check verifying database connectivity (SRV-OPS-05)"""
    from sqlalchemy import text
    db_status = "connected"
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as e:
        db_status = f"error: {str(e)}"
    return {
        "status": "healthy" if db_status == "connected" else "degraded",
        "database": db_status,
        "environment": settings.ENV,
    }



@app.get("/ready")
def readiness_check():
    """Readiness probe for load balancers / Docker (returns 503 if DB unreachable)."""
    from sqlalchemy import text
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ready", "database": "connected"}
    except Exception as e:
        logging.error("Readiness check failed: %s", e)
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "database": "disconnected"},
        )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logging.error(
        "Unhandled server exception on %s %s: %s",
        request.method,
        request.url.path,
        str(exc),
        exc_info=True,
    )
    origin = request.headers.get("origin", "")
    headers: dict[str, str] = {}
    if origin and origin in allowed_origins:
        headers = {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Allow-Methods": "*",
            "Access-Control-Allow-Headers": "*",
        }
    detail = "Internal Server Error" if _is_prod else f"Internal Server Error: {str(exc)}"
    return JSONResponse(
        status_code=500,
        content={"detail": detail},
        headers=headers,
    )


# Add CORS middleware
allowed_origins = [
    # Local development
    "http://localhost:3000",
    "http://localhost:3001",
    "http://localhost:3002",
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:5175",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
    "http://127.0.0.1:3002",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:5174",
    "http://127.0.0.1:5175",
    # Production domains
    "https://tour-ceylon-admin-portal-v2.vercel.app",
    "https://tour-ceylon-client.vercel.app",
    "https://tour-ceylon-server.vercel.app",
]

# Allow additional origins from environment variable
# Accepts a JSON list (the form settings.py requires) or a comma-separated list.
additional_origins = os.getenv("ADDITIONAL_CORS_ORIGINS", "").strip()
if additional_origins:
    try:
        parsed_origins = json.loads(additional_origins)
        if not isinstance(parsed_origins, list):
            parsed_origins = [parsed_origins]
    except ValueError:
        parsed_origins = additional_origins.split(",")
    allowed_origins.extend(str(origin).strip().rstrip("/") for origin in parsed_origins if str(origin).strip())

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=None if _is_prod else r"^http://(localhost|127\.0\.0\.1):(300\d|517\d)$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(GZipMiddleware, minimum_size=1000)


_NO_STORE_PREFIXES = (
    "/api/v1/payments",
    "/api/v1/finance",
    "/api/v1/booking-inquiries",
    "/api/v1/bookings",
    "/api/v1/admin",
    "/api/v1/vendor",
    "/api/v1/auth",
    "/api/v1/users",
    "/api/v1/wishlist",
    "/api/v1/notifications",
)


# Request timing + correlation ID + sensitive no-store header middleware
@app.middleware("http")
async def log_request_time(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    start = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - start) * 1000
    response.headers["X-Request-ID"] = request_id
    if "cache-control" not in response.headers and any(
        request.url.path.startswith(pref) for pref in _NO_STORE_PREFIXES
    ):
        response.headers["Cache-Control"] = "no-store"
    request_logger.info(
        "[%s] %s %s %d %.2f ms",
        request_id,
        request.method,
        request.url.path,
        response.status_code,
        ms,
    )
    return response


app.include_router(api_router, prefix="/api/v1")


def _run_hold_sweep_once() -> None:
    from app.config.database import SessionLocal
    from app.payments import notifications as payment_notifications
    from app.payments import service as payment_service

    db = SessionLocal()
    try:
        notices = payment_service.release_stale_holds(db)
        for notice in notices:
            payment_notifications.send_release_notice(notice)
        if notices:
            logging.info("Released %d stale payment hold(s)", len(notices))
    except Exception as exc:
        logging.warning("Stale hold sweep failed: %s", exc)

    try:
        from app.services.booking_inquiry_service import BookingInquiryService

        abandoned_ttl = max(5, int(os.getenv("ABANDONED_CHECKOUT_TTL_MINUTES", "30")))
        expired_count = BookingInquiryService(db).release_abandoned_online_inquiries(ttl_minutes=abandoned_ttl)
        if expired_count:
            logging.info("Released %d abandoned unpaid online inquiry hold(s)", expired_count)
    except Exception as exc:
        logging.warning("Abandoned checkout sweep failed: %s", exc)

    try:
        from app.services.booking_service import BookingService

        released_bt = BookingService(db).release_expired_bank_transfer_holds()
        if released_bt:
            logging.info("Released %d expired bank-transfer booking hold(s)", released_bt)
    except Exception as exc:
        logging.warning("Expired bank-transfer hold sweep failed: %s", exc)

    try:
        from app.services import vendor_finance_service

        auto_billed = vendor_finance_service.auto_bill_completed_pay_at_property_bookings(db)
        if auto_billed:
            logging.info("Auto-billed %d completed Pay-at-Property booking(s)", len(auto_billed))
    except Exception as exc:
        logging.warning("Auto-bill Pay-at-Property sweep failed: %s", exc)
    finally:
        db.close()


@app.on_event("startup")
async def _start_hold_expiry_sweeper():
    if os.getenv("ENABLE_HOLD_SWEEP", "true").lower() == "false":
        return
    import asyncio
    from fastapi.concurrency import run_in_threadpool

    interval_seconds = max(60, int(os.getenv("HOLD_SWEEP_INTERVAL_SECONDS", "900")))

    async def _loop():
        await asyncio.sleep(60)  # Let app warm up first
        while True:
            await run_in_threadpool(_run_hold_sweep_once)
            await asyncio.sleep(interval_seconds)

    asyncio.create_task(_loop())