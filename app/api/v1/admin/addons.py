"""FEAT-3: admin & vendor-scoped CRUD for listing add-ons (stored in `listing_addons`).

The previous version of this router called a repository that was never created, so every call
failed. The customer site reads the public list at GET /listing-addons/listing/{id}.
"""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.api.deps import require_role
from app.config.database import get_db
from app.core.cache import invalidate_namespaces
from app.models.enum import UserRole
from app.models.listing import Listing
from app.models.listingAddOn import ListingAddOn
from app.models.stay import StayProperty
from app.models.user import User
from app.schemas.addon_schema import AddOnCreate, AddOnOut, AddOnUpdate


def _is_vendor(user: User) -> bool:
    role_val = getattr(user.role, "value", user.role)
    return str(role_val or "").strip().upper() == UserRole.VENDOR.value


def require_admin_or_approved_vendor(
    current_user: User = Depends(require_role([UserRole.ADMIN, UserRole.VENDOR])),
) -> User:
    if _is_vendor(current_user):
        if (getattr(current_user, "vendor_status", None) or "").strip().lower() != "approved":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Vendor account must be approved.",
            )
    return current_user


router = APIRouter(
    prefix="/addons",
    tags=["admin-addons"],
    dependencies=[Depends(require_admin_or_approved_vendor)],
)


def _vendor_owned_listing_ids(db: Session, vendor_id: UUID) -> set[UUID]:
    owned = {row[0] for row in db.query(Listing.id).filter(Listing.vendor_id == vendor_id).all()}
    for (prop_listing_id,) in (
        db.query(StayProperty.listing_id)
        .filter(StayProperty.vendor_id == vendor_id, StayProperty.listing_id.isnot(None))
        .all()
    ):
        if prop_listing_id:
            owned.add(prop_listing_id)
    return owned


def _ensure_listing_access(db: Session, listing_id: UUID, current_user: User) -> Listing:
    listing = db.get(Listing, listing_id)
    if listing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listing not found")
    if _is_vendor(current_user):
        owned_ids = _vendor_owned_listing_ids(db, current_user.id)
        if listing.vendor_id != current_user.id and listing.id not in owned_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only manage add-ons for your own listings",
            )
    return listing


def _get_or_404(db: Session, addon_id: UUID) -> ListingAddOn:
    addon = db.get(ListingAddOn, addon_id)
    if addon is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Add-on not found")
    return addon


@router.get("", response_model=list[AddOnOut])
def list_addons(
    listing_id: UUID | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_approved_vendor),
):
    query = db.query(ListingAddOn)
    if _is_vendor(current_user):
        owned_ids = _vendor_owned_listing_ids(db, current_user.id)
        if listing_id is not None:
            if listing_id not in owned_ids:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You can only view add-ons for your own listings",
                )
            query = query.filter(ListingAddOn.listing_id == listing_id)
        else:
            if not owned_ids:
                return []
            query = query.filter(ListingAddOn.listing_id.in_(list(owned_ids)))
    elif listing_id is not None:
        query = query.filter(ListingAddOn.listing_id == listing_id)
    return query.order_by(ListingAddOn.created_at.desc()).limit(500).all()


@router.post("", response_model=AddOnOut, status_code=status.HTTP_201_CREATED)
def create_addon(
    payload: AddOnCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_approved_vendor),
):
    _ensure_listing_access(db, payload.listing_id, current_user)
    addon = ListingAddOn(**{**payload.model_dump(), "base_currency": payload.base_currency.upper()})
    db.add(addon)
    db.commit()
    db.refresh(addon)
    invalidate_namespaces("addons")
    return addon


@router.patch("/{addon_id}", response_model=AddOnOut)
def update_addon(
    addon_id: UUID,
    payload: AddOnUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_approved_vendor),
):
    addon = _get_or_404(db, addon_id)
    _ensure_listing_access(db, addon.listing_id, current_user)
    changes = payload.model_dump(exclude_unset=True)
    if "base_currency" in changes and changes["base_currency"]:
        changes["base_currency"] = changes["base_currency"].upper()
    for field, value in changes.items():
        setattr(addon, field, value)
    db.commit()
    db.refresh(addon)
    invalidate_namespaces("addons")
    return addon


@router.delete("/{addon_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_addon(
    addon_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_approved_vendor),
):
    addon = _get_or_404(db, addon_id)
    _ensure_listing_access(db, addon.listing_id, current_user)
    db.delete(addon)
    db.commit()
    invalidate_namespaces("addons")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
