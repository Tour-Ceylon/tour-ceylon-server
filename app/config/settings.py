# Placeholder
# Placeholderfrom functools import lru_cache
from typing import List, Optional
from functools import lru_cache
from pydantic import AnyHttpUrl, Field, field_validator
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parent.parent.parent

class Settings(BaseSettings):
    """
    Central configuration for the application.

    Loads from:
    - .env file
    - environment variables
    """

    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env",
        case_sensitive=True,
        extra="ignore"
    )

    # ---------------------------------------------------
    # APP CONFIG
    # ---------------------------------------------------
    APP_NAME: str = "Travel Ready Tours API"
    ENV: str = "development"  # development | staging | production
    DEBUG: bool = True

    API_V1_PREFIX: str = "/api/v1"

    # ---------------------------------------------------
    # SERVER
    # ---------------------------------------------------
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # ---------------------------------------------------
    # DATABASE
    # ---------------------------------------------------
    DATABASE_URL: Optional[str] = None

    # ---------------------------------------------------
    # CLERK AUTH CONFIG
    # ---------------------------------------------------
    CLERK_SECRET_KEY: Optional[str] = None
    CLERK_PUBLISHABLE_KEY: Optional[str] = None

    # REQUIRED for backend verification
    CLERK_JWT_PUBLIC_KEY: Optional[str] = None
    CLERK_ISSUER: Optional[str] = None

    # optional (usually not required unless configured in Clerk)
    CLERK_AUDIENCE: Optional[str] = None

    # ---------------------------------------------------
    # FRONTEND URLS (CORS)
    # ---------------------------------------------------
    CLIENT_APP_URL: AnyHttpUrl = "http://localhost:3000"
    ADMIN_APP_URL: AnyHttpUrl = "http://localhost:3001"

    ADDITIONAL_CORS_ORIGINS: List[AnyHttpUrl] = Field(default_factory=list)

    # ---------------------------------------------------
    # PAYMENT CONFIG
    # ---------------------------------------------------
    STRIPE_SECRET_KEY: Optional[str] = None
    STRIPE_WEBHOOK_SECRET: Optional[str] = None

    PAYPAL_CLIENT_ID: Optional[str] = None
    PAYPAL_SECRET: Optional[str] = None

    # Online payment module (app/payments). Empty PAYMENT_PROVIDER disables it.
    PAYMENT_PROVIDER: str = ""  # payhere
    # Currency guests are charged in. Listings are priced in LKR; when this is USD the server converts
    # the verified LKR cart total once, at the payment boundary, using PAYMENT_LKR_PER_USD (the same fixed
    # rate the site displays). Set to LKR to charge exactly what the listings are priced in.
    PAYMENT_CHARGE_CURRENCY: str = "USD"
    PAYMENT_LKR_PER_USD: int = 320
    PAYHERE_MODE: str = "sandbox"  # sandbox | live
    PAYHERE_MERCHANT_ID: Optional[str] = None
    PAYHERE_MERCHANT_SECRET: Optional[str] = None
    PAYHERE_APP_ID: Optional[str] = None
    PAYHERE_APP_SECRET: Optional[str] = None
    PUBLIC_API_URL: Optional[str] = None  # public https base URL of this server (notify_url)
    CLIENT_RETURN_URL: Optional[str] = None
    CLIENT_CANCEL_URL: Optional[str] = None
    # How long the emailed "pay for your stay" link works, in hours
    PAYMENT_LINK_TTL_HOURS: int = 72

    # Hold on Card: authorise at checkout, capture when the vendor/team confirms, void if they reject.
    # Needs "Hold on Card" enabled on the PayHere merchant account.
    PAYMENT_HOLD_ENABLED: bool = False
    # How long a vendor/team has to answer before the hold is released (PayHere keeps a hold for 7 days).
    PAYMENT_HOLD_SLA_HOURS: int = 48
    # Shared secret for the scheduler (e.g. Vercel Cron) that calls POST /payments/holds/release.
    CRON_SECRET: Optional[str] = None

    # ---------------------------------------------------
    # EMAIL / NOTIFICATIONS
    # ---------------------------------------------------
    SMTP_HOST: Optional[str] = None
    SMTP_PORT: Optional[int] = 587
    SMTP_USER: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None

    EMAIL_FROM: Optional[str] = None
    INQUIRY_EMAIL: Optional[str] = None  # Email address for booking inquiries
    SUPPORT_EMAIL: Optional[str] = None  # Public guest/vendor support email shown in emails & receipts
    SUPPORT_PHONE: Optional[str] = None  # Public support hotline shown in emails & confirmations

    # Booking.com-style Vendor Commission Enforcement (Pay-at-Property overdue rules)
    COMMISSION_DUE_DAYS: int = 14
    COMMISSION_REMINDER_DAY: int = 7
    COMMISSION_FINAL_WARNING_DAY: int = 12
    COMMISSION_SUSPEND_MIN_LKR: int = 5000

    # ---------------------------------------------------
    # FILE STORAGE (Cloudflare R2)
    # ---------------------------------------------------
    # Cloudflare R2 (S3-compatible object storage); all optional until cutover
    R2_ACCOUNT_ID: Optional[str] = None
    R2_ACCESS_KEY_ID: Optional[str] = None
    R2_SECRET_ACCESS_KEY: Optional[str] = None
    R2_BUCKET: Optional[str] = None
    R2_PUBLIC_BASE_URL: Optional[str] = None  # e.g. https://media.example.com
    STORAGE_KEY_PREFIX: str = "tour-ceylon"

    # ---------------------------------------------------
    # SECURITY
    # ---------------------------------------------------
    SECRET_KEY: str = "CHANGE_ME_IN_PRODUCTION"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60  # fallback if needed

    # ---------------------------------------------------
    # LOGGING
    # ---------------------------------------------------
    LOG_LEVEL: str = "INFO"

    # ---------------------------------------------------
    # AUTH PERFORMANCE
    # ---------------------------------------------------
    AUTH_CLERK_PROFILE_CACHE_TTL_SECONDS: int = 600
    AUTH_ENABLE_CLERK_FALLBACK_SYNC: bool = True
    AUTH_SYNC_ON_MISSING_LOCAL_USER_ONLY: bool = True

    # ---------------------------------------------------
    # UTILS
    # ---------------------------------------------------
    def get_cors_origins(self) -> List[str]:
        """
        Build final CORS origin list with local development origins and normalized URLs without trailing slashes.
        """
        dev_origins = [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:5174",
            "http://127.0.0.1:5174",
            "http://localhost:5175",
            "http://127.0.0.1:5175",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:3001",
            "http://127.0.0.1:3001",
            "http://localhost:3002",
            "http://127.0.0.1:3002",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]

        raw_origins = [
            str(self.CLIENT_APP_URL),
            str(self.ADMIN_APP_URL),
        ]
        raw_origins.extend([str(o) for o in self.ADDITIONAL_CORS_ORIGINS])
        raw_origins.extend(dev_origins)

        # Normalize: strip trailing slashes because Starlette CORSMiddleware matches exactly
        normalized = {url.rstrip("/") for url in raw_origins if url}
        return list(normalized)
    
    @property
    def clerk_public_key(self) -> Optional[str]:
        if self.CLERK_JWT_PUBLIC_KEY:
            return self.CLERK_JWT_PUBLIC_KEY.replace("\\n", "\n")
        return None

    @field_validator("DEBUG", mode="before")
    @classmethod
    def parse_debug(cls, value):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on", "debug", "development"}:
                return True
            if normalized in {"0", "false", "no", "off", "release", "production"}:
                return False
        return value


# ---------------------------------------------------
# SINGLETON INSTANCE
# ---------------------------------------------------
@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
