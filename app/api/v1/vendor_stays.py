import logging
from datetime import date, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.config.database import get_db
from app.core.cache import invalidate_namespaces
from app.integrations import storage
from app.integrations.storage import StorageError
from app.models.enum import StayBookingStatus, UserRole
from app.models.user import User
from app.repositories.stay_repo import StayRepository
from app.schemas.stay_schema import (
    StayBookingDatesUpdate,
    StayBookingListResponse,
    StayBookingResponse,
    StayCalendarResponse,
    StayInventoryResponse,
    StayRoomBlockListResponse,
    StayPropertyCreate,
    StayPropertyUpdate,
    StayPropertyListResponse,
    StayPropertyResponse,
    StayRoomBlockCreate,
    StayRoomBlockResponse,
    StayRoomTypeCreate,
    StayRoomTypeResponse,
    StayRoomTypeUpdate,
    StayRoomUnitCreate,
    StayRoomUnitResponse,
    StayRoomUnitUpdate,
)
from app.services.stay_inventory_service import StayInventoryService

router = APIRouter()
logger = logging.getLogger("app.vendor_stays")


def get_stay_repository(db: Session = Depends(get_db)) -> StayRepository:
    return StayRepository(db)


def get_stay_inventory_service(db: Session = Depends(get_db)) -> StayInventoryService:
    return StayInventoryService(db)


def require_stay_vendor(current_user: User = Depends(get_current_user)) -> User:
    role = current_user.role.value if hasattr(current_user.role, "value") else current_user.role
    if role in {UserRole.ADMIN.value, "ADMIN", "admin"}:
        return current_user
    if role != UserRole.VENDOR.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only vendors or admins can manage stay applications")
    if current_user.vendor_status != "approved":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Vendor is not approved")
    return current_user


def is_admin_user(user: User) -> bool:
    role = user.role.value if hasattr(user.role, "value") else user.role
    return role in {UserRole.ADMIN.value, "ADMIN", "admin"}


def ensure_property_access(current_user: User, repo: StayRepository, property_id: UUID):
    if is_admin_user(current_user):
        property_record = repo.get_by_id(property_id)
        if property_record is None:
            from app.models.listing import Listing
            listing = repo.db.query(Listing).filter(Listing.id == property_id).first()
            if listing:
                property_record = repo.create_from_listing(listing.vendor_id, property_id)
    else:
        property_record = repo.get_for_vendor(current_user.id, property_id)
        if property_record is None:
            # Check if listing exists and belongs to this vendor before adopting
            from app.models.listing import Listing
            listing = repo.db.query(Listing).filter(Listing.id == property_id).first()
            if listing:
                if listing.vendor_id != current_user.id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Not authorized to manage this stay property",
                    )
                property_record = repo.create_from_listing(current_user.id, property_id)
            
    if property_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stay property not found")
    invalidate_namespaces("stays", "listings")
    return property_record


