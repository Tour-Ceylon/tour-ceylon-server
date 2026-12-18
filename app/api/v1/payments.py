from typing import Optional, Dict, Any, List
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, status, Header, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_role, get_current_user
from app.models.user import User
from app.models.enum import UserRole
from app.services.payment_service import PaymentService

router = APIRouter()


class RefundRequest(BaseModel):
    booking_id: UUID
    amount: Optional[float] = None
    reason: Optional[str] = None


class TransactionResponse(BaseModel):
    id: UUID
    booking_id: UUID
    provider: str
    amount: float
    currency: str
    status: str
    external_reference: Optional[str] = None

    class Config:
        from_attributes = True


@router.post("/webhook/{provider}")
def handle_payment_webhook(
    provider: str,
):
    """
    Legacy unsigned webhook endpoint disabled for security.
    Live PayHere webhooks are verified at POST /api/v1/payments/payhere/notify.
    """
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Legacy webhook endpoint disabled. Use /api/v1/payments/payhere/notify.",
    )


@router.post("/refund")
def process_booking_refund(
    refund_data: RefundRequest,
    current_user: User = Depends(require_role([UserRole.ADMIN])),
    db: Session = Depends(get_db),
):
    """
    Admin-only endpoint to process booking refunds and record immutable ledger rows (SRV-PAY-02).
    """
    service = PaymentService(db)
    tx = service.process_refund(
        booking_id=refund_data.booking_id,
        amount=refund_data.amount,
        reason=refund_data.reason,
        admin_user_id=current_user.id,
    )
    return {
        "status": "refunded",
        "booking_id": refund_data.booking_id,
        "transaction_id": tx.id,
        "amount": tx.amount,
    }


@router.get("/transactions/{booking_id}", response_model=List[TransactionResponse])
def get_booking_transactions(
    booking_id: UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    View immutable payment transaction history for a booking (Admin or Booking Owner).
    """
    from app.models.booking import Booking

    booking = db.get(Booking, booking_id)
    if booking is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found",
        )
    role_str = str(current_user.role.value if hasattr(current_user.role, "value") else current_user.role).upper()
    if role_str != UserRole.ADMIN.value and booking.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to view transactions for this booking",
        )
    service = PaymentService(db)
    return service.get_booking_transactions(booking_id)
