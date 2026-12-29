from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, Mapping, Optional

from app.payments.constants import PaymentStatus


class PaymentProviderError(Exception):
    """Raised for configuration or input problems; messages never contain secrets."""


@dataclass(frozen=True)
class CheckoutCustomer:
    first_name: str
    last_name: str
    email: str
    phone: str
    address: str = ""
    city: str = ""
    country: str = "Sri Lanka"


@dataclass(frozen=True)
class CheckoutRequest:
    """Everything a provider needs to start a checkout; built server-side."""

    order_id: str
    amount: Decimal
    currency: str
    description: str
    customer: CheckoutCustomer
    internal_reference: str = ""
    internal_payment_id: str = ""
    return_url: Optional[str] = None
    cancel_url: Optional[str] = None


@dataclass(frozen=True)
class CheckoutInstructions:
    url: str
    method: str  # "POST" form auto-submit, or "GET" redirect
    fields: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NormalizedPaymentEvent:
    provider: str
    signature_valid: bool
    order_id: Optional[str]
    provider_payment_id: Optional[str]
    amount: Optional[Decimal]
    currency: Optional[str]
    status: Optional[PaymentStatus]
    status_code: Optional[str]
    raw: Dict[str, Any]
    # Present when the notification is for a Hold on Card authorisation.
    authorization_token: Optional[str] = None


@dataclass(frozen=True)
class CaptureResult:
    provider_payment_id: Optional[str]
    message: str = ""


@dataclass(frozen=True)
class ProviderPaymentLookup:
    """Result of querying the payment gateway directly for an order's authoritative status."""

    found: bool
    order_id: str
    provider_payment_id: Optional[str] = None
    status: Optional[PaymentStatus] = None
    status_code: Optional[str] = None
    amount: Optional[Decimal] = None
    currency: Optional[str] = None
    authorization_token: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


class PaymentProvider(ABC):
    name: str
    # True when the provider can authorise a card now and capture it later.
    supports_hold: bool = False

    @abstractmethod
    def create_checkout(self, request: CheckoutRequest) -> CheckoutInstructions:
        ...

    @abstractmethod
    def parse_and_verify_webhook(
        self, raw_body: bytes, headers: Mapping[str, str]
    ) -> NormalizedPaymentEvent:
        ...

    def create_authorization(self, request: CheckoutRequest) -> CheckoutInstructions:
        """Start a card hold (authorise, do not charge)."""
        raise NotImplementedError("This provider cannot hold cards")

    def capture(self, authorization_token: str, amount: Decimal, note: str = "", order_id: str = "") -> CaptureResult:
        """Take the money from a card hold. `amount` may be less than the held amount."""
        raise NotImplementedError("This provider cannot hold cards")

    def void(self, authorization_token: str, reason: str = "") -> None:
        """Release a card hold without charging the customer."""
        raise NotImplementedError("This provider cannot hold cards")

    def refund(self, provider_payment_id: str, amount: Decimal, reason: str = ""):
        raise NotImplementedError("Refunds are not implemented for this provider yet")

    def search_payment(self, order_id: str) -> ProviderPaymentLookup:
        """Query the gateway directly for a payment's status (used for webhook reconciliation)."""
        raise NotImplementedError("Payment reconciliation lookup is not implemented for this provider")