@router.patch("/{property_id}", response_model=StayPropertyResponse, response_model_by_alias=True)
def patch_stay_property(
    property_id: UUID,
    payload: StayPropertyUpdate,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
):
    try:
        property_record = repo.patch_property(
            property_id, payload, user_id=current_user.id, is_admin=is_admin_user(current_user)
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except StorageError as exc:
        repo.db.rollback()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to upload stay images") from exc
    except SQLAlchemyError as exc:
        repo.db.rollback()
        logger.exception("Failed to patch stay listing property_id=%s", property_id)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to patch stay listing") from exc

    if property_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stay property not found")
    invalidate_namespaces("stays", "listings")
    return property_record


MAX_UPLOAD_IMAGES = 10
MAX_UPLOAD_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


@router.post("/images")
async def upload_stay_images(
    files: list[UploadFile] = File(...),
    current_user: User = Depends(require_stay_vendor),
):
    """DATA-5: upload room / property photos to storage straight away and return their URLs.

    The portal then saves the property with URLs only, instead of packing every photo into the
    save request as a base64 data URL (up to 10 x ~1.5 MB per room).
    """
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No images were sent")
    if len(files) > MAX_UPLOAD_IMAGES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Send at most {MAX_UPLOAD_IMAGES} images at a time")

    uploaded: list[dict] = []
    for upload in files:
        if (upload.content_type or "").lower() not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=f"{upload.filename or 'File'} is not a JPEG, PNG, WebP or GIF image")
        data = await upload.read(MAX_UPLOAD_IMAGE_BYTES + 1)
        if not data:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{upload.filename or 'File'} is empty")
        if len(data) > MAX_UPLOAD_IMAGE_BYTES:
            raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=f"{upload.filename or 'File'} is larger than 10 MB")
        is_valid_magic = (
            data.startswith(b"\xff\xd8\xff")
            or data.startswith(b"\x89PNG\r\n\x1a\n")
            or data.startswith((b"GIF87a", b"GIF89a"))
            or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        )
        if not is_valid_magic:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail=f"{upload.filename or 'File'} content does not match a valid JPEG, PNG, WebP, or GIF image",
            )
        try:
            ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}[
                (upload.content_type or "").lower()
            ]
            key = storage.build_key("vendor-stays", current_user.id, ext)
            result = await run_in_threadpool(storage.put, data, key, (upload.content_type or "").lower())
        except StorageError as exc:
            logger.error("Stay image upload failed for user %s: %s", current_user.id, exc)
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to upload stay images") from exc
        uploaded.append(
            {
                "url": result.url,
                "storageKey": result.key,
                # Deprecated alias of storageKey, kept for the vendor portal contract.
                "cloudinaryPublicId": result.key,
                "width": result.width,
                "height": result.height,
                "bytes": result.bytes,
            }
        )
    return {"images": uploaded}


@router.post("/", response_model=StayPropertyResponse, response_model_by_alias=True, status_code=status.HTTP_201_CREATED)
def create_stay_property(
    payload: StayPropertyCreate,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
):
    try:
        created = repo.create_for_vendor(current_user.id, payload)
        invalidate_namespaces("stays", "listings")
        return created
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except StorageError as exc:
        repo.db.rollback()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to upload stay images") from exc
    except SQLAlchemyError as exc:
        repo.db.rollback()
        logger.exception("Failed to save stay application")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to save stay application") from exc


@router.get("/", response_model=StayPropertyListResponse, response_model_by_alias=True)
def list_stay_properties(
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
):
    properties = repo.list_all() if is_admin_user(current_user) else repo.list_for_vendor(current_user.id)
    return StayPropertyListResponse(properties=properties, total=len(properties))


@router.get("/{property_id}", response_model=StayPropertyResponse, response_model_by_alias=True)
def get_stay_property(
    property_id: UUID,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
):
    return ensure_property_access(current_user, repo, property_id)


