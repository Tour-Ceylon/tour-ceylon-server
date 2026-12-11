from fastapi import APIRouter

from app.api.v1 import (
    admin,
    auth,
    users,
    listing,
    bookings,
    booking_inquiries,
    wishlist,
    guest_reviews,
    review_metrics,
    rooms,
    includes,
    transport,
    stays,
    vendor_stays,
    vendor_safaris,
    vendor_booking_inquiries,
    notifications,
    drivers,
    driver_trips,
    payments,
    transfers,
)

api_router = APIRouter()

api_router.include_router(
    admin.router,
    prefix="/admin",
    tags=["admin"]
)

api_router.include_router(
    auth.router,
    prefix="/auth",
    tags=["auth"]
)



# Include user routes
api_router.include_router(
    users.router,
    prefix="/users",
    tags=["users"]
)

api_router.include_router(
    listing.router,
    prefix="/listings",
    tags=["listings"]
)

api_router.include_router(
    bookings.router,
    prefix="/bookings",
    tags=["bookings"]
)

api_router.include_router(
    booking_inquiries.router,
    prefix="/booking-inquiries",
    tags=["booking-inquiries"]
)

api_router.include_router(
    wishlist.router,
    prefix="/wishlist",
    tags=["wishlist"]
)

api_router.include_router(
    guest_reviews.router,
    prefix="/guest-reviews",
    tags=["guest-reviews"]
)

api_router.include_router(
    review_metrics.router,
    prefix="/review-metrics",
    tags=["review-metrics"]
)

api_router.include_router(
    rooms.router,
    prefix="/rooms",
    tags=["rooms"]
)

api_router.include_router(
    includes.router,
    prefix="/listing-addons",
    tags=["listing-addons"]
)

api_router.include_router(
    transport.router,
    prefix="/transport",
    tags=["transport"]
)

api_router.include_router(
    stays.router,
    prefix="/stays",
    tags=["stays"]
)

api_router.include_router(
    vendor_stays.router,
    prefix="/vendor/stays",
    tags=["vendor-stays"]
)

api_router.include_router(
    vendor_safaris.router,
    prefix="/vendor/safaris",
    tags=["vendor-safaris"]
)

api_router.include_router(
    vendor_booking_inquiries.router,
    prefix="/vendor/booking-inquiries",
    tags=["vendor-booking-inquiries"]
)

api_router.include_router(
    notifications.router,
    prefix="/notifications",
    tags=["notifications"]
)

api_router.include_router(
    drivers.router,
    tags=["drivers"]
)

api_router.include_router(
    driver_trips.router,
    tags=["driver-trips"]
)

api_router.include_router(
    payments.router,
    prefix="/payments",
    tags=["payments"]
)

api_router.include_router(
    transfers.router,
    prefix="/transfers",
    tags=["transfers"]
)

from app.payments.router import router as payments_router  # noqa: E402

api_router.include_router(
    payments_router,
    prefix="/payments",
    tags=["payments"]
)

from app.api.v1.finance import router as finance_router  # noqa: E402

api_router.include_router(
    finance_router,
    prefix="/finance",
    tags=["finance"]
)
