from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.models.booking import Booking
from app.models.bookingItem import BookingItem
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import BookingStatus, InquiryStatus, ReviewStatus, UserRole
from app.models.listing import Listing
from app.models.review import Review
from app.models import StayProperty
from app.models.user import User
from app.schemas.guest_review_schema import (
    EligibleReviewBooking,
    GuestReviewCreate,
    GuestReviewResponse,
)


def _format_reviewer_name(user: Optional[User], fallback_name: Optional[str] = None) -> str:
    raw = (fallback_name or "").strip()
    if not raw and user is not None:
        raw = (user.full_name or "").strip()
        if not raw and user.email:
            raw = user.email.split("@")[0].replace(".", " ").replace("_", " ").strip().title()
    if not raw:
        return "Verified Guest"
    parts = [p for p in raw.split() if p]
    if len(parts) >= 2:
        return f"{parts[0]} {parts[-1][0].upper()}."
    return parts[0]


def _serialize_review(review: Review, *, include_reference: bool = False) -> GuestReviewResponse:
    author = (review.reviewer_name or "").strip()
    if not author and review.user is not None:
        author = _format_reviewer_name(review.user)
    if not author:
        author = "Verified Guest"
    quote = (review.comment or review.title or "").strip()
    listing_title = review.listing.title if getattr(review, "listing", None) is not None else None
    status_val = review.status.value if hasattr(review.status, "value") else str(review.status)
    return GuestReviewResponse(
        id=review.id,
        listing_id=review.listing_id,
        author=author,
        quote=quote,
        title=review.title,
        rating=int(review.rating or 5),
        category_ratings=getattr(review, "category_ratings", None) or None,
        verified=bool(getattr(review, "is_verified_booking", True)),
        status=status_val,
        booking_reference=review.booking_reference if include_reference else None,
        listing_title=listing_title,
        vendor_reply=review.vendor_reply,
        vendor_replied_at=review.vendor_replied_at,
        created_at=review.created_at,
    )


