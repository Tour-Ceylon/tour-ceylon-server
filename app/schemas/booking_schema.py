from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enum import BookingStatus, CurrencyCode, PaymentTransactionStatus, PaymentMethod


class BookingTravelerBase(BaseModel):
    first_name: str
    last_name: str
    age: int
    nationality: str | None = None
    passport_no: str | None = None
    special_notes: str | None = None


class BookingTravelerCreate(BookingTravelerBase):
    pass


class BookingTravelerResponse(BookingTravelerBase):
    id: UUID

    model_config = ConfigDict(from_attributes=True)


class BookingItemBase(BaseModel):
    listing_id: UUID
    variant_id: UUID
    travel_date: date
    quantity: int = Field(ge=1)
    unit_price: float
    total_price: float
    travelers: list[BookingTravelerCreate] = []
    selected_rooms: list[Any] | None = Field(None, alias="selectedRooms")

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    @field_validator("travel_date", mode="before")
    @classmethod
    def parse_travel_date(cls, value: Any) -> date:
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, str):
            val = value.strip()
            if " to " in val:
                val = val.split(" to ")[0].strip()
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                return dt.date()
            except ValueError:
                pass
            try:
                dt = datetime.strptime(val[:10], "%Y-%m-%d")
                return dt.date()
            except ValueError:
                pass
        return date.today()


class BookingItemCreate(BookingItemBase):
    pass


class BookingItemResponse(BookingItemBase):
    id: UUID
    travelers: list[BookingTravelerResponse] = []

    model_config = ConfigDict(from_attributes=True)


class BookingBase(BaseModel):
    booking_reference: str | None = None
    user_id: UUID
    status: BookingStatus = BookingStatus.PENDING
    total_amount: Decimal
    currency: CurrencyCode = CurrencyCode.USD
    payment_method: PaymentMethod = PaymentMethod.PAY_AT_PROPERTY
    payment_status: PaymentTransactionStatus = PaymentTransactionStatus.PENDING
    booked_at: datetime | None = None
    guest_name: str | None = None
    guest_email: str | None = None
    guest_phone: str | None = None
    special_requests: str | None = None


class BookingCreate(BaseModel):
    # NOTE: user_id is deliberately NOT accepted from the client. The booking owner
    # is derived from the authenticated Clerk token in the route layer and passed
    # explicitly to BookingService.create_booking().
    payment_method: PaymentMethod = PaymentMethod.PAY_AT_PROPERTY
    guest_name: str | None = None
    guest_email: str | None = None
    guest_phone: str | None = None
    special_requests: str | None = None
    booking_items: list[BookingItemCreate] = Field(min_length=1)
    check_in_date: date | None = None
    check_out_date: date | None = None


class BookingUpdate(BaseModel):
    # NOTE: user_id is intentionally omitted - BookingRepository.update() blindly
    # setattr()s every provided field, so exposing it here would let any caller
    # reassign a booking to a different user.
    booking_reference: str | None = None
    status: BookingStatus | None = None
    total_amount: Decimal | None = None
    currency: CurrencyCode | None = None
    payment_method: PaymentMethod | None = None
    payment_status: PaymentTransactionStatus | None = None
    booked_at: datetime | None = None
    booking_items: list[BookingItemCreate] | None = None


class BookingResponse(BookingBase):
    id: UUID
    booking_items: list[BookingItemResponse]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BookingReceiptCreate(BaseModel):
    receipt_reference: str
    notes: str | None = None


class NightlyAvailability(BaseModel):
    date: date
    available_units: int
    total_units: int
    booked_units: int
    blocked_units: int
    price: float | None = None
    status: str = "OPEN"


class ListingAvailabilityResponse(BaseModel):
    listing_id: UUID
    start_date: date
    end_date: date
    nights: list[NightlyAvailability]
    variant_availability: dict[str, Any] | None = None


class BookingInDB(BookingResponse):
    pass


class BookingListResponse(BaseModel):
    bookings: list[BookingResponse]
    total: int
    page: int
    per_page: int
    total_pages: int


class BookingSearchParams(BaseModel):
    user_id: UUID | None = None
    listing_id: UUID | None = None
    variant_id: UUID | None = None
    status: BookingStatus | None = None
    booked_at_from: datetime | None = None
    booked_at_to: datetime | None = None
    travel_date_from: date | None = None
    travel_date_to: date | None = None
    min_total_amount: Decimal | None = None
    max_total_amount: Decimal | None = None
    page: int = Field(1, ge=1)
    per_page: int = Field(20, ge=1, le=100)


class BookingStatusUpdate(BaseModel):
    status: BookingStatus


class BookingSummary(BaseModel):
    total_bookings: int
    pending: int
    confirmed: int
    cancelled: int
    completed: int
    total_revenue: Decimal
