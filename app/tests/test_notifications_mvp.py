"""
Test client notifications MVP implementation
"""
import pytest
from datetime import datetime
from decimal import Decimal
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PGUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.models.booking import Booking
from app.models.bookingInquiry import BookingInquiry
from app.models.enum import InquiryStatus
from app.models.listing import Listing
from app.models.notification import ClientNotification, NotificationType
from app.models.stay import StayProperty
from app.models.user import User, UserRole
from app.payments.models import Payment, PaymentEvent
from app.services.booking_inquiry_service import get_booking_inquiry_service
from app.services.notification_service import get_notification_service


@compiles(PGUUID, "sqlite")
def _compile_uuid_sqlite(_t, _c, **_kw):
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_t, _c, **_kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
def _compile_array_sqlite(_t, _c, **_kw):
    return "JSON"


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        User.__table__,
        Listing.__table__,
        StayProperty.__table__,
        Booking.__table__,
        BookingInquiry.__table__,
        ClientNotification.__table__,
        Payment.__table__,
        PaymentEvent.__table__,
    ]
    for tbl in tables:
        tbl.create(bind=engine, checkfirst=True)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        for tbl in reversed(tables):
            tbl.drop(bind=engine, checkfirst=True)


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def test_user(db_session):
    """Create a test user"""
    user = User(
        email="test-tourist@example.com",
        full_name="Test Tourist",
        role=UserRole.TOURIST
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def test_booking_inquiry(db_session):
    """Create a test booking inquiry"""
    inquiry = BookingInquiry(
        reference="INQ-12345678",
        first_name="John",
        last_name="Doe",
        email="test-tourist@example.com",
        phone="+94771234567",
        nationality="Sri Lankan",
        number_of_travelers=2,
        subtotal=Decimal("100.00"),
        total=Decimal("100.00"),
        currency="USD",
        status=InquiryStatus.PENDING_CONTACT,
        cart_items=[
            {
                "listing_id": "test-listing-id",
                "title": "Test Tour Package",
                "type": "tour",
                "travel_date": "2024-06-01",
                "travel_count": 2,
                "price": 50.0,
                "base_currency": "USD"
            }
        ]
    )
    db_session.add(inquiry)
    db_session.commit()
    db_session.refresh(inquiry)
    return inquiry


class TestNotificationCreation:
    """Test notification creation when booking status changes"""
    
    def test_create_booking_confirmed_notification(self, db_session, test_booking_inquiry):
        """Test that converting inquiry to booking creates confirmation notification"""
        inquiry_service = get_booking_inquiry_service(db_session)
        notification_service = get_notification_service(db_session)
        
        # Update inquiry status to converted_to_booking
        updated_inquiry = inquiry_service.update_inquiry_status(
            test_booking_inquiry.id, 
            InquiryStatus.CONVERTED_TO_BOOKING
        )
        
        assert updated_inquiry is not None
        assert updated_inquiry.status == InquiryStatus.CONVERTED_TO_BOOKING
        
        # Check that notification was created
        notifications = db_session.query(ClientNotification).filter(
            ClientNotification.booking_inquiry_id == test_booking_inquiry.id
        ).all()
        
        assert len(notifications) == 1
        notification = notifications[0]
        assert notification.type == NotificationType.BOOKING_CONFIRMED
        assert notification.recipient_email == test_booking_inquiry.email.lower()
        assert notification.reference == test_booking_inquiry.reference
        assert notification.title == "Booking request confirmed"
        assert test_booking_inquiry.reference in notification.message

    def test_create_booking_cancelled_notification(self, db_session, test_booking_inquiry):
        """Test that cancelling inquiry creates cancellation notification"""
        inquiry_service = get_booking_inquiry_service(db_session)
        
        # Update inquiry status to cancelled
        updated_inquiry = inquiry_service.update_inquiry_status(
            test_booking_inquiry.id, 
            InquiryStatus.CANCELLED
        )
        
        assert updated_inquiry is not None
        assert updated_inquiry.status == InquiryStatus.CANCELLED
        
        # Check that notification was created
        notifications = db_session.query(ClientNotification).filter(
            ClientNotification.booking_inquiry_id == test_booking_inquiry.id
        ).all()
        
        assert len(notifications) == 1
        notification = notifications[0]
        assert notification.type == NotificationType.BOOKING_CANCELLED
        assert notification.recipient_email == test_booking_inquiry.email.lower()

    def test_prevent_duplicate_notifications(self, db_session, test_booking_inquiry):
        """Test that duplicate notifications are not created for same inquiry + type"""
        inquiry_service = get_booking_inquiry_service(db_session)
        
        # Update status twice
        inquiry_service.update_inquiry_status(test_booking_inquiry.id, InquiryStatus.CONVERTED_TO_BOOKING)
        inquiry_service.update_inquiry_status(test_booking_inquiry.id, InquiryStatus.CONVERTED_TO_BOOKING)
        
        # Should only have one notification
        notifications = db_session.query(ClientNotification).filter(
            ClientNotification.booking_inquiry_id == test_booking_inquiry.id,
            ClientNotification.type == NotificationType.BOOKING_CONFIRMED
        ).all()
        
        assert len(notifications) == 1


class TestNotificationAPI:
    """Test notification API endpoints"""
    
    def test_list_notifications_requires_auth(self, client):
        """Test that notification endpoint requires authentication"""
        response = client.get("/api/v1/notifications/")
        assert response.status_code == 401

    def test_mark_notification_read_requires_auth(self, client):
        """Test that mark read endpoint requires authentication"""
        response = client.patch("/api/v1/notifications/test-id/read")
        assert response.status_code == 401

    def test_confirmation_preview_requires_auth(self, client):
        """Test that confirmation preview endpoint requires authentication"""
        response = client.get("/api/v1/notifications/test-id/confirmation-preview")
        assert response.status_code == 401


class TestNotificationAccess:
    """Test notification access control"""
    
    def test_user_can_access_own_notifications_by_email(self, db_session, test_user, test_booking_inquiry):
        """Test that user can access notifications sent to their email"""
        notification_service = get_notification_service(db_session)
        
        # Create notification for the test inquiry (which has same email as test_user)
        inquiry_service = get_booking_inquiry_service(db_session)
        inquiry_service.update_inquiry_status(test_booking_inquiry.id, InquiryStatus.CONVERTED_TO_BOOKING)
        
        # User should be able to list their notifications
        response = notification_service.list_my_notifications(test_user, limit=20, offset=0)
        
        assert response.total >= 1
        assert response.unread_count >= 1
        assert len(response.items) >= 1
        
        # Check that the notification is accessible
        notification = response.items[0]
        assert notification.type == "booking_confirmed"

    def test_user_cannot_access_other_notifications(self, db_session):
        """Test that users cannot access notifications for other emails"""
        # Create a user with different email
        other_user = User(
            email="other-user@example.com",
            full_name="Other User", 
            role=UserRole.TOURIST
        )
        db_session.add(other_user)
        db_session.commit()
        db_session.refresh(other_user)
        
        notification_service = get_notification_service(db_session)
        
        # User with different email should not see any notifications
        response = notification_service.list_my_notifications(other_user, limit=20, offset=0)
        
        assert response.total == 0
        assert response.unread_count == 0
        assert len(response.items) == 0