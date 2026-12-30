from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, File, HTTPException, status, Query, UploadFile
from sqlalchemy.orm import Session
import math
import logging
import time

from app.api.deps import get_current_user, get_current_user_with_sync, require_role
from app.config.database import get_db
from app.repositories.user_repo import UserRepository
from app.schemas.user_schema import (
    UserCreate, 
    UserUpdate, 
    UserResponse, 
    UserListResponse, 
    UserSearchParams,
    VendorApply
)
from app.models.enum import UserRole
from app.models.user import User
from app.core.auth.clerk import sync_user_metadata_to_clerk
from app.integrations import storage
from app.integrations.storage import StorageError

router = APIRouter()
logger = logging.getLogger("app.users")


def get_user_repository(db: Session = Depends(get_db)) -> UserRepository:
    """Dependency to get user repository"""
    return UserRepository(db)


@router.post("/", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def create_user(
    user_data: UserCreate,
    user_repo: UserRepository = Depends(get_user_repository),
    _admin: User = Depends(require_role([UserRole.ADMIN])),
):
    """Create a user (admin only).

    SEC-5: this used to be open to anyone and took a plaintext password. People now register through
    Clerk's own sign-up and then, signed in, call /users/apply-vendor (vendors) or /auth/driver/signup (drivers).
    """
    
    # Check if user with email already exists
    if user_repo.exists_by_email(user_data.email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User with this email already exists"
        )
    
    # Prevent self-assignment of ADMIN or unauthorized promotion via public registration
    role_str = str(user_data.role.value if hasattr(user_data.role, "value") else user_data.role).upper()
    if role_str == UserRole.ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin accounts cannot be created via public registration",
        )
    
    # If registering as vendor or driver, enforce pending status
    if role_str in {UserRole.VENDOR.value, UserRole.DRIVER.value}:
        user_data.vendor_status = "pending"
    else:
        user_data.role = UserRole.TOURIST
        user_data.vendor_status = None
    
    try:
        user = user_repo.create(user_data)
        if user and user.clerk_user_id:
            from app.core.auth.clerk import sync_user_metadata_to_clerk
            sync_user_metadata_to_clerk(
                clerk_user_id=user.clerk_user_id,
                role=user.role.value if hasattr(user.role, "value") else str(user.role),
                vendor_status=user.vendor_status,
                approved_categories=user.approved_categories,
                company_name=user.company_name
            )
        return user
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create user"
        )


@router.get("/me", response_model=UserResponse)
@router.get("/me/", response_model=UserResponse)
def get_me(
    current_user: User = Depends(get_current_user),
):
    """Get the authenticated local user resolved from Clerk auth."""

    return current_user


@router.post("/sync", response_model=UserResponse)
@router.post("/sync/", response_model=UserResponse)
def sync_user(
    current_user: User = Depends(get_current_user_with_sync),
):
    """Idempotently resolve or auto-provision the authenticated user."""

    return current_user


