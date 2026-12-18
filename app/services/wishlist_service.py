import logging
from typing import Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.orm import Session, selectinload

from app.models.enum import ListingType
from app.models.listing import Listing
from app.models.listingVariant import ListingVariant
from app.models.wishlist import Wishlist

VALID_ITEM_TYPES = {"tour_package", "destination"}
logger = logging.getLogger("app.wishlist")


def _as_uuid(value: UUID | str, field_name: str) -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid UUID for {field_name}",
        ) from exc


def _validate_item_type(item_type: str) -> str:
    normalized = str(item_type).strip().lower()
    if normalized not in VALID_ITEM_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="item_type must be either 'tour_package' or 'destination'",
        )
    return normalized


def _resolve_cover_url(listing: Listing) -> Optional[str]:
    if listing.cover_media:
        url = getattr(listing.cover_media, "secure_url", None) or getattr(listing.cover_media, "url", None)
        if url:
            return url
    for asset in getattr(listing, "media_assets", None) or []:
        url = getattr(asset, "secure_url", None) or getattr(asset, "url", None)
        if url:
            return url
    for item in getattr(listing, "media", None) or []:
        url = getattr(item, "url", None)
        if url:
            return url
    return None


def _resolve_base_price(listing: Listing) -> Optional[float]:
    prices: list[float] = []
    for variant in getattr(listing, "variants", None) or []:
        pricing = getattr(variant, "pricing", None)
        raw = pricing.get("amount") if isinstance(pricing, dict) else getattr(variant, "base_price", None)
        if raw is not None:
            try:
                val = float(raw)
                if val > 0:
                    prices.append(val)
            except (TypeError, ValueError):
                pass
    return min(prices) if prices else None


def _serialize_listing(listing: Listing) -> dict:
    listing_type_val = getattr(listing.listing_type, "value", str(listing.listing_type))
    currency_val = getattr(listing.base_currency, "value", str(listing.base_currency or "LKR"))
    cover_url = _resolve_cover_url(listing)
    base_price = _resolve_base_price(listing)

    return {
        "id": str(listing.id),
        "title": listing.title,
        "name": listing.title,
        "slug": listing.slug,
        "listing_type": listing_type_val,
        "category": listing_type_val,
        "summary": listing.description,
        "base_currency": currency_val,
        "currency": currency_val,
        "base_price": base_price,
        "price": base_price,
        "cover_image": cover_url,
        "image": cover_url,
    }


def toggle_wishlist(
    db: Session,
    user_id: UUID | str,
    item_id: UUID | str,
    item_type: str,
) -> dict:
    validated_user_id = _as_uuid(user_id, "user_id")
    validated_item_id = _as_uuid(item_id, "item_id")
    validated_item_type = _validate_item_type(item_type)

    listing = db.query(Listing.id).filter(Listing.id == validated_item_id).first()
    if listing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{validated_item_type} item not found",
        )

    existing = (
        db.query(Wishlist)
        .filter(
            Wishlist.user_id == validated_user_id,
            Wishlist.listing_id == validated_item_id,
        )
        .first()
    )

    if existing is not None:
        db.delete(existing)
        db.commit()
        logger.info(
            "wishlist.removed user_id=%s listing_id=%s item_type=%s",
            validated_user_id,
            validated_item_id,
            validated_item_type,
        )
        return {"status": "removed"}

    row = Wishlist(user_id=validated_user_id, listing_id=validated_item_id)
    db.add(row)
    db.commit()
    logger.info(
        "wishlist.added user_id=%s listing_id=%s item_type=%s",
        validated_user_id,
        validated_item_id,
        validated_item_type,
    )
    return {"status": "added"}


def is_wishlisted(
    db: Session,
    user_id: UUID | str,
    item_id: UUID | str,
    item_type: str,
) -> bool:
    validated_user_id = _as_uuid(user_id, "user_id")
    validated_item_id = _as_uuid(item_id, "item_id")
    _validate_item_type(item_type)

    row = (
        db.query(Wishlist.id)
        .filter(
            Wishlist.user_id == validated_user_id,
            Wishlist.listing_id == validated_item_id,
        )
        .first()
    )
    return row is not None


def get_full_wishlist(db: Session, user_id: UUID | str) -> dict:
    validated_user_id = _as_uuid(user_id, "user_id")

    rows = (
        db.query(Wishlist)
        .options(
            selectinload(Wishlist.listing).selectinload(Listing.cover_media),
            selectinload(Wishlist.listing).selectinload(Listing.media_assets),
            selectinload(Wishlist.listing).selectinload(Listing.media),
            selectinload(Wishlist.listing).selectinload(Listing.variants).selectinload(ListingVariant.pricing_rules),
        )
        .filter(Wishlist.user_id == validated_user_id)
        .order_by(Wishlist.created_at.desc())
        .all()
    )

    packages: list[dict] = []
    destinations: list[dict] = []

    for row in rows:
        listing = row.listing
        if listing is None:
            continue
        serialized = _serialize_listing(listing)
        if listing.listing_type == ListingType.TOUR:
            packages.append(serialized)
        else:
            destinations.append(serialized)

    return {
        "packages": packages,
        "destinations": destinations,
    }
