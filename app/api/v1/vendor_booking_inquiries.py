import math
import logging
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_current_user
from app.models.user import User
from app.models.enum import UserRole
from app.models.listing import Listing
from app.models.stay import StayProperty
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import InquiryStatus
from app.services.booking_inquiry_service import BookingInquiryService

logger = logging.getLogger("app.vendor_booking_inquiries")

router = APIRouter()


class StatusUpdatePayload(BaseModel):
    status: str


def is_admin_user(user: User) -> bool:
    role_val = getattr(user.role, "value", user.role)
    return str(role_val).lower() in ("admin", "superadmin")


def require_approved_vendor_or_admin(current_user: User = Depends(get_current_user)) -> User:
    if is_admin_user(current_user):
        return current_user
    role_val = getattr(current_user.role, "value", current_user.role)
    if str(role_val or "").strip().upper() == UserRole.VENDOR.value:
        if (getattr(current_user, "vendor_status", None) or "").strip().lower() != "approved":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Vendor account must be approved.",
            )
        return current_user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Forbidden: Vendor or Admin role required.",
    )


def ensure_single_vendor_scope(db: Session, inq: BookingInquiry, current_user: User) -> None:
    """Block a single vendor from cancelling, marking no-show, or collecting on-site
    for a multi-vendor inquiry that contains items owned by another vendor (admins unrestricted).
    """
    if is_admin_user(current_user):
        return

    other_vendor_found = False
    for item in (inq.cart_items or []):
        if not isinstance(item, dict):
            continue
        raw_lid = item.get("listing_id") or item.get("listingId")
        if not raw_lid:
            continue
        try:
            lid = UUID(str(raw_lid))
        except (ValueError, TypeError):
            continue
        owner_id = None
        lst = db.query(Listing.vendor_id).filter(Listing.id == lid).first()
        if lst and lst[0]:
            owner_id = lst[0]
        else:
            prop = (
                db.query(StayProperty.vendor_id)
                .filter((StayProperty.id == lid) | (StayProperty.listing_id == lid))
                .first()
            )
            if prop and prop[0]:
                owner_id = prop[0]
        if owner_id is not None and owner_id != current_user.id:
            other_vendor_found = True
            break

    if other_vendor_found:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This multi-vendor booking contains items from other partners. "
                "Please contact Travel Ready Tours support to cancel, report no-show, or collect payment."
            ),
        )


