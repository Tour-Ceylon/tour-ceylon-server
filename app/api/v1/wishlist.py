from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.core.rate_limit import enforce_wishlist_toggle_rate_limit
from app.models.user import User
from app.schemas.wishlist_schema import (
    FullWishlistResponse,
    WishlistItemType,
    WishlistStatusResponse,
    WishlistToggleRequest,
    WishlistToggleResponse,
)
from app.services.wishlist_service import get_full_wishlist, is_wishlisted, toggle_wishlist

router = APIRouter()


@router.post("/toggle", response_model=WishlistToggleResponse)
def toggle(
    payload: WishlistToggleRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    enforce_wishlist_toggle_rate_limit(current_user.id)
    return toggle_wishlist(
        db=db,
        user_id=current_user.id,
        item_id=payload.item_id,
        item_type=payload.item_type.value,
    )


@router.get("", response_model=FullWishlistResponse)
def get(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return get_full_wishlist(
        db=db,
        user_id=current_user.id,
    )


@router.get("/status", response_model=WishlistStatusResponse)
def get_status(
    item_id: UUID = Query(...),
    item_type: WishlistItemType = Query(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {
        "is_wishlisted": is_wishlisted(
            db=db,
            user_id=current_user.id,
            item_id=item_id,
            item_type=item_type.value,
        )
    }
