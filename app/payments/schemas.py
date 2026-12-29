from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class CheckoutBody(BaseModel):
    target_type: Literal["transport_booking", "booking_inquiry"]
    target_id: UUID
    # Guests prove ownership with the reference and email they booked with.
    booking_reference: Optional[str] = None
    customer_email: Optional[str] = None
    # What the customer was shown; the server rejects the checkout if its own price differs.
    expected_amount: Optional[Decimal] = None


class CheckoutResponse(BaseModel):
    payment_id: UUID
    order_id: str
    url: str
    method: str
    fields: Dict[str, str]
    amount: Decimal
    currency: str


class PayLinkRoom(BaseModel):
    name: str
    qty: int


class PayLinkLine(BaseModel):
    title: str
    start: str
    end: Optional[str] = None
    nights: int
    rooms: List[PayLinkRoom] = []
    travelers: int
    total: Decimal


class PayLinkSummary(BaseModel):
    """What the emailed pay page shows. `state` says whether the stay can be paid for right now."""

    reference: str
    customer_name: str
    customer_email: str
    state: Literal["ready", "paid", "held", "cancelled", "not_approved", "unavailable"]
    message: Optional[str] = None
    amount: Optional[Decimal] = None
    currency: Optional[str] = None
    subtotal: Optional[Decimal] = None
    taxes: Optional[Decimal] = None
    lines: List[PayLinkLine] = []


class PaymentStatusResponse(BaseModel):
    payment_id: UUID
    order_id: str
    status: str
    amount: Decimal
    currency: str
    # Hold on Card: "hold" payments are reserved first and charged on confirmation.
    payment_mode: str = "charge"
    hold_expires_at: Optional[datetime] = None
    void_reason: Optional[str] = None
    refunded_amount: Optional[Decimal] = None
    refund_reason: Optional[str] = None


class HoldReleaseResult(BaseModel):
    released: int
    references: List[str] = []
    auto_billed_onsite: int = 0
    auto_billed_references: List[str] = []


class AdminPaymentEventItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    provider: str
    signature_valid: bool
    status_code: Optional[str] = None
    raw_payload: Dict[str, object] = {}
    received_at: datetime


class AdminPaymentItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    target_type: str
    target_id: UUID
    provider: str
    order_id: str
    amount: Decimal
    currency: str
    status: str
    payment_mode: str = "charge"
    provider_payment_id: Optional[str] = None
    hold_expires_at: Optional[datetime] = None
    authorized_at: Optional[datetime] = None
    captured_at: Optional[datetime] = None
    voided_at: Optional[datetime] = None
    void_reason: Optional[str] = None
    refunded_amount: Optional[Decimal] = None
    refunded_at: Optional[datetime] = None
    refund_reason: Optional[str] = None
    booking_reference: Optional[str] = None
    customer_email: Optional[str] = None
    customer_name: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class AdminPaymentDetail(AdminPaymentItem):
    events: List[AdminPaymentEventItem] = []


class AdminPaymentList(BaseModel):
    items: List[AdminPaymentItem]
    total: int
    page: int
    page_size: int


class AdminPaymentCurrencyTotal(BaseModel):
    currency: str
    total: Decimal
    count: int


class AdminPaymentSummary(BaseModel):
    """Money received (net of partial refunds), refunded, held, and chargedback per currency."""

    received: List[AdminPaymentCurrencyTotal]
    refunded: List[AdminPaymentCurrencyTotal] = []
    held: List[AdminPaymentCurrencyTotal] = []
    chargedback: List[AdminPaymentCurrencyTotal] = []


class AdminRefundPaymentBody(BaseModel):
    amount: Optional[Decimal] = None
    reason: str = "Admin refund"


class AdminVoidPaymentBody(BaseModel):
    reason: str = "Admin voided card hold"


class AdminPaymentSyncResult(BaseModel):
    payment: AdminPaymentDetail
    provider_found: bool
    provider_status: Optional[str] = None
    changed: bool = False
    message: str = ""