@router.get("/", response_model=Dict[str, Any])
def list_vendor_booking_inquiries(
    status_filter: Optional[str] = Query(None, alias="status_filter"),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db)
):
    """
    Fetch booking inquiries filtered specifically for the currently logged-in vendor.
    Superadmins receive all booking inquiries across the system.
    """
    logger.info(f"Fetching vendor booking inquiries for user={current_user.id} role={current_user.role}")

    is_admin = is_admin_user(current_user)

    if not is_admin:
        # Collect all listing IDs and property IDs belonging to this vendor
        v_listings = db.query(Listing).filter(Listing.vendor_id == current_user.id).all()
        v_props = db.query(StayProperty).filter(StayProperty.vendor_id == current_user.id).all()

        vendor_target_ids = set(str(l.id) for l in v_listings)
        vendor_target_ids.update(str(p.id) for p in v_props)
        vendor_target_ids.update(str(p.listing_id) for p in v_props if p.listing_id)
    else:
        vendor_target_ids = None

    # Fetch all inquiries (or filter base in DB)
    query = db.query(BookingInquiry)
    
    if status_filter and status_filter.lower() != "all":
        # Map frontend status filter to valid DB InquiryStatus enum values
        db_status = status_filter.strip().lower()
        if db_status == "pending":
            query = query.filter(
                BookingInquiry.status.in_([InquiryStatus.PENDING_CONTACT, InquiryStatus.CONTACTED])
            )
        elif db_status == "confirmed":
            query = query.filter(BookingInquiry.status == InquiryStatus.QUOTED)
        elif db_status == "completed":
            query = query.filter(BookingInquiry.status == InquiryStatus.CONVERTED_TO_BOOKING)
        elif db_status == "cancelled":
            query = query.filter(BookingInquiry.status == InquiryStatus.CANCELLED)
        else:
            try:
                parsed_status = InquiryStatus(db_status)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid status filter '{status_filter}'.",
                )
            query = query.filter(BookingInquiry.status == parsed_status)

    all_inquiries = query.order_by(BookingInquiry.created_at.desc()).all()

    filtered_items = []
    status_counts = {
        "pending_contact": 0,
        "contacted": 0,
        "quoted": 0,
        "converted_to_booking": 0,
        "cancelled": 0
    }

    payment_status_by_inquiry = BookingInquiryService(db).latest_payment_statuses([inq.id for inq in all_inquiries])

    for inq in all_inquiries:
        # Vendors should never see abandoned/unpaid online checkouts (Admin can still inspect them).
        if not is_admin and BookingInquiryService.is_unpaid_online_checkout(inq, payment_status_by_inquiry.get(inq.id)):
            continue

        cart_items = inq.cart_items or []
        
        if not is_admin and vendor_target_ids is not None:
            # Filter cart items to only those belonging to this vendor
            matching_items = []
            for item in cart_items:
                lid = item.get("listing_id") or item.get("listingId")
                if lid and str(lid) in vendor_target_ids:
                    matching_items.append(item)
            
            if not matching_items:
                continue
            visible_cart_items = matching_items
        else:
            visible_cart_items = cart_items

        # Apply text search filter if provided
        if search:
            s = search.lower()
            customer_name = f"{inq.first_name} {inq.last_name}".lower()
            ref = (inq.reference or "").lower()
            titles = " ".join(item.get("title", "").lower() for item in visible_cart_items)
            if s not in customer_name and s not in ref and s not in titles:
                continue

        # Count status
        st_val = getattr(inq.status, "value", str(inq.status)).lower()
        if st_val in status_counts:
            status_counts[st_val] += 1

        formatted_items = []
        for item in visible_cart_items:
            tdate_raw = item.get("travel_date_raw") or item.get("travelDateRaw")
            tdate = item.get("travel_date") or item.get("travelDate")
            tdate_end = item.get("travel_date_end") or item.get("travelDateEnd")

            display_date = tdate_raw
            if not display_date:
                if tdate and tdate_end:
                    display_date = f"{str(tdate)[:10]} to {str(tdate_end)[:10]}"
                else:
                    display_date = tdate

            formatted_items.append({
                "listingId": str(item.get("listing_id") or item.get("listingId") or ""),
                "title": item.get("title") or "Service Listing",
                "travelDate": display_date,
                "travelDateEnd": str(tdate_end) if tdate_end else None,
                "travelDateRaw": display_date,
                "travelCount": item.get("travel_count") or item.get("travelCount") or 1,
                "price": float(item.get("price") or 0.0),
                "baseCurrency": item.get("base_currency") or item.get("baseCurrency") or "USD",
                "selectedRooms": item.get("selected_rooms") or item.get("selectedRooms"),
                "variantId": str(item.get("variant_id") or item.get("variantId")) if (item.get("variant_id") or item.get("variantId")) else None,
                "variantName": item.get("variant_name") or item.get("variantName"),
                "bookingUnit": item.get("booking_unit") or item.get("bookingUnit"),
                "selectedTimeSlot": item.get("selected_time_slot") or item.get("selectedTimeSlot") or item.get("time_slot"),
                "selectedAddOns": item.get("selected_add_ons") or item.get("selectedAddOns"),
                "adultCount": item.get("adult_count") if item.get("adult_count") is not None else item.get("adultCount"),
                "childCount": item.get("child_count") if item.get("child_count") is not None else item.get("childCount"),
                "ratePlan": item.get("rate_plan") or item.get("ratePlan"),
                "jeepCount": item.get("jeep_count") if item.get("jeep_count") is not None else item.get("jeepCount"),
                "dateChange": item.get("date_change") or item.get("dateChange"),
            })

        # Compute vendor-scoped subtotal/total for multi-vendor carts
        if not is_admin and len(visible_cart_items) < len(cart_items):
            from decimal import Decimal
            from app.services import vendor_finance_service as _vfs

            v_subtotal = sum(
                (_vfs._compute_cart_item_line_total(ci) for ci in visible_cart_items if isinstance(ci, dict)),
                Decimal("0"),
            )
            v_subtotal = _vfs._money(v_subtotal)
            v_total = _vfs._money(v_subtotal * Decimal("1.12"))
            subtotal_val = float(v_subtotal)
            total_val = float(v_total)
        else:
            subtotal_val = float(inq.subtotal or 0.0)
            total_val = float(inq.total or 0.0)

        currency_str = str(getattr(inq.currency, "value", inq.currency) or "USD")
        pm_val = getattr(inq.payment_method, "value", inq.payment_method)

        filtered_items.append({
            "id": str(inq.id),
            "reference": inq.reference or f"INQ-{str(inq.id)[:8]}",
            "status": st_val,
            "firstName": inq.first_name,
            "lastName": inq.last_name,
            "email": inq.email,
            "phone": inq.phone or "",
            "nationality": inq.nationality or "",
            "emergencyContact": inq.emergency_contact,
            "numberOfTravelers": inq.number_of_travelers or 1,
            "specialRequests": inq.special_requests,
            "cartItems": formatted_items,
            "subtotal": subtotal_val,
            "total": total_val,
            "currency": currency_str,
            "paymentMethod": pm_val,
            "paymentStatus": payment_status_by_inquiry.get(inq.id),
            "createdAt": inq.created_at.isoformat() if inq.created_at else "",
            "updatedAt": inq.updated_at.isoformat() if inq.updated_at else ""
        })

    total_count = len(filtered_items)
    total_pages = max(1, math.ceil(total_count / per_page))
    start_idx = (page - 1) * per_page
    end_idx = start_idx + per_page
    paged_items = filtered_items[start_idx:end_idx]

    return {
        "items": paged_items,
        "total": total_count,
        "page": page,
        "perPage": per_page,
        "totalPages": total_pages,
        "statusCounts": status_counts
    }