@router.post("/apply-vendor", response_model=UserResponse)
@router.post("/apply-vendor/", response_model=UserResponse)
def apply_vendor(
    vendor_data: VendorApply,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Submit a vendor application for the currently logged-in user (Stay, Safari, Experience, Transfer only)."""
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    if role_str == UserRole.ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Admin accounts cannot submit a vendor application.",
        )
    if role_str == UserRole.VENDOR.value and current_user.vendor_status == "approved":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your vendor account is already approved. Use category expansion requests to add categories.",
        )

    allowed_vendor_cats = {"stay": "Stay", "safari": "Safari", "experience": "Experience", "transfer": "Transfer"}
    clean_categories = []
    for raw_cat in (vendor_data.categories or []):
        mapped = allowed_vendor_cats.get(str(raw_cat).strip().lower())
        if mapped and mapped not in clean_categories:
            clean_categories.append(mapped)
    if not clean_categories:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select at least one valid partner category: Stay, Safari, Experience, or Transfer. Tour packages are managed by Travel Ready Tours admins.",
        )

    current_user.role = UserRole.VENDOR
    current_user.vendor_status = "pending"
    current_user.company_name = vendor_data.business_name
    if vendor_data.vendor_name and vendor_data.vendor_name.strip():
        current_user.full_name = vendor_data.vendor_name.strip()
    if vendor_data.country and vendor_data.country.strip():
        current_user.country = vendor_data.country.strip()
    current_user.approved_categories = clean_categories
    merged_profile = dict(current_user.business_profile or {})
    merged_profile.update({
        "phone": vendor_data.phone,
        "description": vendor_data.business_description,
        "vendor_name": vendor_data.vendor_name,
    })
    current_user.business_profile = merged_profile

    try:
        db.add(current_user)
        db.commit()
        db.refresh(current_user)
        
        if current_user.clerk_user_id:
            sync_user_metadata_to_clerk(
                clerk_user_id=current_user.clerk_user_id,
                role=UserRole.VENDOR.value,
                vendor_status="pending",
                approved_categories=clean_categories,
                company_name=vendor_data.business_name
            )
            
        return current_user
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to apply as vendor: {str(e)}"
        )



from pydantic import BaseModel


class VendorCategoryExpansionRequest(BaseModel):
    categories: List[str]
    note: str | None = None


@router.post("/me/request-categories", response_model=UserResponse)
def request_additional_vendor_categories(
    payload: VendorCategoryExpansionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Allow an existing approved vendor to request additional partner categories without disrupting current operations."""
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    if role_str != UserRole.VENDOR.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only vendor accounts can request additional service categories.",
        )

    allowed_vendor_cats = {"stay": "Stay", "safari": "Safari", "experience": "Experience", "transfer": "Transfer"}
    existing_approved = [str(c) for c in (current_user.approved_categories or [])]
    existing_lower = {c.lower() for c in existing_approved}

    requested: list[str] = []
    for raw_cat in (payload.categories or []):
        mapped = allowed_vendor_cats.get(str(raw_cat).strip().lower())
        if mapped and mapped.lower() not in existing_lower and mapped not in requested:
            requested.append(mapped)

    if not requested:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select at least one new category you are not already approved for (Stay, Safari, Experience, or Transfer).",
        )

    profile = dict(current_user.business_profile or {})
    prev_pending = [str(c) for c in (profile.get("pending_category_requests") or [])]
    merged_pending = list(dict.fromkeys([*prev_pending, *requested]))
    profile["pending_category_requests"] = merged_pending
    if payload.note and payload.note.strip():
        profile["category_request_note"] = payload.note.strip()[:500]
    current_user.business_profile = profile

    try:
        db.add(current_user)
        db.commit()
        db.refresh(current_user)
        return current_user
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to submit category request: {str(e)}",
        )


