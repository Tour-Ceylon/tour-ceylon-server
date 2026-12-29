import base64
import hashlib
import hmac
import logging
import threading
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from app.config.settings import settings
from app.payments.base import (
    CaptureResult,
    CheckoutInstructions,
    CheckoutRequest,
    NormalizedPaymentEvent,
    PaymentProvider,
    PaymentProviderError,
    ProviderPaymentLookup,
)
from app.payments.constants import PaymentStatus

logger = logging.getLogger("app.payments")

SANDBOX_URL = "https://sandbox.payhere.lk/pay/checkout"
LIVE_URL = "https://www.payhere.lk/pay/checkout"
SANDBOX_AUTHORIZE_URL = "https://sandbox.payhere.lk/pay/authorize"
LIVE_AUTHORIZE_URL = "https://www.payhere.lk/pay/authorize"
SANDBOX_API = "https://sandbox.payhere.lk/merchant/v1"
LIVE_API = "https://www.payhere.lk/merchant/v1"
SUPPORTED_CURRENCIES = frozenset({"LKR", "USD", "GBP", "EUR", "AUD"})
API_TIMEOUT_SECONDS = 45.0

STATUS_CODE_MAP = {
    "3": PaymentStatus.AUTHORIZED,
    "2": PaymentStatus.SUCCEEDED,
    "0": PaymentStatus.PENDING,
    "-1": PaymentStatus.CANCELLED,
    "-2": PaymentStatus.FAILED,
    "-3": PaymentStatus.CHARGEDBACK,
}

# OAuth tokens live about ten minutes; one is shared by every request in this process.
_token_lock = threading.Lock()
_token_cache: Dict[str, Any] = {"token": None, "expires_at": 0.0, "key": None}


def _md5_upper(value: str) -> str:
    return hashlib.md5(value.encode("utf-8")).hexdigest().upper()


def format_amount(amount: Decimal) -> str:
    """PayHere needs exactly two decimals and no thousands separator."""
    return f"{Decimal(amount).quantize(Decimal('0.01')):f}"


def _sanitize_phone(phone: Optional[str]) -> str:
    """Clean phone formatting for PayHere (remove spaces/dashes and redundant leading 0 after +94)."""
    raw = (phone or "").strip()
    if not raw:
        return "0770000000"
    cleaned = "".join(ch for ch in raw if ch.isdigit() or ch == "+")
    if cleaned.startswith("+940") and len(cleaned) >= 12:
        cleaned = "+94" + cleaned[4:]
    return cleaned or "0770000000"


def _append_query_params(url: str, extra: Dict[str, str]) -> str:
    """Safely append query params to a return/cancel URL without overwriting existing params."""
    clean = (url or "").strip()
    if not clean:
        return clean
    parsed = urlparse(clean)
    existing = dict(parse_qsl(parsed.query, keep_blank_values=True))
    for k, v in extra.items():
        if v and k not in existing:
            existing[k] = v
    return urlunparse(parsed._replace(query=urlencode(existing)))


