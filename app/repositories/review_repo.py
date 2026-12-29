from collections import defaultdict
from typing import List
from uuid import NAMESPACE_DNS, UUID, uuid5

from sqlalchemy.orm import Session

from app.models.enum import ReviewStatus
from app.models.listing import Listing
from app.models.review import Review
from app.models.stay import StayProperty
from app.schemas.review_metric_schema import ReviewMetricCreate, ReviewMetricResponse

_PREFERRED_ORDER = [
    "Staff",
    "Facilities",
    "Cleanliness",
    "Comfort",
    "Value for money",
    "Location",
    "Free WiFi",
    "Guide & Host",
    "Organization",
    "Safety & Comfort",
    "Overall Experience",
]


class ReviewMetricRepository:
    """Aggregates real per-category guest review scores (Booking.com-style category bars)."""

    def __init__(self, db: Session):
        self.db = db

    def create(self, metric_data: ReviewMetricCreate):
        raise NotImplementedError("Review metrics are computed automatically from verified guest reviews.")

    def _resolve_canonical_listing_id(self, raw_id: UUID) -> UUID:
        listing = self.db.get(Listing, raw_id)
        if listing is not None:
            return listing.id
        stay = (
            self.db.query(StayProperty)
            .filter((StayProperty.id == raw_id) | (StayProperty.listing_id == raw_id))
            .first()
        )
        if stay is not None and stay.listing_id is not None:
            return stay.listing_id
        return raw_id

    def get_by_listing(self, listing_id: UUID) -> List[ReviewMetricResponse]:
        canonical_id = self._resolve_canonical_listing_id(listing_id)
        rows = (
            self.db.query(Review.category_ratings)
            .filter(
                Review.listing_id == canonical_id,
                Review.status == ReviewStatus.PUBLISHED,
                Review.category_ratings.isnot(None),
            )
            .all()
        )

        sums: dict[str, float] = defaultdict(float)
        counts: dict[str, int] = defaultdict(int)
        for (cat_map,) in rows:
            if not isinstance(cat_map, dict):
                continue
            for label, val in cat_map.items():
                key = str(label or "").strip()
                if not key:
                    continue
                try:
                    score = float(val)
                except (TypeError, ValueError):
                    continue
                if 1.0 <= score <= 5.0:
                    sums[key] += score
                    counts[key] += 1

        if not counts:
            return []

        order_index = {lbl.lower(): idx for idx, lbl in enumerate(_PREFERRED_ORDER)}
        sorted_labels = sorted(
            counts.keys(),
            key=lambda lbl: (order_index.get(lbl.lower(), 999), lbl.lower()),
        )
        return [
            ReviewMetricResponse(
                id=uuid5(NAMESPACE_DNS, f"{canonical_id}:{label.lower()}"),
                listing_id=canonical_id,
                label=label,
                score=round(sums[label] / counts[label], 1),
            )
            for label in sorted_labels
        ]
