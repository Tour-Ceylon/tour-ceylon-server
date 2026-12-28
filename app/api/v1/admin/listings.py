from datetime import date, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_role
from app.core.cache import invalidate_namespaces
from app.models.enum import UserRole

from app.api.errors import AdminAPIError
from app.api.v1.admin.dependencies import get_admin_service, get_media_service
from app.models.enum import ListingType, MediaOwnerType
from app.schemas.admin.listings import (
    SafariListingCreate,
    SafariListingResponse,
    ExperienceListingCreate,
    ExperienceListingResponse,
    ListingUpdateRequest,
    ListingStatusUpdateRequest,
    AdminListingCategory,
    StayListingCreate,
    StayListingResponse,
    TourListingCreate,
    TourListingResponse,
    TransferListingCreate,
    TransferListingResponse,
)
from app.schemas.media_schema import MediaAltTextUpdateRequest, MediaAssetListResponse, MediaPrimaryUpdateRequest, MediaReorderRequest, MediaUploadResponse
from app.services.admin.dashboard_service import AdminDashboardService
from app.services.media_service import MediaService
from app.models.user import User

router = APIRouter(
    prefix="/listings",
    tags=["admin-listings"],
    dependencies=[Depends(require_role([UserRole.ADMIN, UserRole.VENDOR]))],
)

AdminListingResponse = (
    StayListingResponse
    | TourListingResponse
    | SafariListingResponse
    | ExperienceListingResponse
    | TransferListingResponse
)

LISTING_TYPE_MAP = {
    "stay": ListingType.HOTEL,
    "tour": ListingType.TOUR,
    "safari": ListingType.SAFARI,
    "experience": ListingType.EXPERIENCE,
    "transfer": ListingType.TRANSFER,
}


def _ensure_listing_owner(listing, current_user: User) -> None:
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    if role_str == UserRole.VENDOR.value and listing.vendor_id != current_user.id:
        raise AdminAPIError(status_code=status.HTTP_403_FORBIDDEN, message="Not authorized to access this listing")


def _ensure_category_matches_listing(service: MediaService, category: str, listing_id: UUID, current_user: User | None = None):
    listing = service.listing_repo.get_by_id(listing_id)
    if listing is None or listing.listing_type != LISTING_TYPE_MAP[category]:
        raise AdminAPIError(status_code=status.HTTP_404_NOT_FOUND, message="Listing not found")
    if current_user is not None:
        _ensure_listing_owner(listing, current_user)
    return listing