@router.put("/{property_id}", response_model=StayPropertyResponse, response_model_by_alias=True)
def update_stay_property(
    property_id: UUID,
    payload: StayPropertyCreate,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
):
    try:
        property_record = repo.update_property(
            property_id, payload, user_id=current_user.id, is_admin=is_admin_user(current_user)
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except StorageError as exc:
        repo.db.rollback()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Failed to upload stay images") from exc
    except SQLAlchemyError as exc:
        repo.db.rollback()
        logger.exception("Failed to update stay listing property_id=%s", property_id)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update stay listing") from exc

    if property_record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stay property not found")
    invalidate_namespaces("stays", "listings")
    return property_record


@router.get("/{property_id}/inventory", response_model=StayInventoryResponse, response_model_by_alias=True)
def get_stay_inventory(
    property_id: UUID,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    ensure_property_access(current_user, repo, property_id)
    try:
        return service.list_inventory(property_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{property_id}/room-types", response_model=StayRoomTypeResponse, response_model_by_alias=True, status_code=status.HTTP_201_CREATED)
def create_room_type(
    property_id: UUID,
    payload: StayRoomTypeCreate,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    ensure_property_access(current_user, repo, property_id)
    try:
        return service.create_room_type(property_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.patch("/{property_id}/room-types/{room_type_id}", response_model=StayRoomTypeResponse, response_model_by_alias=True)
def update_room_type(
    property_id: UUID,
    room_type_id: UUID,
    payload: StayRoomTypeUpdate,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    ensure_property_access(current_user, repo, property_id)
    try:
        return service.update_room_type(property_id, room_type_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/{property_id}/room-types/{room_type_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_room_type(
    property_id: UUID,
    room_type_id: UUID,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    ensure_property_access(current_user, repo, property_id)
    try:
        service.delete_room_type(property_id, room_type_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{property_id}/room-units", response_model=StayRoomUnitResponse, response_model_by_alias=True, status_code=status.HTTP_201_CREATED)
def create_room_unit(
    property_id: UUID,
    payload: StayRoomUnitCreate,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    ensure_property_access(current_user, repo, property_id)
    try:
        return service.create_room_unit(property_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.patch("/{property_id}/room-units/{room_unit_id}", response_model=StayRoomUnitResponse, response_model_by_alias=True)
def update_room_unit(
    property_id: UUID,
    room_unit_id: UUID,
    payload: StayRoomUnitUpdate,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    ensure_property_access(current_user, repo, property_id)
    try:
        return service.update_room_unit(property_id, room_unit_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/{property_id}/room-units/{room_unit_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_room_unit(
    property_id: UUID,
    room_unit_id: UUID,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    ensure_property_access(current_user, repo, property_id)
    try:
        service.delete_room_unit(property_id, room_unit_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/{property_id}/calendar", response_model=StayCalendarResponse, response_model_by_alias=True)
def get_property_calendar(
    property_id: UUID,
    start_date: date = Query(..., alias="startDate"),
    end_date: date = Query(..., alias="endDate"),
    room_type_id: UUID | None = Query(None, alias="roomTypeId"),
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    property_record = ensure_property_access(current_user, repo, property_id)
    try:
        return service.get_calendar(property_record.id, start_date, end_date, room_type_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/{property_id}/blocks", response_model=StayRoomBlockListResponse, response_model_by_alias=True)
def list_property_blocks(
    property_id: UUID,
    room_type_id: UUID | None = Query(None, alias="roomTypeId"),
    start_date: date | None = Query(None, alias="startDate"),
    end_date: date | None = Query(None, alias="endDate"),
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    property_record = ensure_property_access(current_user, repo, property_id)
    try:
        return service.list_property_blocks(
            property_record.id,
            room_type_id=room_type_id,
            start_date=start_date,
            end_date=end_date,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{property_id}/blocks", response_model=StayRoomBlockResponse, response_model_by_alias=True, status_code=status.HTTP_201_CREATED)
def create_room_block(
    property_id: UUID,
    payload: StayRoomBlockCreate,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    property_record = ensure_property_access(current_user, repo, property_id)
    try:
        return service.create_room_block(property_record.id, current_user, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/{property_id}/blocks/{block_id}", response_model=StayRoomBlockResponse, response_model_by_alias=True)
def release_room_block(
    property_id: UUID,
    block_id: UUID,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    property_record = ensure_property_access(current_user, repo, property_id)
    try:
        return service.release_room_block(property_record.id, block_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/{property_id}/bookings", response_model=StayBookingListResponse, response_model_by_alias=True)
def list_property_bookings(
    property_id: UUID,
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    property_record = ensure_property_access(current_user, repo, property_id)
    try:
        return service.list_property_bookings(property_record.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


class StayBookingStatusPayload(BaseModel):
    status: StayBookingStatus


@router.patch("/{property_id}/bookings/{stay_booking_id}/status", response_model=StayBookingResponse, response_model_by_alias=True)
def update_property_booking_status(
    property_id: UUID,
    stay_booking_id: UUID,
    payload: StayBookingStatusPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    """Confirm / cancel a stay booking. Vendors only reach their own property; admins reach any."""
    from app.models.booking import Booking
    from app.models.bookingInquiry import BookingInquiry
    from app.models.enum import BookingStatus, InquiryStatus
    from app.models.stay import StayBooking
    from app.services.booking_inquiry_service import BookingInquiryService

    property_record = ensure_property_access(current_user, repo, property_id)
    stay_booking = (
        db.query(StayBooking)
        .filter(StayBooking.id == stay_booking_id, StayBooking.property_id == property_record.id)
        .first()
    )
    if stay_booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stay booking not found")

    new_status = payload.status
    inquiry = None
    inquiry_ref = (stay_booking.metadata_json or {}).get("inquiry_reference")
    if inquiry_ref:
        inquiry = db.query(BookingInquiry).filter(BookingInquiry.reference == inquiry_ref).first()
    if inquiry is None:
        inquiry = service._find_inquiry(stay_booking)
        if inquiry is not None and not inquiry_ref:
            inquiry_ref = inquiry.reference

    if new_status == StayBookingStatus.CANCELLED:
        if inquiry is not None:
            BookingInquiryService(db).transition_status(inquiry, InquiryStatus.CANCELLED)
            if stay_booking.status != StayBookingStatus.CANCELLED:
                stay_booking.status = StayBookingStatus.CANCELLED
                parent = db.query(Booking).filter(Booking.id == stay_booking.booking_id).first()
                if parent and parent.status != BookingStatus.CANCELLED:
                    parent.status = BookingStatus.CANCELLED
                db.commit()
        else:
            stay_booking.status = StayBookingStatus.CANCELLED
            parent = db.query(Booking).filter(Booking.id == stay_booking.booking_id).first()
            if parent:
                parent.status = BookingStatus.CANCELLED
            db.flush()
            room_type_ids = {room.room_type_id for room in (stay_booking.rooms or [])}
            if room_type_ids and stay_booking.check_in_date and stay_booking.check_out_date:
                StayInventoryService(db).refresh_calendar(
                    stay_booking.property_id,
                    room_type_ids,
                    stay_booking.check_in_date,
                    stay_booking.check_out_date - timedelta(days=1),
                )
            db.commit()
    elif new_status == StayBookingStatus.CONFIRMED and inquiry is not None:
        was_approved = inquiry.status in (InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING)
        BookingInquiryService(db).transition_status(inquiry, InquiryStatus.CONVERTED_TO_BOOKING)
        if stay_booking.status != StayBookingStatus.CONFIRMED:
            stay_booking.status = StayBookingStatus.CONFIRMED
            parent = db.query(Booking).filter(Booking.id == stay_booking.booking_id).first()
            if parent and parent.status != BookingStatus.CONFIRMED:
                parent.status = BookingStatus.CONFIRMED
            db.commit()

        if not was_approved:
            try:
                from app.services.inquiry_approval import notify_inquiry_approved
                notify_inquiry_approved(db, inquiry)
            except Exception as exc:
                logger.error(f"Failed to send confirmation email for {inquiry_ref}: {exc}")
    else:
        stay_booking.status = new_status
        parent = db.query(Booking).filter(Booking.id == stay_booking.booking_id).first()
        if parent:
            parent.status = BookingStatus.CONFIRMED if new_status == StayBookingStatus.CONFIRMED else BookingStatus.PENDING
        if inquiry is not None and inquiry.status not in (InquiryStatus.CONVERTED_TO_BOOKING, InquiryStatus.CANCELLED):
            inquiry.status = InquiryStatus.PENDING_CONTACT
        db.commit()

    db.refresh(stay_booking)
    return service.build_booking_response(stay_booking)


@router.patch("/{property_id}/bookings/{stay_booking_id}/dates", response_model=StayBookingResponse, response_model_by_alias=True)
def update_property_booking_dates(
    property_id: UUID,
    stay_booking_id: UUID,
    payload: StayBookingDatesUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_stay_vendor),
    repo: StayRepository = Depends(get_stay_repository),
    service: StayInventoryService = Depends(get_stay_inventory_service),
):
    """Change check-in / check-out of a booking (e.g. after negotiating with the guest)."""
    from app.models.stay import StayBooking

    property_record = ensure_property_access(current_user, repo, property_id)
    stay_booking = (
        db.query(StayBooking)
        .filter(StayBooking.id == stay_booking_id, StayBooking.property_id == property_record.id)
        .first()
    )
    if stay_booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stay booking not found")

    try:
        updated = service.reschedule_booking(
            stay_booking,
            payload.check_in_date,
            payload.check_out_date,
            actor=current_user,
            note=payload.note,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return service.build_booking_response(updated)
