from sqlalchemy import Boolean, Column, DateTime, Enum, ForeignKey, Integer, JSON, String, Text, UUID
from sqlalchemy.orm import relationship

from app.models.base import Base, TimestampMixin, UUIDMixin
from app.models.enum import ReviewStatus


class Review(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "reviews"

    booking_id = Column(
        UUID(as_uuid=True),
        ForeignKey("bookings.id"),
        nullable=True,
        index=True,
    )

    inquiry_id = Column(
        UUID(as_uuid=True),
        ForeignKey("booking_inquiries.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    booking_reference = Column(String(64), nullable=True, index=True)

    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id"),
        nullable=False,
        index=True,
    )

    listing_id = Column(
        UUID(as_uuid=True),
        ForeignKey("listings.id"),
        nullable=False,
        index=True,
    )

    rating = Column(Integer, nullable=False)
    title = Column(String, nullable=True)
    comment = Column(Text, nullable=True)
    category_ratings = Column(JSON, nullable=True)
    reviewer_name = Column(String(140), nullable=True)
    is_verified_booking = Column(Boolean, nullable=False, default=True)

    vendor_reply = Column(Text, nullable=True)
    vendor_replied_at = Column(DateTime(timezone=True), nullable=True)

    status = Column(
        Enum(ReviewStatus, name="review_status_enum"),
        nullable=False,
        default=ReviewStatus.PUBLISHED,
    )

    # Relationships
    user = relationship("User", back_populates="reviews")
    listing = relationship("Listing", back_populates="reviews")
    booking = relationship("Booking", back_populates="reviews")
    inquiry = relationship("BookingInquiry", foreign_keys=[inquiry_id])
