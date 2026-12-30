
from app.schemas.driver_schema import DriverSignupRequest, DriverResponse
from app.services.driver_service import DriverService
from app.integrations import storage
from app.integrations.storage import StorageError
import json
import os
import logging
import re as _re
import uuid
from typing import Dict, Any, List, Optional
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status, Depends
from pydantic import BaseModel, EmailStr
import httpx
from sqlalchemy.orm import Session

from app.config.database import get_db
from app.core.rate_limit import enforce_otp_rate_limit, get_client_ip
from app.models.user import User
from app.services.email_service import send_verification_otp, verify_otp_code
from app.services.auth_service import verify_username as verify_username_service
from app.api.deps import get_current_user, get_optional_user
from app.schemas.user_schema import UserResponse


logger = logging.getLogger("app.auth")
router = APIRouter()


class VerifyUsernameRequest(BaseModel):
    email: EmailStr


class SendVerificationRequest(BaseModel):
    email: EmailStr


class VerifyCodeRequest(BaseModel):
    email: EmailStr
    code: str


class AuthResponse(BaseModel):
    success: bool
    message: str
    user_exists: bool = None


def _clerk_backend_api_url() -> str:
    base_url = os.getenv("CLERK_API_URL", "https://api.clerk.com/v1")
    return base_url.rstrip("/")


def _get_clerk_secret() -> str:
    secret_key = os.getenv("CLERK_SECRET_KEY")
    if not secret_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Clerk configuration is missing"
        )
    return secret_key


async def _check_clerk_user_exists(email: str) -> Dict[str, Any]:
    """Check if user exists in Clerk by email"""
    secret_key = _get_clerk_secret()
    lookup_url = f"{_clerk_backend_api_url()}/users"
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                lookup_url,
                headers={"Authorization": f"Bearer {secret_key}"},
                params={"email_address": email}
            )
    except httpx.HTTPError as exc:
        logger.error("Failed to check Clerk user: %s", str(exc))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service unavailable"
        )
    
    if response.status_code == 200:
        users = response.json()
        return {"exists": len(users) > 0, "users": users}
    
    logger.error("Clerk API error: %s", response.text)
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Authentication service error"
    )


async def _send_clerk_verification(email: str) -> bool:
    """Send verification email through Clerk"""
    secret_key = _get_clerk_secret()
    # Use the correct Clerk API endpoint for creating email verification
    verify_url = f"{_clerk_backend_api_url()}/email_addresses"
    
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            # First, create an email address for verification
            create_response = await client.post(
                verify_url,
                headers={
                    "Authorization": f"Bearer {secret_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "email_address": email,
                    "verified": False
                }
            )
            
            if create_response.status_code not in [200, 201, 422]:  # 422 might mean already exists
                logger.error("Failed to create email address: %s", create_response.text)
                return False
                
            # Extract email address ID from response or handle existing email
            if create_response.status_code == 422:
                # Email might already exist, try to find it
                search_response = await client.get(
                    f"{_clerk_backend_api_url()}/email_addresses",
                    headers={"Authorization": f"Bearer {secret_key}"},
                    params={"email_address": email}
                )
                if search_response.status_code != 200:
                    return False
                emails = search_response.json()
                if not emails:
                    return False
                email_id = emails[0]["id"]
            else:
                email_data = create_response.json()
                email_id = email_data["id"]
            
            # Now prepare verification for this email
            verification_response = await client.post(
                f"{verify_url}/{email_id}/prepare_verification",
                headers={
                    "Authorization": f"Bearer {secret_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "strategy": "email_code"
                }
            )
            
            if verification_response.status_code in [200, 201]:
                logger.info("Verification email sent successfully to %s", email)
                return True
            else:
                logger.error("Verification preparation failed: %s", verification_response.text)
                return False
                
    except httpx.HTTPError as exc:
        logger.error("Failed to send Clerk verification: %s", str(exc))
        return False
    except Exception as exc:
        logger.error("Unexpected error in verification: %s", str(exc))
        return False


async def _verify_clerk_code(email: str, code: str) -> bool:
    """Verify OTP code through Clerk"""
    secret_key = _get_clerk_secret()
    verify_url = f"{_clerk_backend_api_url()}/email_addresses"
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{verify_url}/attempt_verification",
                headers={
                    "Authorization": f"Bearer {secret_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "email_address": email,
                    "code": code,
                    "strategy": "email_code"
                }
            )
    except httpx.HTTPError as exc:
        logger.error("Failed to verify Clerk code: %s", str(exc))
        return False
    
    if response.status_code == 200:
        logger.info("Code verified successfully for %s", email)
        return True
    
    logger.error("Clerk code verification failed: %s", response.text)
    return False


