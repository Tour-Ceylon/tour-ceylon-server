from pydantic import AfterValidator, BaseModel, EmailStr, Field
from typing import Annotated, List, Literal, Optional
from datetime import date, time
from decimal import Decimal
from uuid import UUID

# Sri Lanka's bounding box with a margin of roughly 30 to 40 km.
def _within(low: str, high: str):
    def check(value: Optional[Decimal]) -> Optional[Decimal]:
        if value is not None and not Decimal(low) <= value <= Decimal(high):
            raise ValueError("Coordinates must be within Sri Lanka.")
        return value

    return AfterValidator(check)


Latitude = Annotated[Optional[Decimal], _within("5.5", "10.2")]
Longitude = Annotated[Optional[Decimal], _within("79.2", "82.3")]

# Vehicle Category Schema
class VehicleCategoryBase(BaseModel):
    name: str
    slug: str
    description: Optional[str] = None
    passenger_capacity: int
    luggage_capacity: int
    base_fare: Decimal
    price_per_km: Decimal
    minimum_fare: Decimal
    airport_surcharge: Decimal
    night_surcharge: Decimal
    currency: str
    image_url: Optional[str] = None
    features: Optional[List[str]] = []

class VehicleCategoryCreate(VehicleCategoryBase):
    pass

class VehicleCategoryUpdate(BaseModel):
    name: Optional[str] = None
    slug: Optional[str] = None
    description: Optional[str] = None
    passenger_capacity: Optional[int] = None
    luggage_capacity: Optional[int] = None
    base_fare: Optional[Decimal] = None
    price_per_km: Optional[Decimal] = None
    minimum_fare: Optional[Decimal] = None
    airport_surcharge: Optional[Decimal] = None
    night_surcharge: Optional[Decimal] = None
    currency: Optional[str] = None
    image_url: Optional[str] = None
    features: Optional[List[str]] = None
    is_active: Optional[bool] = None
    sort_order: Optional[int] = None

class VehicleCategoryResponse(VehicleCategoryBase):
    id: UUID
    is_active: bool
    sort_order: int | None = None

    class Config:
        from_attributes = True

# Estimation schemas
class TransportEstimateRequest(BaseModel):
    pickup_location: str  # Can be lat,lng or name
    destination_location: str
    travel_date: date
    pickup_time: time
    pickup_lat: Latitude = None
    pickup_lng: Longitude = None
    destination_lat: Latitude = None
    destination_lng: Longitude = None

class TransportLocationSuggestion(BaseModel):
    label: str
    lat: float
    lng: float
    place_id: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    country: Optional[str] = None

class VehicleEstimate(BaseModel):
    category_id: UUID
    category_name: str
    category_slug: Optional[str] = None
    image_url: Optional[str] = None
    passenger_capacity: int
    luggage_capacity: int
    features: List[str]
    
    base_fare: Decimal
    price_per_km: Decimal
    route_price: Decimal
    surcharges: Decimal
    total_price: Decimal
    currency: str

class TransportEstimateResponse(BaseModel):
    pickup_location: str
    destination_location: str
    distance_km: float
    duration_minutes: int
    estimates: List[VehicleEstimate]

# Booking schemas
class TransportBookingCreate(BaseModel):
    vehicle_category_id: UUID
    
    # Customer Details
    customer_name: str = Field(..., min_length=1, max_length=200)
    customer_email: EmailStr
    customer_phone: str = Field(..., min_length=5, max_length=40)
    customer_country: Optional[str] = None

    # Route Details
    pickup_location: str
    pickup_lat: Latitude = None
    pickup_lng: Longitude = None
    destination_location: str
    destination_lat: Latitude = None
    destination_lng: Longitude = None
    # Accepted from older clients and ignored: the server works these out.
    distance_km: Optional[Decimal] = None
    estimated_duration_minutes: Optional[int] = None

    # Travel Details
    travel_date: date
    pickup_time: time
    passengers_count: int = Field(..., ge=1, le=50)
    luggage_count: int = Field(..., ge=0, le=50)
    special_requests: Optional[str] = Field(None, max_length=1000)

    # Accepted from older clients and ignored: the server sets the fare.
    base_fare: Optional[Decimal] = None
    price_per_km: Optional[Decimal] = None
    route_price: Optional[Decimal] = None
    extra_charges: Optional[Decimal] = None
    total_price: Optional[Decimal] = None
    currency: Optional[str] = None

class TransportBookingResponse(BaseModel):
    id: UUID
    booking_reference: str
    booking_status: str
    payment_status: str
    total_price: Decimal
    currency: str

    class Config:
        from_attributes = True

class TransportBookingDetailResponse(BaseModel):
    id: UUID
    booking_reference: str
    
    # Customer Details
    customer_name: str
    customer_email: EmailStr
    customer_phone: str
    customer_country: Optional[str] = None

    # Route Details
    pickup_location: str
    pickup_lat: Optional[Decimal] = None
    pickup_lng: Optional[Decimal] = None
    destination_location: str
    destination_lat: Optional[Decimal] = None
    destination_lng: Optional[Decimal] = None
    distance_km: Decimal
    estimated_duration_minutes: int

    # Travel Details
    travel_date: date
    pickup_time: time
    passengers_count: int
    luggage_count: int
    special_requests: Optional[str] = None

    # Pricing
    base_fare: Decimal
    price_per_km: Decimal
    route_price: Decimal
    extra_charges: Decimal
    total_price: Decimal
    currency: str

    # Status
    booking_status: str
    payment_status: str
    
    # Admin
    internal_notes: Optional[str] = None
    
    vehicle_category: Optional[VehicleCategoryResponse] = None

    class Config:
        from_attributes = True

class TransportBookingStatusResponse(TransportBookingDetailResponse):
    """Result of a status change or cancellation."""
    # Set only when the booking was cancelled but its payment could not be refunded.
    refund_warning: Optional[str] = None

class TransportBookingStatusUpdate(BaseModel):
    booking_status: Literal["pending", "confirmed", "completed", "cancelled"]

class TransportBookingNotesUpdate(BaseModel):
    internal_notes: str


class TransportBookingCancelRequest(BaseModel):
    """Guest cancellation: the reference plus the email used to book proves ownership."""
    email: EmailStr