class GuestReviewRepository:
    """Verified guest review repository backed by the `reviews` table."""

    def __init__(self, db: Session):
        self.db = db

    def resolve_canonical_listing_id(self, raw_id: UUID) -> Optional[UUID]:
        """Resolve either a Listing.id or a StayProperty.id to the canonical Listing.id."""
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
        return None

    def get_by_listing(self, listing_id: UUID) -> List[GuestReviewResponse]:
        canonical_id = self.resolve_canonical_listing_id(listing_id) or listing_id
        rows = (
            self.db.query(Review)
            .options(joinedload(Review.user), joinedload(Review.listing))
            .filter(
                Review.listing_id == canonical_id,
                Review.status == ReviewStatus.PUBLISHED,
            )
            .order_by(Review.created_at.desc())
            .all()
        )
        return [_serialize_review(r, include_reference=False) for r in rows]

    def get_by_user(self, user: User) -> List[GuestReviewResponse]:
        rows = (
            self.db.query(Review)
            .options(joinedload(Review.user), joinedload(Review.listing))
            .filter(Review.user_id == user.id)
            .order_by(Review.created_at.desc())
            .all()
        )
        return [_serialize_review(r, include_reference=True) for r in rows]

    def get_eligible_bookings(
        self,
        user: User,
        *,
        filter_listing_id: Optional[UUID] = None,
    ) -> List[EligibleReviewBooking]:
        """Find all confirmed/completed bookings belonging to `user` and mark review status."""
        target_listing_id = (
            self.resolve_canonical_listing_id(filter_listing_id) or filter_listing_id
            if filter_listing_id
            else None
        )

        # Load user's existing reviews keyed by (listing_id, booking_reference) and by listing_id
        existing_reviews = (
            self.db.query(Review)
            .filter(Review.user_id == user.id)
            .all()
        )
        by_listing_ref: Dict[Tuple[UUID, str], Review] = {}
        by_listing_any: Dict[UUID, Review] = {}
        for rev in existing_reviews:
            if rev.booking_reference:
                by_listing_ref[(rev.listing_id, rev.booking_reference.strip().upper())] = rev
            by_listing_any.setdefault(rev.listing_id, rev)

        results: List[EligibleReviewBooking] = []
        seen_keys: set[Tuple[UUID, str]] = set()

        # 1. BookingInquiry records matching user's email (primary checkout flow)
        user_email = (user.email or "").strip().lower()
        if user_email:
            inquiries = (
                self.db.query(BookingInquiry)
                .filter(
                    func.lower(BookingInquiry.email) == user_email,
                    BookingInquiry.status == InquiryStatus.CONVERTED_TO_BOOKING,
                )
                .order_by(BookingInquiry.created_at.desc())
                .all()
            )
            for inq in inquiries:
                if "[no-show" in (inq.internal_notes or "").lower():
                    continue
                ref = (inq.reference or "").strip().upper()
                for item in inq.cart_items or []:
                    if not isinstance(item, dict):
                        continue
                    raw_lid = item.get("listing_id") or item.get("listingId")
                    if not raw_lid:
                        continue
                    try:
                        parsed_lid = UUID(str(raw_lid))
                    except (ValueError, TypeError):
                        continue
                    canonical_lid = self.resolve_canonical_listing_id(parsed_lid)
                    if canonical_lid is None:
                        continue
                    if target_listing_id and canonical_lid != target_listing_id:
                        continue
                    dedupe_key = (canonical_lid, ref)
                    if dedupe_key in seen_keys:
                        continue
                    seen_keys.add(dedupe_key)

                    listing = self.db.get(Listing, canonical_lid)
                    listing_title = (
                        (listing.title if listing else None)
                        or str(item.get("title") or "Listing")
                    )
                    existing = by_listing_ref.get(dedupe_key)
                    if existing is None and ref == "":
                        existing = by_listing_any.get(canonical_lid)
                    raw_date = item.get("travel_date") or item.get("travelDate") or item.get("start_date")
                    results.append(
                        EligibleReviewBooking(
                            listing_id=canonical_lid,
                            listing_title=listing_title,
                            booking_reference=ref or str(inq.id)[:8].upper(),
                            inquiry_id=inq.id,
                            booking_id=None,
                            travel_date=str(raw_date).split("T")[0] if raw_date else None,
                            already_reviewed=existing is not None,
                            existing_review_id=existing.id if existing else None,
                            existing_rating=int(existing.rating) if existing else None,
                        )
                    )

        # 2. Legacy/direct Booking rows belonging to user.id
        bookings = (
            self.db.query(Booking)
            .options(joinedload(Booking.booking_items).joinedload(BookingItem.listing))
            .filter(
                Booking.user_id == user.id,
                Booking.status.in_((BookingStatus.CONFIRMED, BookingStatus.COMPLETED)),
            )
            .order_by(Booking.created_at.desc())
            .all()
        )
        for bk in bookings:
            ref = (bk.booking_reference or str(bk.id)[:8]).strip().upper()
            for item in bk.booking_items or []:
                canonical_lid = item.listing_id
                if target_listing_id and canonical_lid != target_listing_id:
                    continue
                dedupe_key = (canonical_lid, ref)
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                existing = by_listing_ref.get(dedupe_key)
                if existing is None:
                    existing = next(
                        (r for r in existing_reviews if r.booking_id == bk.id and r.listing_id == canonical_lid),
                        None,
                    )
                results.append(
                    EligibleReviewBooking(
                        listing_id=canonical_lid,
                        listing_title=item.listing.title if item.listing else "Listing",
                        booking_reference=ref,
                        inquiry_id=None,
                        booking_id=bk.id,
                        travel_date=item.start_date.isoformat() if getattr(item, "start_date", None) else None,
                        already_reviewed=existing is not None,
                        existing_review_id=existing.id if existing else None,
                        existing_rating=int(existing.rating) if existing else None,
                    )
                )

        return results

    def create_verified_review(self, user: User, payload: GuestReviewCreate) -> GuestReviewResponse:
        canonical_lid = self.resolve_canonical_listing_id(payload.listing_id)
        if canonical_lid is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Listing not found.",
            )

        eligible = self.get_eligible_bookings(user, filter_listing_id=canonical_lid)
        if not eligible:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only verified guests with a confirmed booking for this listing can submit a review.",
            )

        # Match requested booking_reference / inquiry_id / booking_id if supplied; otherwise pick first unreviewed booking
        chosen: Optional[EligibleReviewBooking] = None
        req_ref = (payload.booking_reference or "").strip().upper()
        if req_ref or payload.inquiry_id or payload.booking_id:
            for item in eligible:
                if req_ref and item.booking_reference.upper() == req_ref:
                    chosen = item
                    break
                if payload.inquiry_id and item.inquiry_id == payload.inquiry_id:
                    chosen = item
                    break
                if payload.booking_id and item.booking_id == payload.booking_id:
                    chosen = item
                    break
            if chosen is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="That booking reference does not match a confirmed booking for this listing.",
                )
            if chosen.already_reviewed:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="You have already submitted a review for this booking.",
                )
        else:
            chosen = next((item for item in eligible if not item.already_reviewed), None)
            if chosen is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="You have already reviewed all of your confirmed bookings for this listing.",
                )

        fallback_name = None
        if chosen.inquiry_id:
            inq = self.db.get(BookingInquiry, chosen.inquiry_id)
            if inq:
                fallback_name = f"{inq.first_name or ''} {inq.last_name or ''}".strip()

        review = Review(
            booking_id=chosen.booking_id,
            inquiry_id=chosen.inquiry_id,
            booking_reference=chosen.booking_reference,
            user_id=user.id,
            listing_id=canonical_lid,
            rating=payload.rating,
            title=payload.title,
            comment=payload.comment,
            category_ratings=payload.category_ratings,
            reviewer_name=_format_reviewer_name(user, fallback_name),
            is_verified_booking=True,
            status=ReviewStatus.PUBLISHED,
        )
        self.db.add(review)
        self.db.commit()
        self.db.refresh(review)
        # Reload with relationships for consistent response
        loaded = (
            self.db.query(Review)
            .options(joinedload(Review.user), joinedload(Review.listing))
            .filter(Review.id == review.id)
            .first()
        )
        return _serialize_review(loaded or review, include_reference=True)

    def get_for_vendor(self, vendor_user: User) -> List[GuestReviewResponse]:
        query = (
            self.db.query(Review)
            .join(Listing, Listing.id == Review.listing_id)
            .options(joinedload(Review.user), joinedload(Review.listing))
        )
        if vendor_user.role != UserRole.ADMIN:
            query = query.filter(
                Listing.vendor_id == vendor_user.id,
                Review.status == ReviewStatus.PUBLISHED,
            )
        rows = query.order_by(Review.created_at.desc()).limit(200).all()
        return [_serialize_review(r, include_reference=True) for r in rows]

    def set_vendor_reply(self, review_id: UUID, actor: User, reply_text: str) -> GuestReviewResponse:
        review = (
            self.db.query(Review)
            .options(joinedload(Review.user), joinedload(Review.listing))
            .filter(Review.id == review_id)
            .first()
        )
        if review is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Review not found.")

        listing = review.listing or self.db.get(Listing, review.listing_id)
        is_owner = listing is not None and listing.vendor_id == actor.id
        if not is_owner and actor.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the listing partner or an administrator can reply to this review.",
            )

        review.vendor_reply = reply_text.strip()
        review.vendor_replied_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(review)
        return _serialize_review(review, include_reference=True)
