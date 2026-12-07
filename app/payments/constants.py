from enum import Enum


class PaymentStatus(str, Enum):
    INITIATED = "initiated"
    PENDING = "pending"
    # Hold on Card: the card is authorised (money reserved, not taken).
    AUTHORIZED = "authorized"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    CHARGEDBACK = "chargedback"
    # A hold that was released without charging the customer.
    VOIDED = "voided"
    # A captured payment refunded in full (e.g. cancelled >= 24h before start) or 50% (< 24h).
    REFUNDED = "refunded"
    PARTIALLY_REFUNDED = "partially_refunded"


# Statuses a payment never leaves (apart from SUCCEEDED -> CHARGEDBACK | REFUNDED | PARTIALLY_REFUNDED).
FINAL_STATUSES = frozenset(
    {
        PaymentStatus.SUCCEEDED,
        PaymentStatus.FAILED,
        PaymentStatus.CANCELLED,
        PaymentStatus.CHARGEDBACK,
        PaymentStatus.VOIDED,
        PaymentStatus.REFUNDED,
        PaymentStatus.PARTIALLY_REFUNDED,
    }
)


class PaymentMode(str, Enum):
    """How a checkout takes the money."""

    CHARGE = "charge"  # charged immediately
    HOLD = "hold"  # authorised first, captured when the vendor/team confirms


class VoidReason(str, Enum):
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class TargetType(str, Enum):
    TRANSPORT_BOOKING = "transport_booking"
    BOOKING_INQUIRY = "booking_inquiry"
    VENDOR_SETTLEMENT = "vendor_settlement"