@router.post(
    "/stay",
    response_model=StayListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
@router.post(
    "/stay/",
    response_model=StayListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
async def create_stay_listing(
    payload: StayListingCreate,
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.create_listing("stay", payload.model_dump(by_alias=False), current_user)


@router.post(
    "/tour",
    dependencies=[Depends(require_role([UserRole.ADMIN]))],
    response_model=TourListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
@router.post(
    "/tour/",
    dependencies=[Depends(require_role([UserRole.ADMIN]))],
    response_model=TourListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
async def create_tour_listing(
    payload: TourListingCreate,
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.create_listing("tour", payload.model_dump(by_alias=False), current_user)


@router.post(
    "/safari",
    response_model=SafariListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
@router.post(
    "/safari/",
    response_model=SafariListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
async def create_safari_listing(
    payload: SafariListingCreate,
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.create_listing("safari", payload.model_dump(by_alias=False), current_user)


@router.post(
    "/experience",
    response_model=ExperienceListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
@router.post(
    "/experience/",
    response_model=ExperienceListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
async def create_experience_listing(
    payload: ExperienceListingCreate,
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.create_listing("experience", payload.model_dump(by_alias=False), current_user)


@router.post(
    "/transfer",
    response_model=TransferListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
@router.post(
    "/transfer/",
    response_model=TransferListingResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_201_CREATED,
)
async def create_transfer_listing(
    payload: TransferListingCreate,
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.create_listing("transfer", payload.model_dump(by_alias=False), current_user)


@router.get(
    "/stay",
    response_model=list[StayListingResponse],
    response_model_by_alias=True,
)
@router.get(
    "/stay/",
    response_model=list[StayListingResponse],
    response_model_by_alias=True,
)
def get_stay_listings(
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.get_listings("stay", current_user)


@router.get(
    "/tour",
    dependencies=[Depends(require_role([UserRole.ADMIN]))],
    response_model=list[TourListingResponse],
    response_model_by_alias=True,
)
@router.get(
    "/tour/",
    dependencies=[Depends(require_role([UserRole.ADMIN]))],
    response_model=list[TourListingResponse],
    response_model_by_alias=True,
)
def get_tour_listings(
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.get_listings("tour", current_user)


@router.get(
    "/safari",
    response_model=list[SafariListingResponse],
    response_model_by_alias=True,
)
@router.get(
    "/safari/",
    response_model=list[SafariListingResponse],
    response_model_by_alias=True,
)
def get_safari_listings(
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.get_listings("safari", current_user)


@router.get(
    "/experience",
    response_model=list[ExperienceListingResponse],
    response_model_by_alias=True,
)
@router.get(
    "/experience/",
    response_model=list[ExperienceListingResponse],
    response_model_by_alias=True,
)
def get_experience_listings(
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.get_listings("experience", current_user)


@router.get(
    "/transfer",
    response_model=list[TransferListingResponse],
    response_model_by_alias=True,
)
@router.get(
    "/transfer/",
    response_model=list[TransferListingResponse],
    response_model_by_alias=True,
)
def get_transfer_listings(
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.get_listings("transfer", current_user)


# ──────────────────────────────────────────────────────────────────────────────
# Generic Listing Blocks (date blackouts for tour / safari / experience / etc.)
# ──────────────────────────────────────────────────────────────────────────────

from app.config.database import get_db
from app.models.listingBlock import ListingBlock
from app.models.listing import Listing
from app.schemas.safari_schema import SafariBlockCreate, SafariBlockResponse, SafariBlockListResponse


def _require_listing(db: Session, listing_id: UUID, current_user: User | None = None) -> Listing:
    listing = db.query(Listing).filter(Listing.id == listing_id).first()
    if listing is None:
        from app.api.errors import AdminAPIError
        raise AdminAPIError(status_code=status.HTTP_404_NOT_FOUND, message="Listing not found")
    if current_user is not None:
        _ensure_listing_owner(listing, current_user)
    return listing


@router.get(
    "/{listing_id}/blocks",
    response_model=SafariBlockListResponse,
)
async def get_listing_blocks(
    listing_id: UUID,
    start_date: date = Query(None, alias="startDate"),
    end_date: date = Query(None, alias="endDate"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_listing(db, listing_id, current_user)
    query = db.query(ListingBlock).filter(ListingBlock.listing_id == listing_id)
    if start_date:
        query = query.filter(ListingBlock.end_date >= start_date)
    if end_date:
        query = query.filter(ListingBlock.start_date <= end_date)
    blocks = query.all()
    return SafariBlockListResponse(blocks=blocks)


@router.post(
    "/{listing_id}/blocks",
    status_code=status.HTTP_201_CREATED,
)
async def create_listing_block(
    listing_id: UUID,
    payload: SafariBlockCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_listing(db, listing_id, current_user)

    if not payload.variantIds:
        block = ListingBlock(
            listing_id=listing_id,
            variant_id=None,
            start_date=datetime.strptime(payload.startDate, "%Y-%m-%d").date(),
            end_date=datetime.strptime(payload.endDate, "%Y-%m-%d").date(),
            reason=payload.reason,
            block_type=payload.blockType,
        )
        db.add(block)
        db.commit()
        db.refresh(block)
        return block

    created_blocks = []
    for var_id in payload.variantIds:
        block = ListingBlock(
            listing_id=listing_id,
            variant_id=UUID(var_id),
            start_date=datetime.strptime(payload.startDate, "%Y-%m-%d").date(),
            end_date=datetime.strptime(payload.endDate, "%Y-%m-%d").date(),
            reason=payload.reason,
            block_type=payload.blockType,
        )
        db.add(block)
        created_blocks.append(block)

    db.commit()
    return {"message": "Blocks created", "count": len(created_blocks)}


@router.delete(
    "/{listing_id}/blocks/{block_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_listing_block(
    listing_id: UUID,
    block_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_listing(db, listing_id, current_user)
    block = db.query(ListingBlock).filter(
        ListingBlock.id == block_id,
        ListingBlock.listing_id == listing_id,
    ).first()
    if not block:
        from app.api.errors import AdminAPIError
        raise AdminAPIError(status_code=status.HTTP_404_NOT_FOUND, message="Block not found")
    db.delete(block)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{category}/{listing_id}",
    response_model=AdminListingResponse,
    response_model_by_alias=True,
)
def get_listing_by_category_and_id(
    category: AdminListingCategory,
    listing_id: UUID,
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.get_listing_by_id(category, listing_id, current_user)


@router.get(
    "/{listing_id}",
    response_model=AdminListingResponse,
    response_model_by_alias=True,
)
def get_listing_by_id(
    listing_id: UUID,
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    return service.get_any_listing_by_id(listing_id, current_user)


@router.patch(
    "/{category}/{listing_id}/status",
    response_model=AdminListingResponse,
    response_model_by_alias=True,
)
async def update_listing_status(
    category: AdminListingCategory,
    listing_id: UUID,
    payload: ListingStatusUpdateRequest,
    db: Session = Depends(get_db),
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    result = service.update_listing_status(category, listing_id, payload.status, reason=payload.reason)
    invalidate_namespaces("listings", "stays")
    try:
        listing = db.get(Listing, listing_id)
        if listing is not None and listing.vendor_id:
            vendor = db.get(User, listing.vendor_id)
            if vendor and vendor.email:
                from app.integrations.email_provider import email_provider
                from app.services.ota_lifecycle_service import _run_bg

                _run_bg(
                    email_provider.send_vendor_listing_moderation_email,
                    vendor_email=vendor.email,
                    vendor_name=vendor.company_name or vendor.full_name or vendor.email,
                    listing_title=listing.title,
                    new_status=str(getattr(payload.status, "value", payload.status)),
                    reason=payload.reason,
                )
    except Exception:
        pass
    return result


@router.put(
    "/{category}/{listing_id}",
    response_model=AdminListingResponse,
    response_model_by_alias=True,
)
@router.patch(
    "/{category}/{listing_id}",
    response_model=AdminListingResponse,
    response_model_by_alias=True,
)
async def update_listing(
    category: AdminListingCategory,
    listing_id: UUID,
    payload: ListingUpdateRequest,
    db: Session = Depends(get_db),
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    # Verify vendor only updates their own listing
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    if role_str != UserRole.ADMIN.value:
        listing = db.get(Listing, listing_id)
        if listing is None:
            raise AdminAPIError(status_code=status.HTTP_404_NOT_FOUND, message="Listing not found")
        if listing.vendor_id != current_user.id:
            raise AdminAPIError(status_code=status.HTTP_403_FORBIDDEN, message="Not authorized to edit this listing")

    result = service.update_listing(
        category,
        listing_id,
        payload.model_dump(by_alias=False, exclude_unset=True),
        current_user=current_user,
    )
    invalidate_namespaces("listings", "stays")
    return result


@router.put(
    "/{listing_id}",
    response_model=AdminListingResponse,
    response_model_by_alias=True,
)
@router.patch(
    "/{listing_id}",
    response_model=AdminListingResponse,
    response_model_by_alias=True,
)
async def update_listing_any(
    listing_id: UUID,
    payload: ListingUpdateRequest,
    db: Session = Depends(get_db),
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(get_current_user),
):
    listing = db.get(Listing, listing_id)
    if listing is None:
        raise AdminAPIError(status_code=status.HTTP_404_NOT_FOUND, message="Listing not found")
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    if role_str != UserRole.ADMIN.value and listing.vendor_id != current_user.id:
        raise AdminAPIError(status_code=status.HTTP_403_FORBIDDEN, message="Not authorized to edit this listing")

    raw_type = listing.listing_type.value if hasattr(listing.listing_type, "value") else str(listing.listing_type)
    cat = "stay" if raw_type == ListingType.HOTEL.value else raw_type
    result = service.update_listing(
        cat,
        listing_id,
        payload.model_dump(by_alias=False, exclude_unset=True),
        current_user=current_user,
    )
    invalidate_namespaces("listings", "stays")
    return result


@router.delete("/{category}/{listing_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_listing(
    category: AdminListingCategory,
    listing_id: UUID,
    service: AdminDashboardService = Depends(get_admin_service),
    current_user: User = Depends(require_role([UserRole.ADMIN])),
):
    service.delete_listing(category, listing_id)
    invalidate_namespaces("listings", "stays")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{category}/{listing_id}/media",
    response_model=MediaUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
def upload_listing_media(
    category: AdminListingCategory,
    listing_id: UUID,
    files: list[UploadFile] = File(...),
    alt_texts: list[str] | str | None = Form(None),
    is_primary: bool = Form(False),
    sort_orders: list[int] | int | None = Form(None),
    service: MediaService = Depends(get_media_service),
    current_user: User = Depends(get_current_user),
):
    _ensure_category_matches_listing(service, category, listing_id, current_user)
    norm_alt_texts = [alt_texts] if isinstance(alt_texts, str) else alt_texts
    norm_sort_orders = [sort_orders] if isinstance(sort_orders, int) else sort_orders
    result = service.upload_listing_media(listing_id, files, norm_alt_texts, is_primary, norm_sort_orders)
    invalidate_namespaces("listings", "stays")
    return result


@router.get(
    "/{category}/{listing_id}/media",
    response_model=MediaAssetListResponse,
)
async def get_listing_media(
    category: AdminListingCategory,
    listing_id: UUID,
    service: MediaService = Depends(get_media_service),
    current_user: User = Depends(get_current_user),
):
    _ensure_category_matches_listing(service, category, listing_id, current_user)
    return service.list_owner_media(MediaOwnerType.LISTING, listing_id)


@router.patch(
    "/{category}/{listing_id}/media/{media_id}/primary",
    response_model=MediaAssetListResponse,
)
async def set_listing_primary_media(
    category: AdminListingCategory,
    listing_id: UUID,
    media_id: UUID,
    payload: MediaPrimaryUpdateRequest,
    service: MediaService = Depends(get_media_service),
    current_user: User = Depends(get_current_user),
):
    _ensure_category_matches_listing(service, category, listing_id, current_user)
    if not payload.is_primary:
        raise AdminAPIError(status_code=status.HTTP_400_BAD_REQUEST, message="is_primary must be true")
    result = service.set_primary(MediaOwnerType.LISTING, listing_id, media_id)
    invalidate_namespaces("listings", "stays")
    return result


@router.patch(
    "/{category}/{listing_id}/media/{media_id}/alt-text",
    response_model=MediaAssetListResponse,
)
async def update_listing_media_alt_text(
    category: AdminListingCategory,
    listing_id: UUID,
    media_id: UUID,
    payload: MediaAltTextUpdateRequest,
    service: MediaService = Depends(get_media_service),
    current_user: User = Depends(get_current_user),
):
    _ensure_category_matches_listing(service, category, listing_id, current_user)
    return service.update_alt_text(MediaOwnerType.LISTING, listing_id, media_id, payload.alt_text)


@router.patch(
    "/{category}/{listing_id}/media/reorder",
    response_model=MediaAssetListResponse,
)
async def reorder_listing_media(
    category: AdminListingCategory,
    listing_id: UUID,
    payload: MediaReorderRequest,
    service: MediaService = Depends(get_media_service),
    current_user: User = Depends(get_current_user),
):
    _ensure_category_matches_listing(service, category, listing_id, current_user)
    return service.reorder(MediaOwnerType.LISTING, listing_id, payload.items)


@router.delete(
    "/{category}/{listing_id}/media/{media_id}",
    response_model=MediaAssetListResponse,
)
def delete_listing_media(
    category: AdminListingCategory,
    listing_id: UUID,
    media_id: UUID,
    service: MediaService = Depends(get_media_service),
    current_user: User = Depends(get_current_user),
):
    _ensure_category_matches_listing(service, category, listing_id, current_user)
    result = service.delete_media(MediaOwnerType.LISTING, listing_id, media_id)
    invalidate_namespaces("listings", "stays")
    return result