def ensure_can_manage_inquiry(db: Session, inq: BookingInquiry, current_user: User) -> None:
    """Admins can manage any inquiry; vendors only inquiries that contain their own listings."""
    if is_admin_user(current_user):
        return
    v_listings = db.query(Listing).filter(Listing.vendor_id == current_user.id).all()
    v_props = db.query(StayProperty).filter(StayProperty.vendor_id == current_user.id).all()
    owned_ids = set(str(l.id) for l in v_listings)
    owned_ids.update(str(p.id) for p in v_props)
    owned_ids.update(str(p.listing_id) for p in v_props if p.listing_id)

    owns_inquiry = any(
        str(item.get("listing_id") or item.get("listingId") or "") in owned_ids
        for item in (inq.cart_items or [])
    )
    if not owns_inquiry:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only update bookings for your own listings",
        )


@router.patch("/{inquiry_id}/status", response_model=Dict[str, Any])
def update_vendor_inquiry_status(
    inquiry_id: UUID,
    payload: StatusUpdatePayload,
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db)
):
    """Update a booking inquiry status as vendor, provision stay booking unit, and dispatch client confirmation email"""
    from app.services.booking_inquiry_service import BookingInquiryService
    from app.services.inquiry_approval import notify_inquiry_approved

    inq = db.query(BookingInquiry).filter(BookingInquiry.id == inquiry_id).first()
    if not inq:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking inquiry not found")

    ensure_can_manage_inquiry(db, inq, current_user)

    raw_status = payload.status.lower()
    status_map = {
        "pending": "pending_contact",
        "pending_contact": "pending_contact",
        "contacted": "contacted",
        "quoted": "quoted",
        "confirmed": "quoted",
        "completed": "converted_to_booking",
        "converted_to_booking": "converted_to_booking",
        "cancelled": "cancelled",
        "rejected": "cancelled",
    }
    new_status = status_map.get(raw_status, raw_status)
    try:
        target = InquiryStatus(new_status)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown status '{payload.status}'")

    if target == InquiryStatus.CANCELLED:
        ensure_single_vendor_scope(db, inq, current_user)

    service = BookingInquiryService(db)
    was_approved = inq.status in (InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING)
    was_cancelled = inq.status == InquiryStatus.CANCELLED
    # One shared path: validates the move, provisions or releases bookings, notifies the guest in-app (FEAT-1, NOTIF-1).
    service.transition_status(inq, target)
    db.refresh(inq)

    st_val = getattr(inq.status, "value", str(inq.status)).lower()

    # The first time a request is approved, email the guest in the background so PATCH /status returns fast.
    if target in (InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING) and not was_approved:
        from app.services.inquiry_approval import notify_inquiry_approved_async
        notify_inquiry_approved_async(inq.id)
    elif target == InquiryStatus.CANCELLED and not was_cancelled:
        from app.services.ota_lifecycle_service import dispatch_booking_cancelled_emails
        dispatch_booking_cancelled_emails(db, inq, cancelled_by="partner")

    latest_pay_status = service._latest_payment_status(inq.id)

    return {
        "id": str(inq.id),
        "reference": inq.reference,
        "status": st_val,
        "paymentStatus": latest_pay_status,
        "firstName": inq.first_name,
        "lastName": inq.last_name,
        "email": inq.email,
        "phone": inq.phone,
        "updatedAt": inq.updated_at.isoformat() if inq.updated_at else ""
    }