@router.post("/verify-username", response_model=AuthResponse)
async def verify_username(
    request: VerifyUsernameRequest,
    http_request: Request,
    db: Session = Depends(get_db)
):
    """Step 1: Check if user exists in Clerk and local DB"""
    enforce_otp_rate_limit(get_client_ip(http_request), request.email)
    try:
        result = await verify_username_service(db, request.email)
        return AuthResponse(**result)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error verifying username: %s", str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to verify username"
        )


@router.post("/send-verification", response_model=AuthResponse)
async def send_verification_code(
    request: SendVerificationRequest,
    http_request: Request,
    db: Session = Depends(get_db),
):
    """Step 2: Send OTP verification code via custom service"""
    enforce_otp_rate_limit(get_client_ip(http_request), request.email)
    try:
        result = await send_verification_otp(db, request.email)
        return AuthResponse(**result)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error sending verification: %s", str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to send verification code"
        )


@router.post("/verify-code", response_model=AuthResponse)
async def verify_code(
    request: VerifyCodeRequest,
    http_request: Request,
    db: Session = Depends(get_db),
):
    """Step 3: Verify the OTP code"""
    enforce_otp_rate_limit(get_client_ip(http_request), request.email)
    try:
        result = await verify_otp_code(db, request.email, request.code)
        if result["success"]:
            return AuthResponse(**result)
        else:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=result["message"]
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error verifying code: %s", str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to verify code"
        )


@router.get("/me", response_model=UserResponse)
def get_me(
    current_user: User = Depends(get_current_user),
):
    """Get the authenticated local user resolved from Clerk auth."""
    return current_user


@router.get("/health")
def auth_health(db: Session = Depends(get_db)):
    """Health check for auth and database connectivity (SRV-OPS-05)"""
    from sqlalchemy import text
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    return {
        "status": "healthy" if db_ok else "degraded",
        "service": "auth",
        "database": "connected" if db_ok else "unreachable"
    }


# ---------------------------------------------------------------------------
# Allowed MIME types / max size for document uploads
# ---------------------------------------------------------------------------
_ALLOWED_DOC_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
_MAX_DOC_BYTES = 10 * 1024 * 1024  # 10 MB
_DOC_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "application/pdf": "pdf",
}


def _validate_doc_file(upload: UploadFile, field_name: str) -> bytes:
    """Validate content-type and size; return raw bytes on success."""
    ct = (upload.content_type or "").split(";")[0].strip().lower()
    if ct not in _ALLOWED_DOC_TYPES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{field_name}: unsupported file type '{ct}'. Allowed: JPEG, PNG, PDF.",
        )
    file_bytes = upload.file.read()
    if not file_bytes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{field_name}: uploaded file is empty.",
        )
    if len(file_bytes) > _MAX_DOC_BYTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{field_name}: file exceeds 10 MB limit.",
        )
    return file_bytes


def _new_owner_segment() -> str:
    """Random per-request owner segment; reveals nothing about the applicant."""
    return uuid.uuid4().hex[:16]


def _committed_driver_uses_docs(db: Session, urls: List[str]) -> bool:
    """True if a committed driver row references any of the uploaded URLs.

    Conservative: if the check itself fails we report True so that objects a
    committed row might reference are never deleted.
    """
    if not urls:
        return False
    try:
        db.rollback()
        from sqlalchemy import or_
        from app.models.driver import Driver

        row = (
            db.query(Driver.id)
            .filter(
                or_(
                    Driver.license_photo_url.in_(urls),
                    Driver.nic_photo_url.in_(urls),
                    Driver.vehicle_registration_doc_url.in_(urls),
                    Driver.insurance_doc_url.in_(urls),
                    Driver.police_clearance_doc_url.in_(urls),
                )
            )
            .first()
        )
        return row is not None
    except Exception:
        logger.warning("Could not verify driver row before document cleanup; skipping cleanup", exc_info=True)
        return True