@router.get("/{user_id}", response_model=UserResponse)
def get_user(
    user_id: UUID,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(get_current_user),
):
    """Get user by ID. Requires ADMIN role or user requesting their own profile."""
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    if role_str != UserRole.ADMIN.value and current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Cannot view another user's profile",
        )
    
    user = user_repo.get_by_id(user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    return user


@router.get("/email/{email}", response_model=UserResponse)
def get_user_by_email(
    email: str,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Get user by email (Admin only)"""
    
    user = user_repo.get_by_email(email)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    return user


@router.get("/", response_model=UserListResponse)
def get_users(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    is_active: bool = Query(None),
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Get all users with pagination (Admin only)"""
    started_at = time.perf_counter()
    users = user_repo.get_all(skip=skip, limit=limit, is_active=is_active)
    total = user_repo.count_all(is_active=is_active)

    response = UserListResponse(
        users=users,
        total=total,
        page=skip // limit + 1,
        per_page=limit,
        total_pages=math.ceil(total / limit) if total > 0 else 0
    )
    logger.info(
        "users.get_users_timing skip=%s limit=%s is_active=%s result_count=%s total=%s elapsed_ms=%.2f",
        skip,
        limit,
        is_active,
        len(users),
        total,
        (time.perf_counter() - started_at) * 1000,
    )
    return response


@router.post("/search", response_model=UserListResponse)
def search_users(
    search_params: UserSearchParams,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Search users with filters (Admin only)"""
    started_at = time.perf_counter()
    users, total_count = user_repo.search(search_params)

    response = UserListResponse(
        users=users,
        total=total_count,
        page=search_params.page,
        per_page=search_params.per_page,
        total_pages=math.ceil(total_count / search_params.per_page) if total_count > 0 else 0
    )
    logger.info(
        "users.search_users_timing page=%s per_page=%s role=%s is_active=%s vendor_status=%s email_query=%s result_count=%s total=%s elapsed_ms=%.2f",
        search_params.page,
        search_params.per_page,
        search_params.role,
        search_params.is_active,
        search_params.vendor_status,
        bool(search_params.email),
        len(users),
        total_count,
        (time.perf_counter() - started_at) * 1000,
    )
    return response


@router.put("/{user_id}", response_model=UserResponse)
def update_user(
    user_id: UUID,
    user_data: UserUpdate,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(get_current_user),
):
    """Update user by ID. Only ADMINs can change role, vendor_status, and approved_categories."""
    
    # Check if user exists
    existing_user = user_repo.get_by_id(user_id)
    if not existing_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    is_admin = role_str == UserRole.ADMIN.value
    
    # Non-admins can only update their own profile and cannot touch role/vendor_status/is_active/sensitive profile keys
    if not is_admin:
        if current_user.id != user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Cannot update another user's profile",
            )
        if (
            user_data.role is not None
            or user_data.vendor_status is not None
            or user_data.approved_categories is not None
            or user_data.is_active is not None
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Only administrators can modify roles, active state, or approval status",
            )
        if isinstance(user_data.business_profile, dict):
            sensitive_keys = {"documents", "pending_category_requests"}
            if sensitive_keys.intersection(user_data.business_profile.keys()):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: Cannot modify protected business profile fields",
                )
            preserved_profile = dict(existing_user.business_profile or {})
            merged_bp = dict(user_data.business_profile)
            for key in sensitive_keys:
                if key in preserved_profile:
                    merged_bp[key] = preserved_profile[key]
            user_data.business_profile = merged_bp
    
    # Check if email is being updated and already exists
    if user_data.email and user_repo.exists_by_email(user_data.email, exclude_user_id=user_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User with this email already exists"
        )
    
    previous_vendor_status = existing_user.vendor_status
    try:
        updated_user = user_repo.update(user_id, user_data)
        if updated_user and user_data.approved_categories is not None:
            approved_lower = {str(c).strip().lower() for c in (updated_user.approved_categories or [])}
            profile = dict(updated_user.business_profile or {})
            pending_reqs = profile.get("pending_category_requests")
            if isinstance(pending_reqs, list) and pending_reqs:
                remaining = [c for c in pending_reqs if str(c).strip().lower() not in approved_lower]
                profile["pending_category_requests"] = remaining
                updated_user.business_profile = profile
                db.add(updated_user)
                db.commit()
                db.refresh(updated_user)
        if updated_user and updated_user.clerk_user_id:
            from app.core.auth.clerk import sync_user_metadata_to_clerk
            sync_user_metadata_to_clerk(
                clerk_user_id=updated_user.clerk_user_id,
                role=updated_user.role.value if hasattr(updated_user.role, "value") else str(updated_user.role),
                vendor_status=updated_user.vendor_status,
                approved_categories=updated_user.approved_categories,
                company_name=updated_user.company_name
            )
        if (
            updated_user
            and updated_user.email
            and updated_user.vendor_status
            and updated_user.vendor_status != previous_vendor_status
            and str(updated_user.vendor_status).lower() in ("approved", "rejected", "suspended")
        ):
            from app.integrations.email_provider import email_provider
            from app.services.ota_lifecycle_service import _run_bg

            _run_bg(
                email_provider.send_vendor_account_status_email,
                vendor_email=updated_user.email,
                vendor_name=updated_user.company_name or updated_user.full_name or updated_user.email,
                new_status=str(updated_user.vendor_status),
            )
        return updated_user
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update user"
        )


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(
    user_id: UUID,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Delete user by ID (hard delete - Admin only)"""
    
    success = user_repo.delete(user_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )


@router.patch("/{user_id}/deactivate", response_model=UserResponse)
def deactivate_user(
    user_id: UUID,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Deactivate user (soft delete - Admin only)"""
    
    user = user_repo.soft_delete(user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    return user


@router.patch("/{user_id}/activate", response_model=UserResponse)
def activate_user(
    user_id: UUID,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Activate user (Admin only)"""
    
    user = user_repo.activate(user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    return user


@router.get("/role/{role}", response_model=List[UserResponse])
def get_users_by_role(
    role: UserRole,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Get all users by role (Admin only)"""
    
    users = user_repo.get_by_role(role)
    return users


@router.get("/country/{country}", response_model=List[UserResponse])
def get_users_by_country(
    country: str,
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Get all users by country (Admin only)"""
    
    users = user_repo.get_by_country(country)
    return users


@router.get("/stats/roles")
def get_user_role_stats(
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    """Get user count statistics by role (Admin only)"""
    
    role_counts = user_repo.count_by_role()
    active_count = user_repo.count_active_users()
    inactive_count = user_repo.count_inactive_users()
    
    return {
        "role_distribution": role_counts,
        "active_users": active_count,
        "inactive_users": inactive_count,
        "total_users": active_count + inactive_count
    }


# ---------------------------------------------------------------------------
# Vendor business document upload
# ---------------------------------------------------------------------------

_VENDOR_ALLOWED_DOC_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
_VENDOR_MAX_DOC_BYTES = 10 * 1024 * 1024  # 10 MB
_VENDOR_DOC_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "application/pdf": "pdf",
}


def _delete_vendor_doc_keys(keys: list[str]) -> None:
    """Best-effort removal of vendor document objects; never raises."""
    for key in keys:
        try:
            storage.delete(key)
        except Exception:
            logger.warning("Failed to clean up vendor document %s", key, exc_info=True)


@router.post("/{user_id}/documents", response_model=UserResponse, status_code=status.HTTP_200_OK)
def upload_vendor_documents(
    user_id: UUID,
    files: List[UploadFile] = File(...),
    db: Session = Depends(get_db),
    user_repo: UserRepository = Depends(get_user_repository),
    current_user: User = Depends(get_current_user),
):
    """Upload one or more business verification documents for a vendor user.

    Files are uploaded to R2 storage and their public URLs are appended to
    ``business_profile["documents"]`` as a list of
    ``{"url": …, "storageKey": …, "name": …, "uploaded_at": …}`` objects.
    """
    from datetime import datetime, timezone

    # Ensure caller is the vendor themself or an admin
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    if role_str != UserRole.ADMIN.value and current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Cannot upload documents for another user",
        )

    # Load user
    user = user_repo.get_by_id(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if not files:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="At least one file is required")

    # Validate all files before uploading any
    validated: list[tuple[bytes, str, str]] = []  # (bytes, filename, content_type)
    for upload in files:
        ct = (upload.content_type or "").split(";")[0].strip().lower()
        if ct not in _VENDOR_ALLOWED_DOC_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"'{upload.filename}': unsupported type '{ct}'. Allowed: JPEG, PNG, PDF.",
            )
        file_bytes = upload.file.read(_VENDOR_MAX_DOC_BYTES + 1)
        if not file_bytes:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"'{upload.filename}': file is empty.",
            )
        if len(file_bytes) > _VENDOR_MAX_DOC_BYTES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"'{upload.filename}': file exceeds 10 MB limit.",
            )
        is_valid_doc = (
            file_bytes.startswith(b"\xff\xd8\xff")
            or file_bytes.startswith(b"\x89PNG\r\n\x1a\n")
            or file_bytes.startswith(b"%PDF-")
            or (len(file_bytes) >= 12 and file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP")
        )
        if not is_valid_doc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"'{upload.filename}': file content does not match a valid JPEG, PNG, WebP, or PDF.",
            )
        validated.append((file_bytes, upload.filename or "document", ct))

    # Upload to R2 storage
    uploaded_keys: list[str] = []
    new_doc_entries: list[dict] = []

    try:
        for file_bytes, filename, ct in validated:
            key = storage.build_key("vendor-docs", user_id, _VENDOR_DOC_EXTENSIONS.get(ct, "bin"))
            stored = storage.put(file_bytes, key, ct)
            uploaded_keys.append(stored.key)
            new_doc_entries.append({
                "url": stored.url,
                "storageKey": stored.key,
                "name": filename,
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
            })
    except Exception as exc:
        # Cleanup any already-uploaded objects, then surface the original failure
        _delete_vendor_doc_keys(uploaded_keys)
        if isinstance(exc, StorageError):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to upload document to storage: {exc}",
            ) from exc
        raise

    # Persist URLs into business_profile["documents"]
    try:
        existing_profile: dict = dict(user.business_profile) if user.business_profile else {}
        existing_docs: list = list(existing_profile.get("documents", []))
        existing_docs.extend(new_doc_entries)
        existing_profile["documents"] = existing_docs
        user.business_profile = existing_profile
        db.add(user)
        db.commit()
    except Exception as exc:
        db.rollback()
        # Cleanup uploaded objects since DB write failed
        _delete_vendor_doc_keys(uploaded_keys)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save document metadata",
        ) from exc

    # The commit succeeded: stored objects are now referenced, so never clean them up.
    try:
        db.refresh(user)
    except Exception:
        logger.warning("Failed to refresh user %s after document upload", user_id, exc_info=True)

    return user
