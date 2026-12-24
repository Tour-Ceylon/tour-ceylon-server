from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.config.database import get_db
from app.core.cache import cached_json_response, invalidate_namespaces, lazy_db_session
from app.models.user import User
from app.repositories.guest_review_repo import GuestReviewRepository
from app.schemas.guest_review_schema import GuestReviewCreate, GuestReviewResponse

router = APIRouter()


def get_guest_review_repository(db: Session = Depends(get_db)) -> GuestReviewRepository:
    """Dependency to get guest review repository"""
    return GuestReviewRepository(db)


@router.post("/", response_model=GuestReviewResponse, status_code=status.HTTP_201_CREATED)
def create_guest_review(
    review_data: GuestReviewCreate,
    current_user: User = Depends(get_current_user),
    review_repo: GuestReviewRepository = Depends(get_guest_review_repository)
):
    """Create a new guest review (authenticated users only)."""
    try:
        review = review_repo.create(review_data)
        invalidate_namespaces("reviews", "listings")
        return review
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create guest review"
        )


@router.get("/listing/{listing_id}", response_model=List[GuestReviewResponse])
async def get_guest_reviews_by_listing(listing_id: UUID, request: Request):
    """Get all guest reviews for a specific listing (zero-DB on cache HIT)."""
    def _load() -> List[GuestReviewResponse]:
        with lazy_db_session(request) as db:
            reviews = GuestReviewRepository(db).get_by_listing(listing_id)
            return [GuestReviewResponse.model_validate(r) for r in reviews]

    return await cached_json_response(
        "reviews",
        f"guest:{listing_id}",
        ttl_seconds=300.0,
        loader=_load,
        cache_control="public, max-age=60, stale-while-revalidate=120",
    )