@router.post("/driver/signup", response_model=DriverResponse, status_code=status.HTTP_201_CREATED)
def driver_signup(
    # ── Scalar fields (all come as Form(...) in multipart) ──────────────────
    full_name: str = Form(...),
    nic_number: str = Form(...),
    email: str = Form(...),
    phone: str = Form(...),
    password: Optional[str] = Form(None),
    country: Optional[str] = Form("Sri Lanka"),
    vehicle_model_preset_id: Optional[str] = Form(None),
    vehicle_make: str = Form(...),
    vehicle_model: str = Form(...),
    vehicle_plate_number: str = Form(...),
    seats: int = Form(4),
    luggage_capacities: str = Form("[]"),  # JSON-encoded list
    license_number: Optional[str] = Form(None),
    # ── URL fallbacks (for JSON-path clients / tests) ────────────────────────
    license_photo_url: Optional[str] = Form(None),
    nic_photo_url: Optional[str] = Form(None),
    vehicle_registration_doc_url: Optional[str] = Form(None),
    insurance_doc_url: Optional[str] = Form(None),
    police_clearance_doc_url: Optional[str] = Form(None),
    # ── File uploads (optional — if provided, take precedence over URL fields) ─
    license_photo: Optional[UploadFile] = File(None),
    nic_photo: Optional[UploadFile] = File(None),
    vehicle_registration_doc: Optional[UploadFile] = File(None),
    insurance_doc: Optional[UploadFile] = File(None),
    police_clearance_doc: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Phase 1 Driver Signup.

    Accepts **multipart/form-data**.  Each document field can be either:
    - An ``UploadFile`` (the actual file bytes — will be uploaded to R2 storage),
    - Or a plain URL string via the ``*_url`` fallback fields (for test clients
      and API consumers that pre-host the document themselves).

    File uploads take precedence over URL fields when both are provided.

    A login token is optional for a new email address. An email that already
    has an account needs the login for that account.
    """
    # Parse luggage capacities JSON
    try:
        raw_capacities = json.loads(luggage_capacities)
    except (json.JSONDecodeError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="luggage_capacities must be a valid JSON array.",
        )

    # Refuse before anything is uploaded.
    DriverService(db).check_signup_account(email, current_user)

    # ── Upload any provided files to R2 storage ──────────────────────────────
    owner_segment = _new_owner_segment()

    uploaded_keys: List[str] = []
    uploaded_urls: List[str] = []

    def _cleanup_uploaded() -> None:
        """Best-effort removal of every object uploaded during this request."""
        for key in uploaded_keys:
            try:
                storage.delete(key)
            except Exception:
                logger.warning("Failed to clean up driver document %s", key, exc_info=True)

    def _upload_one(upload: Optional[UploadFile], field_name: str, current_url: Optional[str]) -> Optional[str]:
        """Upload a file if provided, otherwise return the existing URL."""
        if upload is None or not getattr(upload, "filename", None):
            return current_url
        file_bytes = _validate_doc_file(upload, field_name)
        ct = (upload.content_type or "").split(";")[0].strip().lower()
        try:
            key = storage.build_key("driver-docs", owner_segment, _DOC_EXTENSIONS.get(ct, "bin"))
            stored = storage.put(file_bytes, key, ct or "application/octet-stream")
        except StorageError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to upload {field_name} to storage: {exc}",
            ) from exc
        uploaded_keys.append(stored.key)
        uploaded_urls.append(stored.url)
        return stored.url

    try:
        final_license_photo_url = _upload_one(license_photo, "license_photo", license_photo_url)
        final_nic_photo_url = _upload_one(nic_photo, "nic_photo", nic_photo_url)
        final_vehicle_reg_url = _upload_one(vehicle_registration_doc, "vehicle_registration_doc", vehicle_registration_doc_url)
        final_insurance_url = _upload_one(insurance_doc, "insurance_doc", insurance_doc_url)
        final_police_url = _upload_one(police_clearance_doc, "police_clearance_doc", police_clearance_doc_url)

        # ── Build DriverSignupRequest and call service ────────────────────────────
        try:
            from uuid import UUID as _UUID
            preset_uuid = _UUID(vehicle_model_preset_id) if vehicle_model_preset_id else None
        except ValueError:
            preset_uuid = None

        from app.schemas.driver_schema import DriverLuggageCapacityItem
        try:
            capacities = [DriverLuggageCapacityItem(**item) for item in raw_capacities]
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid luggage_capacities: {exc}",
            )

        payload = DriverSignupRequest(
            full_name=full_name,
            nic_number=nic_number,
            email=email,
            phone=phone,
            password=password,
            country=country or "Sri Lanka",
            vehicle_model_preset_id=preset_uuid,
            vehicle_make=vehicle_make,
            vehicle_model=vehicle_model,
            vehicle_plate_number=vehicle_plate_number,
            seats=seats,
            luggage_capacities=capacities,
            license_number=license_number,
            license_photo_url=final_license_photo_url,
            nic_photo_url=final_nic_photo_url,
            vehicle_registration_doc_url=final_vehicle_reg_url,
            insurance_doc_url=final_insurance_url,
            police_clearance_doc_url=final_police_url,
        )

        service = DriverService(db)
        return service.signup_driver(payload, current_user)
    except Exception:
        # Never delete objects that a committed driver row may reference.
        if uploaded_keys and not _committed_driver_uses_docs(db, uploaded_urls):
            _cleanup_uploaded()
        raise