@router.post("/{inquiry_id}/payment-link", response_model=Dict[str, Any])
def send_inquiry_payment_link(
    inquiry_id: UUID,
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
):
    """Email the guest a fresh pay link for an approved booking request (Stays, Safaris, Tours, or Experiences)."""
    from app.integrations.email_provider import email_provider
    from app.payments.offers import build_inquiry_offer
    from app.services.booking_inquiry_service import BookingInquiryService

    inq = db.query(BookingInquiry).filter(BookingInquiry.id == inquiry_id).first()
    if not inq:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking inquiry not found")
    ensure_can_manage_inquiry(db, inq, current_user)

    offer = build_inquiry_offer(db, inq, require_stay=False)
    if offer is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No payment link can be sent: the request must be approved, not yet paid, verifiable in price, and online payments must be enabled.",
        )
    detailed = BookingInquiryService(db).get_inquiry_by_id(inq.id)
    sent = bool(email_provider.send_stay_payment_request(detailed, offer)) if detailed is not None else False
    return {
        "sent": sent,
        "paymentUrl": offer.url,
        "expiresAt": offer.expires_at.isoformat(),
        "message": "Payment link emailed to the guest." if sent else "The email could not be sent. Copy the link and send it to the guest yourself.",
    }


class InternalNotesBody(BaseModel):
    notes: str = ""


def _notes_response(inq: BookingInquiry) -> Dict[str, Any]:
    return {
        "id": str(inq.id),
        "notes": inq.internal_notes or "",
        "updatedAt": inq.updated_at.isoformat() if inq.updated_at else "",
    }


@router.get("/{inquiry_id}/internal-notes", response_model=Dict[str, Any])
def get_internal_notes(
    inquiry_id: UUID,
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
):
    """UI-11: staff-only notes on a request (admins, or the vendor who owns it)."""
    inq = db.query(BookingInquiry).filter(BookingInquiry.id == inquiry_id).first()
    if not inq:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking inquiry not found")
    ensure_can_manage_inquiry(db, inq, current_user)
    return _notes_response(inq)


@router.put("/{inquiry_id}/internal-notes", response_model=Dict[str, Any])
def save_internal_notes(
    inquiry_id: UUID,
    body: InternalNotesBody,
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
):
    inq = db.query(BookingInquiry).filter(BookingInquiry.id == inquiry_id).first()
    if not inq:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking inquiry not found")
    ensure_can_manage_inquiry(db, inq, current_user)
    if len(body.notes) > 5000:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Notes are limited to 5,000 characters")
    inq.internal_notes = body.notes.strip() or None
    db.commit()
    db.refresh(inq)
    return _notes_response(inq)


@router.post("/{inquiry_id}/collect-onsite", response_model=Dict[str, Any])
def collect_onsite_payment(
    inquiry_id: UUID,
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
):
    """Mark a confirmed Pay-at-Property booking as Paid On Site and record -15% commission on the vendor ledger."""
    from app.services import vendor_finance_service

    inq = db.query(BookingInquiry).filter(BookingInquiry.id == inquiry_id).first()
    if not inq:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking inquiry not found")
    ensure_can_manage_inquiry(db, inq, current_user)
    ensure_single_vendor_scope(db, inq, current_user)

    entries = vendor_finance_service.record_onsite_collection(db, inq)
    return {
        "id": str(inq.id),
        "reference": inq.reference,
        "paymentStatus": "paid",
        "commissionEntriesRecorded": len(entries),
        "commissionAmount": float(sum(abs(e.amount) for e in entries)),
        "currency": str(getattr(inq.currency, "value", inq.currency) or "USD").upper(),
    }


