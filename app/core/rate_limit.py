import hmac
import os
import time
from collections import defaultdict, deque
from threading import Lock
from uuid import UUID

from fastapi import HTTPException, Request, status


def get_client_ip(request: Request) -> str:
    """Extract the real client IP behind Cloudflare / Caddy / nginx reverse proxies."""
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip and cf_ip.strip():
        return cf_ip.strip()
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    return request.client.host if request.client else "unknown"


def get_proxied_client_ip(request: Request) -> str:
    """Client IP as reported by our own web proxy when it proves itself with the shared secret.

    Without PROXY_SHARED_SECRET, or a matching X-Proxy-Secret header, this is get_client_ip.
    """
    secret = os.getenv("PROXY_SHARED_SECRET", "").strip()
    sent = request.headers.get("x-proxy-secret")
    # Compared as bytes: compare_digest rejects non-ASCII text. Header text is latin-1 decoded.
    if secret and sent and hmac.compare_digest(sent.encode("latin-1"), secret.encode("utf-8")):
        client_ip = (request.headers.get("x-client-ip") or "").strip()
        # 45 characters is the longest written IPv6 address.
        if client_ip and len(client_ip) <= 45:
            return client_ip
    return get_client_ip(request)


class InMemoryRateLimiter:
    def __init__(self, max_keys: int = 10000):
        self._lock = Lock()
        self._max_keys = max_keys
        self._events = defaultdict(deque)

    def check(self, key: str, limit: int, window_seconds: int) -> None:
        now = time.time()
        cutoff = now - window_seconds

        with self._lock:
            # Periodic cleanup to prevent unbounded memory growth over time
            if len(self._events) >= self._max_keys and key not in self._events:
                stale_keys = [k for k, q in self._events.items() if not q or q[-1] < cutoff]
                for k in stale_keys:
                    self._events.pop(k, None)
                if len(self._events) >= self._max_keys:
                    oldest_key = next(iter(self._events))
                    self._events.pop(oldest_key, None)

            bucket = self._events[key]
            while bucket and bucket[0] < cutoff:
                bucket.popleft()

            if len(bucket) >= limit:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please retry in a moment.",
                )

            bucket.append(now)


_wishlist_toggle_limiter = InMemoryRateLimiter()


def enforce_wishlist_toggle_rate_limit(user_id: UUID) -> None:
    limit = int(os.getenv("WISHLIST_TOGGLE_RATE_LIMIT", "30"))
    window_seconds = int(os.getenv("WISHLIST_TOGGLE_RATE_WINDOW_SECONDS", "60"))
    _wishlist_toggle_limiter.check(
        key=f"wishlist:toggle:{user_id}",
        limit=limit,
        window_seconds=window_seconds,
    )


_payment_notify_limiter = InMemoryRateLimiter()


def enforce_payment_notify_rate_limit(client_ip: str) -> None:
    # Generous: gateways retry, and the limiter is per-process.
    limit = int(os.getenv("PAYMENT_NOTIFY_RATE_LIMIT", "120"))
    window_seconds = int(os.getenv("PAYMENT_NOTIFY_RATE_WINDOW_SECONDS", "60"))
    _payment_notify_limiter.check(
        key=f"payments:notify:{client_ip}",
        limit=limit,
        window_seconds=window_seconds,
    )


_payment_link_limiter = InMemoryRateLimiter()


def enforce_payment_link_rate_limit(client_ip: str) -> None:
    limit = int(os.getenv("PAYMENT_LINK_RATE_LIMIT", "60"))
    window_seconds = int(os.getenv("PAYMENT_LINK_RATE_WINDOW_SECONDS", "60"))
    _payment_link_limiter.check(
        key=f"payments:link:{client_ip}",
        limit=limit,
        window_seconds=window_seconds,
    )


_otp_limiter = InMemoryRateLimiter()


def enforce_otp_rate_limit(client_ip: str, email: str) -> None:
    """Rate limit OTP send/verify per email (prevents inbox bombing & brute force) and per IP."""
    email_key = (email or "").strip().lower()
    if email_key:
        _otp_limiter.check(
            key=f"otp:email:{email_key}",
            limit=int(os.getenv("OTP_EMAIL_RATE_LIMIT", "8")),
            window_seconds=int(os.getenv("OTP_RATE_WINDOW_SECONDS", "60")),
        )
    _otp_limiter.check(
        key=f"otp:ip:{client_ip}",
        limit=int(os.getenv("OTP_IP_RATE_LIMIT", "20")),
        window_seconds=int(os.getenv("OTP_RATE_WINDOW_SECONDS", "60")),
    )


_public_booking_limiter = InMemoryRateLimiter()


def enforce_public_booking_rate_limit(client_ip: str) -> None:
    """Rate limit public booking/inquiry creation per IP to prevent DB/SMTP spam."""
    _public_booking_limiter.check(
        key=f"booking:create:{client_ip}",
        limit=int(os.getenv("PUBLIC_BOOKING_RATE_LIMIT", "15")),
        window_seconds=int(os.getenv("PUBLIC_BOOKING_RATE_WINDOW_SECONDS", "60")),
    )


_transport_lookup_limiter = InMemoryRateLimiter()


def enforce_transport_lookup_rate_limit(client_ip: str) -> None:
    """Rate limit transfer lookup by reference per IP."""
    _transport_lookup_limiter.check(
        key=f"transport:lookup:{client_ip}",
        limit=int(os.getenv("TRANSPORT_LOOKUP_RATE_LIMIT", "30")),
        window_seconds=int(os.getenv("TRANSPORT_LOOKUP_RATE_WINDOW_SECONDS", "60")),
    )


_transport_cancel_limiter = InMemoryRateLimiter()


def enforce_transport_cancel_rate_limit(client_ip: str) -> None:
    """Rate limit guest transfer cancellation per IP."""
    _transport_cancel_limiter.check(
        key=f"transport:cancel:{client_ip}",
        limit=int(os.getenv("TRANSPORT_CANCEL_RATE_LIMIT", "10")),
        window_seconds=int(os.getenv("TRANSPORT_CANCEL_RATE_WINDOW_SECONDS", "60")),
    )
