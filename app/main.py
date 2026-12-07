import json
import logging
import os
import time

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


# Request timing middleware (added after CORS so it wraps it and measures total time)
@app.middleware("http")
async def log_request_time(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - start) * 1000
    request_logger.info(
        "%s %s %d %.2f ms",
        request.method,
        request.url.path,
        response.status_code,
        ms,
    )
    return response


app.include_router(api_router, prefix="/api/v1")