@router.post("/{inquiry_id}/no-show", response_model=Dict[str, Any])
def mark_booking_no_show(
    inquiry_id: UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_approved_vendor_or_admin),
    db: Session = Depends(get_db),
):
    """Mark a confirmed Pay-at-Property booking as Guest No-Show (Booking.com-standard guards).

    - Only allowed for confirmed Pay-at-Property bookings not yet marked paid / commission-billed.
    - Reporting window: opens on check-in / service start date (Sri Lanka local date) and closes
      48 hours after check-out / service end date.
    - Records an audit trail in internal_notes, cancels the booking & releases inventory, and
      immediately emails the guest to verify they did not arrive (catching fraudulent reports).
    """
    from app.integrations.email_provider import email_provider
    from app.models.booking import Booking
    from app.models.enum import PaymentTransactionStatus
    from app.services import vendor_finance_service

    inq = db.query(BookingInquiry).filter(BookingInquiry.id == inquiry_id).first()
    if not inq:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking inquiry not found")
    ensure_can_manage_inquiry(db, inq, current_user)
    ensure_single_vendor_scope(db, inq, current_user)

    pm_val = str(getattr(inq.payment_method, "value", inq.payment_method) or "").lower()
    if pm_val == "online":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Online paid bookings cannot be marked as unpaid no-show. Use Cancel instead.",
        )

    if inq.status == InquiryStatus.CANCELLED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking is already cancelled.",
        )

    if inq.status not in (InquiryStatus.QUOTED, InquiryStatus.CONVERTED_TO_BOOKING):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only confirmed Pay-at-Property bookings can be marked as No-Show.",
        )

    # Block if commission was already recorded or linked booking is already marked paid.
    already_paid = vendor_finance_service.has_onsite_commission_billed(db, inq.id)
    if not already_paid and getattr(inq, "booking_id", None):
        linked_booking = db.get(Booking, inq.booking_id)
        if linked_booking is not None and linked_booking.payment_status == PaymentTransactionStatus.SUCCEEDED:
            already_paid = True
    if already_paid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking has already been marked paid or commission-billed. Contact support if an adjustment is needed.",
        )

    now_utc = datetime.now(timezone.utc)
    today_sl = (now_utc + vendor_finance_service.SRI_LANKA_UTC_OFFSET).date()
    start_date, end_date, deadline_utc = vendor_finance_service.get_no_show_window(db, inq)

    if start_date is not None and today_sl < start_date:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"No-Show can only be reported starting on the check-in / service date "
                f"({start_date.isoformat()}). Use Cancel/Reject if cancelling beforehand."
            ),
        )

    if deadline_utc is not None and now_utc > deadline_utc and not is_admin_user(current_user):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"The 48-hour post-checkout No-Show reporting window closed on "
                f"{deadline_utc.strftime('%Y-%m-%d %H:%M UTC')}. Contact Travel Ready Tours support to dispute this booking."
            ),
        )

    # Append audit trail entry before cancelling.
    actor_label = current_user.email or str(current_user.id)
    audit_line = f"[NO-SHOW reported by {actor_label} on {now_utc.strftime('%Y-%m-%d %H:%M UTC')}]"
    existing_notes = (inq.internal_notes or "").strip()
    inq.internal_notes = f"{existing_notes}\n{audit_line}".strip() if existing_notes else audit_line

    service = BookingInquiryService(db)
    service.transition_status(inq, InquiryStatus.CANCELLED)
    db.refresh(inq)

    # Queue non-blocking guest verification email so a real guest can flag false no-show claims.
    guest_email = (inq.email or "").strip()
    if guest_email:
        guest_name = f"{inq.first_name or ''} {inq.last_name or ''}".strip() or "Valued Guest"
        cart_items = inq.cart_items or []
        first_title = next(
            (str(item.get("title")).strip() for item in cart_items if isinstance(item, dict) and item.get("title")),
            "your reservation",
        )
        if start_date and end_date and end_date != start_date:
            service_dates = f"{start_date.isoformat()} to {end_date.isoformat()}"
        elif start_date:
            service_dates = start_date.isoformat()
        else:
            service_dates = "Scheduled booking dates"
        currency_code = str(getattr(inq.currency, "value", inq.currency) or "LKR").upper()
        total_display = f"{currency_code} {float(inq.total or 0):,.2f}"
        background_tasks.add_task(
            email_provider.send_guest_no_show_alert,
            guest_email=guest_email,
            guest_name=guest_name,
            booking_reference=inq.reference,
            listing_title=first_title,
            service_dates=service_dates,
            total_display=total_display,
        )

    return {
        "id": str(inq.id),
        "reference": inq.reference,
        "status": getattr(inq.status, "value", str(inq.status)).lower(),
        "guestNotified": bool(guest_email),
        "message": "Booking marked as No-Show (0% commission charged). A verification email has been sent to the guest.",
    }