class PayHereProvider(PaymentProvider):
    name = "payhere"

    def __init__(
        self,
        merchant_id: str,
        merchant_secret: str,
        mode: str = "sandbox",
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
    ):
        merchant_id = (merchant_id or "").strip()
        merchant_secret = (merchant_secret or "").strip()
        mode = (mode or "sandbox").strip().lower()
        if not merchant_id or not merchant_secret:
            raise PaymentProviderError("PayHere merchant id and secret are required")
        if mode not in ("sandbox", "live"):
            raise PaymentProviderError("PAYHERE_MODE must be 'sandbox' or 'live'")
        self._merchant_id = merchant_id
        self._secret_md5 = _md5_upper(merchant_secret)
        self._mode = mode
        self._app_id = (app_id or "").strip()
        self._app_secret = (app_secret or "").strip()

    def __repr__(self) -> str:  # never expose the secret
        return f"PayHereProvider(merchant_id={self._merchant_id!r}, mode={self._mode!r})"

    @property
    def supports_hold(self) -> bool:  # type: ignore[override]
        # Holds are captured and voided through the Merchant API, which needs the app credentials.
        return bool(self._app_id and self._app_secret)

    @property
    def checkout_url(self) -> str:
        return SANDBOX_URL if self._mode == "sandbox" else LIVE_URL

    @property
    def authorize_url(self) -> str:
        return SANDBOX_AUTHORIZE_URL if self._mode == "sandbox" else LIVE_AUTHORIZE_URL

    @property
    def api_base(self) -> str:
        return SANDBOX_API if self._mode == "sandbox" else LIVE_API

    @property
    def notify_path(self) -> str:
        return f"{settings.API_V1_PREFIX}/payments/payhere/notify"

    def checkout_hash(self, order_id: str, amount: str, currency: str) -> str:
        return _md5_upper(f"{self._merchant_id}{order_id}{amount}{currency}{self._secret_md5}")

    def notification_signature(
        self, order_id: str, amount: str, currency: str, status_code: str
    ) -> str:
        return _md5_upper(
            f"{self._merchant_id}{order_id}{amount}{currency}{status_code}{self._secret_md5}"
        )

    # ── checkout / authorize forms ────────────────────────────────────────────

    def _form_fields(self, request: CheckoutRequest) -> Dict[str, str]:
        currency = (request.currency or "").upper()
        if currency not in SUPPORTED_CURRENCIES:
            raise PaymentProviderError(
                f"Currency {request.currency!r} is not supported by PayHere "
                f"({', '.join(sorted(SUPPORTED_CURRENCIES))})"
            )
        if request.amount <= 0:
            raise PaymentProviderError("Amount must be greater than zero")

        for name in ("PUBLIC_API_URL", "CLIENT_RETURN_URL", "CLIENT_CANCEL_URL"):
            if not getattr(settings, name):
                raise PaymentProviderError(f"{name} is not configured")

        amount = format_amount(request.amount)
        c = request.customer
        clean_address = (c.address or "").strip()
        clean_city = (c.city or "").strip()
        if not clean_address or clean_address.upper() == "N/A":
            clean_address = "Sri Lanka"
        if not clean_city or clean_city.upper() == "N/A":
            clean_city = "Colombo"
        return_url = (request.return_url or settings.CLIENT_RETURN_URL or "").strip()
        cancel_url = (request.cancel_url or settings.CLIENT_CANCEL_URL or "").strip()
        return_url = _append_query_params(
            return_url,
            {
                "payment_id": request.internal_payment_id,
                "ref": request.internal_reference,
            },
        )
        return {
            "merchant_id": self._merchant_id,
            "return_url": return_url,
            "cancel_url": cancel_url,
            "notify_url": settings.PUBLIC_API_URL.strip().rstrip("/") + self.notify_path,
            "order_id": request.order_id,
            "items": request.description,
            "currency": currency,
            "amount": amount,
            "first_name": c.first_name,
            "last_name": c.last_name,
            "email": c.email,
            "phone": _sanitize_phone(c.phone),
            "address": clean_address,
            "city": clean_city,
            "country": (c.country or "").strip() or "Sri Lanka",
            "custom_1": request.internal_payment_id,
            "custom_2": request.internal_reference,
            "hash": self.checkout_hash(request.order_id, amount, currency),
        }

    def create_checkout(self, request: CheckoutRequest) -> CheckoutInstructions:
        return CheckoutInstructions(url=self.checkout_url, method="POST", fields=self._form_fields(request))

    def create_authorization(self, request: CheckoutRequest) -> CheckoutInstructions:
        """Hold on Card: same signed form as a checkout, posted to the authorize endpoint."""
        if not self.supports_hold:
            raise PaymentProviderError("Card holds need PAYHERE_APP_ID and PAYHERE_APP_SECRET")
        return CheckoutInstructions(url=self.authorize_url, method="POST", fields=self._form_fields(request))

    # ── Merchant API (capture, void) ──────────────────────────────────────────

    def _access_token(self) -> str:
        key = f"{self._mode}:{self._app_id}"
        with _token_lock:
            if (
                _token_cache["token"]
                and _token_cache["key"] == key
                and _token_cache["expires_at"] > time.time() + 30
            ):
                return _token_cache["token"]

            basic = base64.b64encode(f"{self._app_id}:{self._app_secret}".encode("utf-8")).decode("ascii")
            try:
                response = httpx.post(
                    f"{self.api_base}/oauth/token",
                    headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
                    data={"grant_type": "client_credentials"},
                    timeout=API_TIMEOUT_SECONDS,
                )
            except httpx.HTTPError as exc:
                raise PaymentProviderError(f"Could not reach PayHere: {type(exc).__name__}")
            if response.status_code != 200:
                raise PaymentProviderError("PayHere rejected the app credentials (check PAYHERE_APP_ID/SECRET and domain)")
            payload = response.json()
            token = payload.get("access_token")
            if not token:
                raise PaymentProviderError("PayHere did not return an access token")
            _token_cache.update(
                token=token,
                key=key,
                expires_at=time.time() + float(payload.get("expires_in") or 300),
            )
            return token

    def _invalidate_token(self) -> None:
        with _token_lock:
            _token_cache.update(token=None, expires_at=0.0)

    def _merchant_request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Call PayHere Merchant API with automatic single-retry on 401 token expiry."""
        last_response = None
        last_data: Dict[str, Any] = {}
        for attempt in range(2):
            token = self._access_token()
            headers = {"Authorization": f"Bearer {token}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                if method.upper() == "GET":
                    response = httpx.get(
                        f"{self.api_base}{path}",
                        headers=headers,
                        params=params,
                        timeout=API_TIMEOUT_SECONDS,
                    )
                else:
                    response = httpx.post(
                        f"{self.api_base}{path}",
                        headers=headers,
                        json=body,
                        timeout=API_TIMEOUT_SECONDS,
                    )
            except httpx.HTTPError as exc:
                raise PaymentProviderError(f"Could not reach PayHere: {type(exc).__name__}")

            try:
                data = response.json()
            except ValueError:
                data = {}

            last_response = response
            last_data = data
            if response.status_code == 401 and attempt == 0:
                self._invalidate_token()
                continue
            break

        if last_response is None:
            raise PaymentProviderError("Could not reach PayHere")
        if last_response.status_code == 401:
            self._invalidate_token()
        if last_response.status_code != 200 or str(last_data.get("status")) != "1":
            message = str(last_data.get("msg") or f"HTTP {last_response.status_code}")
            raise PaymentProviderError(f"PayHere declined the request: {message}")
        return last_data

    def _merchant_post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        """POST to the Merchant API. Returns the JSON body, raises PaymentProviderError otherwise."""
        return self._merchant_request("POST", path, body=body)

    def _merchant_get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """GET from the Merchant API. Returns the JSON body, raises PaymentProviderError otherwise."""
        return self._merchant_request("GET", path, params=params)

    def search_payment(self, order_id: str) -> ProviderPaymentLookup:
        """Query PayHere Retrieval API (`/merchant/v1/payment/search`) for an order's authoritative state."""
        if not self.supports_hold:
            raise PaymentProviderError("PayHere Merchant API lookup requires PAYHERE_APP_ID and PAYHERE_APP_SECRET")
        if not order_id:
            raise PaymentProviderError("order_id is required")

        try:
            data = self._merchant_get("/payment/search", params={"order_id": order_id})
        except PaymentProviderError as exc:
            if "no payment" in str(exc).lower() or "not found" in str(exc).lower():
                return ProviderPaymentLookup(found=False, order_id=order_id, raw={"msg": str(exc)})
            raise

        items = data.get("data")
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list) or not items:
            return ProviderPaymentLookup(found=False, order_id=order_id, raw=data)

        # Prefer the most recent matching payment record (highest payment_id or last entry)
        matched = [row for row in items if isinstance(row, dict) and str(row.get("order_id") or "") == order_id]
        row = matched[-1] if matched else items[-1]
        if not isinstance(row, dict):
            return ProviderPaymentLookup(found=False, order_id=order_id, raw=data)

        raw_status = str(row.get("status") or "").strip().upper()
        status_map = {
            "RECEIVED": (PaymentStatus.SUCCEEDED, "2"),
            "PAID": (PaymentStatus.SUCCEEDED, "2"),
            "AUTHORIZED": (PaymentStatus.AUTHORIZED, "3"),
            "PENDING": (PaymentStatus.PENDING, "0"),
            "REFUNDED": (PaymentStatus.REFUNDED, "-3"),
            "CHARGEDBACK": (PaymentStatus.CHARGEDBACK, "-3"),
            "FAILED": (PaymentStatus.FAILED, "-2"),
            "CANCELLED": (PaymentStatus.CANCELLED, "-1"),
            "CANCELED": (PaymentStatus.CANCELLED, "-1"),
        }
        mapped_status, mapped_code = status_map.get(raw_status, (None, raw_status or None))

        amount: Optional[Decimal] = None
        if row.get("amount") is not None:
            try:
                amount = Decimal(str(row.get("amount")))
            except InvalidOperation:
                amount = None

        payment_id = row.get("payment_id")
        return ProviderPaymentLookup(
            found=True,
            order_id=order_id,
            provider_payment_id=str(payment_id) if payment_id is not None else None,
            status=mapped_status,
            status_code=mapped_code,
            amount=amount,
            currency=str(row.get("currency") or "").upper() or None,
            authorization_token=(row.get("authorization_token") or None),
            raw=row,
        )

    def capture(self, authorization_token: str, amount: Decimal, note: str = "", order_id: str = "") -> CaptureResult:
        if not authorization_token:
            raise PaymentProviderError("There is no card hold to capture")
        body: Dict[str, Any] = {
            "authorization_token": authorization_token,
            "amount": float(Decimal(amount).quantize(Decimal("0.01"))),
        }
        if note:
            body["deduction_details"] = note[:200]
        try:
            data = self._merchant_post("/payment/capture", body)
        except PaymentProviderError as exc:
            if "already captured" in str(exc).lower():
                logger.info("PayHere reports authorization already captured; treating capture as succeeded")
                recovered_id = None
                if order_id and self.supports_hold:
                    try:
                        lookup = self.search_payment(order_id)
                        recovered_id = lookup.provider_payment_id
                    except Exception:
                        recovered_id = None
                return CaptureResult(provider_payment_id=recovered_id, message=str(exc))
            raise
        details = data.get("data") or {}
        payment_id = details.get("payment_id")
        return CaptureResult(
            provider_payment_id=str(payment_id) if payment_id is not None else None,
            message=str(data.get("msg") or ""),
        )

    def void(self, authorization_token: str, reason: str = "") -> None:
        if not authorization_token:
            raise PaymentProviderError("There is no card hold to release")
        try:
            self._merchant_post(
                "/payment/refund",
                {"authorization_token": authorization_token, "description": (reason or "Booking not confirmed")[:200]},
            )
        except PaymentProviderError as exc:
            lowered = str(exc).lower()
            if any(phrase in lowered for phrase in ("already refunded", "already voided", "already cancelled")):
                logger.info("PayHere reports hold already released; treating void as succeeded")
                return
            raise

    def refund(self, provider_payment_id: str, amount: Decimal, reason: str = "") -> None:
        """Full or partial refund of a captured PayHere payment via /merchant/v1/payment/refund."""
        if not provider_payment_id:
            raise PaymentProviderError("There is no PayHere payment_id to refund")
        if amount <= 0:
            raise PaymentProviderError("Refund amount must be greater than zero")
        try:
            self._merchant_post(
                "/payment/refund",
                {
                    "payment_id": str(provider_payment_id),
                    "description": (reason or "Booking cancelled")[:200],
                    "amount": format_amount(amount),
                },
            )
        except PaymentProviderError as exc:
            lowered = str(exc).lower()
            if "already refunded" in lowered:
                logger.info("PayHere reports payment %s already refunded; treating as succeeded", provider_payment_id)
                return
            raise

    # ── webhook ───────────────────────────────────────────────────────────────

    def parse_and_verify_webhook(
        self, raw_body: bytes, headers: Mapping[str, str]
    ) -> NormalizedPaymentEvent:
        try:
            data = dict(parse_qsl(raw_body.decode("utf-8"), keep_blank_values=True))
        except UnicodeDecodeError:
            data = {}

        order_id = data.get("order_id")
        amount_str = data.get("payhere_amount")
        currency = data.get("payhere_currency")
        status_code = data.get("status_code")
        merchant_id = data.get("merchant_id")
        received_sig = (data.get("md5sig") or "").upper()

        amount = None
        if amount_str is not None:
            try:
                amount = Decimal(amount_str)
            except InvalidOperation:
                amount = None

        signature_valid = False
        if (
            order_id
            and amount is not None
            and currency
            and status_code is not None
            and received_sig
            and merchant_id == self._merchant_id
        ):
            expected = self.notification_signature(order_id, amount_str, currency, status_code)
            signature_valid = hmac.compare_digest(expected, received_sig)

        return NormalizedPaymentEvent(
            provider=self.name,
            signature_valid=signature_valid,
            order_id=order_id,
            provider_payment_id=data.get("payment_id"),
            amount=amount,
            currency=currency,
            status=STATUS_CODE_MAP.get(status_code or ""),
            status_code=status_code,
            raw=data,
            authorization_token=(data.get("authorization_token") or None),
        )
