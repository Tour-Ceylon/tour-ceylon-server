from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import require_role
from app.config.database import get_db
from app.core.cache import cached_json_response, invalidate_namespaces, lazy_db_session
from app.models.enum import UserRole
from app.models.user import User
from app.repositories.review_repo import ReviewMetricRepository
from app.schemas.review_metric_schema import ReviewMetricCreate, ReviewMetricResponse

router = APIRouter()


def get_review_metric_repository(db: Session = Depends(get_db)) -> ReviewMetricRepository:
    """Dependency to get review metric repository"""
    return ReviewMetricRepository(db)


@router.post("/", response_model=ReviewMetricResponse, status_code=status.HTTP_201_CREATED)
def create_review_metric(
    metric_data: ReviewMetricCreate,
    admin_user: User = Depends(require_role([UserRole.ADMIN])),
    metric_repo: ReviewMetricRepository = Depends(get_review_metric_repository)
):
    """Create a new review metric (admin only)."""
    try:
        metric = metric_repo.create(metric_data)
        invalidate_namespaces("reviews", "listings")
        return metric
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create review metric"
        )


@router.get("/listing/{listing_id}/", response_model=List[ReviewMetricResponse], include_in_schema=False)
@router.get("/listing/{listing_id}", response_model=List[ReviewMetricResponse])
async def get_review_metrics_by_listing(listing_id: UUID, request: Request):
    """Get all review metrics for a specific listing (zero-DB on cache HIT)."""
    def _load() -> List[ReviewMetricResponse]:
        with lazy_db_session(request) as db:
            metrics = ReviewMetricRepository(db).get_by_listing(listing_id)
            return [ReviewMetricResponse.model_validate(m) for m in metrics]

    return await cached_json_response(
        "reviews",
        f"metrics:{listing_id}",
        ttl_seconds=300.0,
        loader=_load,
        cache_control="public, max-age=60, stale-while-revalidate=120",
    )