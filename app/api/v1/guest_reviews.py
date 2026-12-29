from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_role
from app.config.database import get_db
from app.core.cache import cached_json_response, invalidate_namespaces, lazy_db_session
from app.models.enum import UserRole
from app.models.user import User
from app.repositories.guest_review_repo import GuestReviewRepository
from app.schemas.guest_review_schema import (
    GuestReviewCreate,
    GuestReviewResponse,
    GuestReviewVendorReply,
    ListingReviewEligibilityResponse,
    MyReviewsResponse,
)

router = APIRouter()


def get_guest_review_repository(db: Session = Depends(get_db)) -> GuestReviewRepository:
    """Dependency to get guest review repository."""
    return GuestReviewRepository(db)


@router.post("", response_model=GuestReviewResponse, status_code=status.HTTP_201_CREATED, include_in_schema=False)
@router.post("/", response_model=GuestReviewResponse, status_code=status.HTTP_201_CREATED)
def create_guest_review(
    review_data: GuestReviewCreate,
    current_user: User = Depends(get_current_user),
    review_repo: GuestReviewRepository = Depends(get_guest_review_repository),
):
    """Create a verified guest review (only guests with a confirmed booking for the listing)."""
    review = review_repo.create_verified_review(current_user, review_data)
    invalidate_namespaces("reviews", "listings")
    return review


@router.get("/my", response_model=MyReviewsResponse)
def get_my_reviews_and_eligibility(
    current_user: User = Depends(get_current_user),
    review_repo: GuestReviewRepository = Depends(get_guest_review_repository),
):
    """Return the signed-in customer's submitted reviews and confirmed bookings eligible for review."""
    return MyReviewsResponse(
        reviews=review_repo.get_by_user(current_user),
        eligible_bookings=review_repo.get_eligible_bookings(current_user),
    )


@router.get("/eligibility/{listing_id}", response_model=ListingReviewEligibilityResponse)
def get_listing_review_eligibility(
    listing_id: UUID,
    current_user: User = Depends(get_current_user),
    review_repo: GuestReviewRepository = Depends(get_guest_review_repository),
):
    """Check whether the signed-in guest can review a specific listing."""
    canonical_id = review_repo.resolve_canonical_listing_id(listing_id) or listing_id
    bookings = review_repo.get_eligible_bookings(current_user, filter_listing_id=canonical_id)
    unreviewed = [b for b in bookings if not b.already_reviewed]
    already_reviewed = bool(bookings) and not unreviewed
    reason = None
    if not bookings:
        reason = "Verified guests with a confirmed booking for this listing can write a review."
    elif already_reviewed:
        reason = "You have already reviewed your confirmed booking for this listing."
    return ListingReviewEligibilityResponse(
        listing_id=canonical_id,
        can_review=len(unreviewed) > 0,
        already_reviewed=already_reviewed,
        eligible_bookings=bookings,
        reason=reason,
    )


@router.get("/vendor/my", response_model=List[GuestReviewResponse])
def get_vendor_listing_reviews(
    current_user: User = Depends(require_role([UserRole.VENDOR, UserRole.ADMIN])),
    review_repo: GuestReviewRepository = Depends(get_guest_review_repository),
):
    """Return published guest reviews across the signed-in vendor's listings."""
    return review_repo.get_for_vendor(current_user)


@router.post("/{review_id}/reply", response_model=GuestReviewResponse)
def reply_to_guest_review(
    review_id: UUID,
    body: GuestReviewVendorReply,
    current_user: User = Depends(require_role([UserRole.VENDOR, UserRole.ADMIN])),
    review_repo: GuestReviewRepository = Depends(get_guest_review_repository),
):
    """Allow the listing vendor or an admin to post/update a public response on a guest review."""
    updated = review_repo.set_vendor_reply(review_id, current_user, body.reply)
    invalidate_namespaces("reviews")
    return updated


@router.get("/listing/{listing_id}/", response_model=List[GuestReviewResponse], include_in_schema=False)
@router.get("/listing/{listing_id}", response_model=List[GuestReviewResponse])
async def get_guest_reviews_by_listing(listing_id: UUID, request: Request):
    """Get all published guest reviews for a specific listing (zero-DB on cache HIT)."""
    def _load() -> List[GuestReviewResponse]:
        with lazy_db_session(request) as db:
            return GuestReviewRepository(db).get_by_listing(listing_id)

    return await cached_json_response(
        "reviews",
        f"guest:{listing_id}",
        ttl_seconds=300.0,
        loader=_load,
        cache_control="public, max-age=60, stale-while-revalidate=120",
    )
