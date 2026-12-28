from datetime import datetime
from typing import Optional, List, Dict, Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.logging import logger
from app.models.bookingInquiry import BookingInquiry
from app.models.notification import ClientNotification, NotificationType
from app.models.user import User
from app.repositories.notification_repo import NotificationRepository
from app.schemas.notification_schema import (
    CreateNotificationRequest,
    ClientNotificationResponse,
    ClientNotificationListResponse,
    BookingConfirmationPreviewResponse,
    BookingConfirmationCustomer,
    BookingConfirmationItem
)


class NotificationService:
    """Service class for handling client notification operations"""
    
    def __init__(self, db: Session):
        self.db = db
        self.repository = NotificationRepository(db)
    
    def create_booking_status_notification(
        self,
        inquiry: BookingInquiry,
        status: str
    ) -> Optional[ClientNotification]:
        """Create a notification for booking status changes"""
        
        logger.info(f"Processing notification creation for inquiry {inquiry.reference} with status '{status}'")
        
        # Determine notification type and content based on status
        if status == "converted_to_booking":
            notification_type = NotificationType.BOOKING_CONFIRMED
            title = "Booking request confirmed"
            message = f"Your booking request {inquiry.reference} has been confirmed. View your confirmation details."
            
        elif status == "cancelled":
            notification_type = NotificationType.BOOKING_CANCELLED
            title = "Booking request cancelled"
            message = f"Your booking request {inquiry.reference} was cancelled. Contact support if you need help."
            
        elif status == "quoted":
            notification_type = NotificationType.BOOKING_QUOTED
            title = "Quote ready"
            message = f"Your booking request {inquiry.reference} has a quote update."
            
        else:
            logger.info(f"No notification needed for status: {status}")
            return None
        
        logger.info(f"Determined notification type: {notification_type} for status: {status}")
        
        # Check for duplicates to avoid spam
        duplicate_exists = self.repository.check_duplicate_notification(inquiry.id, notification_type)
        logger.info(f"Duplicate check result for inquiry {inquiry.id} and type {notification_type}: {duplicate_exists}")
        
        if duplicate_exists:
            logger.info(f"Duplicate notification avoided for inquiry {inquiry.reference} with type {notification_type}")
            return None
        
        # Create payload with confirmation preview data
        payload = self._build_confirmation_payload(inquiry) if status == "converted_to_booking" else {}
        logger.info(f"Created payload for notification: {len(payload)} keys")
        
        # Resolve user_id if a registered user matches the inquiry email
        matched_user = self.db.query(User.id).filter(User.email == inquiry.email).first()
        resolved_user_id = matched_user.id if matched_user else None

        # Create notification request
        notification_request = CreateNotificationRequest(
            user_id=resolved_user_id,
            recipient_email=inquiry.email,
            type=notification_type,
            title=title,
            message=message,
            booking_inquiry_id=inquiry.id,
            reference=inquiry.reference,
            payload=payload
        )
        
        logger.info(f"Creating notification for inquiry {inquiry.reference}, type={notification_type}")
        
        try:
            notification = self.repository.create_notification(notification_request)
            logger.info(f"Successfully created {notification_type} notification id={notification.id} for inquiry {inquiry.reference}")
            return notification
            
        except Exception as e:
            logger.error(f"Failed to create notification for inquiry {inquiry.reference}: {str(e)}", exc_info=True)
            return None
    
    def list_my_notifications(
        self,
        current_user: User,
        limit: int = 20,
        offset: int = 0
    ) -> ClientNotificationListResponse:
        """List notifications for the current user"""
        
        logger.info(f"Listing notifications for user", extra={
            "user_id": str(current_user.id),
            "user_email": current_user.email,
            "limit": limit,
            "offset": offset
        })
        
        notifications, total_count, unread_count = self.repository.list_user_notifications(
            user=current_user,
            limit=limit,
            offset=offset
        )
        
        logger.info(f"Found {len(notifications)} notifications for user {current_user.email} (total: {total_count}, unread: {unread_count})")
        
        # Convert to response format
        notification_items = [
            self._convert_to_response(notification) for notification in notifications
        ]
        
        return ClientNotificationListResponse(
            items=notification_items,
            unreadCount=unread_count,  # Use the alias name
            total=total_count
        )
    
    def mark_notification_read(
        self,
        notification_id: UUID,
        current_user: User
    ) -> Optional[ClientNotificationResponse]:
        """Mark a notification as read"""
        
        notification = self.repository.mark_notification_read(notification_id, current_user)
        if notification:
            return self._convert_to_response(notification)
        return None
    
    def mark_all_notifications_read(self, current_user: User) -> int:
        """Mark all notifications as read for current user"""
        return self.repository.mark_all_notifications_read(current_user)
    
    def get_confirmation_preview(
        self,
        notification_id: UUID,
        current_user: User
    ) -> Optional[BookingConfirmationPreviewResponse]:
        """Get booking confirmation preview for a notification"""
        
        # Get notification and verify user access
        notification = self.repository.get_notification_for_user(notification_id, current_user)
        if not notification or not notification.booking_inquiry_id:
            return None
        
        # Get the booking inquiry
        from app.services.booking_inquiry_service import get_booking_inquiry_service
        inquiry_service = get_booking_inquiry_service(self.db)
        inquiry = inquiry_service.get_inquiry_by_id(notification.booking_inquiry_id)
        
        if not inquiry:
            return None
        
        return self._build_confirmation_preview(inquiry, notification)
    
    def _convert_to_response(self, notification: ClientNotification) -> ClientNotificationResponse:
        """Convert notification model to response format"""
        return ClientNotificationResponse(
            id=notification.id,
            type=notification.type.value,
            title=notification.title,
            message=notification.message,
            reference=notification.reference,
            bookingInquiryId=notification.booking_inquiry_id,
            isRead=notification.is_read,
            createdAt=notification.created_at,
            payload=notification.payload
        )
    
    def _build_confirmation_payload(self, inquiry: BookingInquiry) -> Dict[str, Any]:
        """Build confirmation preview payload for storage"""
        return {
            "subtotal": float(inquiry.subtotal),
            "total": float(inquiry.total),
            "currency": inquiry.currency.value,
            "travelers": inquiry.number_of_travelers,
            "customerName": f"{inquiry.first_name} {inquiry.last_name}",
            "customerEmail": inquiry.email
        }
    
    def _build_confirmation_preview(
        self,
        inquiry: BookingInquiry,
        notification: ClientNotification
    ) -> BookingConfirmationPreviewResponse:
        """Build full confirmation preview response"""
        
        # Customer information
        customer = BookingConfirmationCustomer(
            name=f"{inquiry.first_name} {inquiry.last_name}",
            email=inquiry.email,
            phone=inquiry.phone,
            nationality=inquiry.nationality
        )
        
        # Cart items
        items = []
        for cart_item in inquiry.cart_items:
            # Handle both dict and object formats
            item_data = cart_item if isinstance(cart_item, dict) else cart_item.__dict__
            
            # Safely extract listing_id and convert to UUID
            listing_id_raw = item_data.get("listing_id") or item_data.get("listingId")
            try:
                from uuid import UUID
                listing_id = UUID(str(listing_id_raw)) if listing_id_raw else UUID('00000000-0000-0000-0000-000000000000')
            except (ValueError, TypeError):
                logger.warning(f"Invalid listing_id in cart item: {listing_id_raw}")
                listing_id = UUID('00000000-0000-0000-0000-000000000000')
            
            # Safely extract travel date
            travel_date = item_data.get("travel_date") or item_data.get("travelDate")
            if isinstance(travel_date, datetime):
                travel_date = travel_date.isoformat()
            elif travel_date:
                travel_date = str(travel_date)
            
            raw_travelers = item_data.get("travel_count")
            if raw_travelers is None:
                raw_travelers = item_data.get("travelers")
            travelers_count = int(raw_travelers) if raw_travelers is not None else 1

            confirmation_item = BookingConfirmationItem(
                title=item_data.get("title", "Travel Service"),
                listingId=listing_id,
                type=item_data.get("type", "service"),
                travelDate=travel_date,
                travelers=travelers_count,
                price=float(item_data.get("price", 0)),
                currency=inquiry.currency.value
            )
            items.append(confirmation_item)
        
        # Support information (loaded from environment settings — never fake placeholder numbers)
        from app.config.settings import settings

        support_email = (
            getattr(settings, "SUPPORT_EMAIL", None)
            or getattr(settings, "INQUIRY_EMAIL", None)
            or getattr(settings, "EMAIL_FROM", None)
            or "info@trt.lk"
        )
        support_phone = (getattr(settings, "SUPPORT_PHONE", None) or "").strip()
        support = {"email": support_email}
        if support_phone:
            support["phone"] = support_phone

        has_stay = any(
            isinstance(ci, dict)
            and (ci.get("selectedRooms") or ci.get("selected_rooms") or str(ci.get("type") or "").lower() in ("stay", "hotel"))
            for ci in (inquiry.cart_items or [])
        )
        pm_val = str(getattr(inquiry.payment_method, "value", inquiry.payment_method) or "").lower()

        inquiry_status_val = str(getattr(inquiry.status, "value", inquiry.status) or "").lower()
        if notification.type == NotificationType.BOOKING_CANCELLED or inquiry_status_val == "cancelled":
            preview_status = "cancelled"
        elif notification.type == NotificationType.BOOKING_QUOTED or inquiry_status_val == "quoted":
            preview_status = "quoted"
        else:
            preview_status = "confirmed"

        if preview_status == "cancelled":
            next_steps = [
                "No further action is required from your side.",
                "If you paid online, any eligible refund will appear on your card within 5–10 business days.",
                f"Contact {support_email} with reference {inquiry.reference} if you need assistance.",
            ]
            important_notes = [
                "This booking has been cancelled and reserved inventory has been released.",
            ]
        elif has_stay:
            next_steps = [
                f"Present your booking reference ({inquiry.reference}) at the property reception upon check-in.",
                "Pay the balance at the property upon arrival."
                if pm_val == "pay_at_property"
                else "Your payment receipt has been sent to your email.",
                "Keep this reference handy if you need to modify or cancel in My Bookings.",
            ]
            important_notes = [
                "Standard hotel check-in/check-out times and cancellation rules apply.",
                "Bring a valid passport or national ID matching the booking name.",
            ]
        else:
            next_steps = [
                f"Keep your booking reference ({inquiry.reference}) ready for your operator/guide.",
                "Check your email for full voucher and pickup instructions.",
                f"Contact {support_email} if your schedule or guest count changes.",
            ]
            important_notes = [
                "Please be ready at your meeting or pickup point 15 minutes before the scheduled start time.",
                "Final operator contact details are shared ahead of your travel date.",
            ]

        return BookingConfirmationPreviewResponse(
            reference=inquiry.reference,
            status=preview_status,
            customer=customer,
            items=items,
            subtotal=float(inquiry.subtotal),
            total=float(inquiry.total),
            currency=inquiry.currency.value,
            specialRequests=inquiry.special_requests,
            confirmedAt=notification.created_at,
            updatedAt=inquiry.updated_at,
            support=support,
            nextSteps=next_steps,
            importantNotes=important_notes
        )


def get_notification_service(db: Session) -> NotificationService:
    """Factory function to get notification service instance"""
    return NotificationService(db)
