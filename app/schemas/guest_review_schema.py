from datetime import datetime
from typing import Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class GuestReviewCreate(BaseModel):
    listing_id: UUID
    rating: int = Field(..., ge=1, le=5, description="Star rating from 1 to 5")
    title: Optional[str] = Field(default=None, max_length=140)
    comment: Optional[str] = Field(default=None, max_length=2000, description="Optional guest review comment")
    category_ratings: Optional[Dict[str, int]] = Field(
        default=None,
        description="Optional per-category ratings (1-5), e.g. Staff, Cleanliness, Location, Comfort, Facilities, Value for money",
    )
    booking_reference: Optional[str] = Field(default=None, max_length=64)
    inquiry_id: Optional[UUID] = None
    booking_id: Optional[UUID] = None

    @field_validator("title", mode="before")
    @classmethod
    def clean_title(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("comment", mode="before")
    @classmethod
    def clean_comment(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("category_ratings", mode="before")
    @classmethod
    def clean_category_ratings(cls, v):
        if v is None:
            return None
        if not isinstance(v, dict):
            raise ValueError("category_ratings must be an object mapping category labels to scores (1-5)")
        cleaned: Dict[str, int] = {}
        for raw_k, raw_score in v.items():
            label = str(raw_k or "").strip()[:48]
            if not label:
                continue
            try:
                score = int(round(float(raw_score)))
            except (TypeError, ValueError):
                continue
            if 1 <= score <= 5:
                cleaned[label] = score
            if len(cleaned) >= 10:
                break
        return cleaned or None


class GuestReviewVendorReply(BaseModel):
    reply: str = Field(..., min_length=2, max_length=1500)

    @field_validator("reply", mode="before")
    @classmethod
    def clean_reply(cls, v):
        return str(v or "").strip()


class GuestReviewResponse(BaseModel):
    id: UUID
    listing_id: UUID
    author: str
    quote: str = ""
    title: Optional[str] = None
    rating: int = 5
    category_ratings: Optional[Dict[str, int]] = None
    verified: bool = True
    status: str = "published"
    booking_reference: Optional[str] = None
    listing_title: Optional[str] = None
    vendor_reply: Optional[str] = None
    vendor_replied_at: Optional[datetime] = None
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class EligibleReviewBooking(BaseModel):
    listing_id: UUID
    listing_title: str
    booking_reference: str
    inquiry_id: Optional[UUID] = None
    booking_id: Optional[UUID] = None
    travel_date: Optional[str] = None
    already_reviewed: bool = False
    existing_review_id: Optional[UUID] = None
    existing_rating: Optional[int] = None


class MyReviewsResponse(BaseModel):
    reviews: List[GuestReviewResponse] = Field(default_factory=list)
    eligible_bookings: List[EligibleReviewBooking] = Field(default_factory=list)


class ListingReviewEligibilityResponse(BaseModel):
    listing_id: UUID
    can_review: bool
    already_reviewed: bool
    eligible_bookings: List[EligibleReviewBooking] = Field(default_factory=list)
    reason: Optional[str] = None
