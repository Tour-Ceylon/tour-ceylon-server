"""Pure Cloudinary -> R2 URL mapping (no I/O, no settings, no DB).

Mapping rule (matches the manual copy scheme in MIGRATION_PLAN.md):

    https://res.cloudinary.com/{cloud}/{image|raw|video}/upload/(v\\d+/)?{rest}
        -> key = unquote({rest})
        -> url = {base.rstrip('/')}/{quote(key)}

URLs carrying transformation or signature segments are NOT guessed at; they
come back with ``skip_reason`` set so the caller can report them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote, unquote

_CLOUDINARY_RE = re.compile(
    r"^https?://res\.cloudinary\.com/(?P<cloud>[^/]+)/(?P<rtype>image|raw|video)/upload/(?P<rest>.+)$",
    re.IGNORECASE,
)
_VERSION_RE = re.compile(r"^v\d+$")
# w_300, f_auto, c_fill, w_300,h_200,c_fill, t_thumb ... (1-3 letter code, underscore)
_TRANSFORM_RE = re.compile(r"^[a-z]{1,3}_[^/]+$|^[^/]*,[^/]*$", re.IGNORECASE)
_SIGNED_RE = re.compile(r"^s--.+--$")

CLOUDINARY_HOST = "res.cloudinary.com"
# Anything that looks like a Cloudinary delivery host, incl. res-N.cloudinary.com shards.
_ANY_CLOUDINARY_RE = re.compile(r"res(-\d+)?\.cloudinary\.com", re.IGNORECASE)
CANDIDATE_LIKE = "%.cloudinary.com%"


@dataclass(frozen=True)
class UrlMapping:
    key: str | None = None
    new_url: str | None = None
    skip_reason: str | None = None  # "transformation" | "signed" | "empty_key"

    @property
    def ok(self) -> bool:
        return self.skip_reason is None


def is_cloudinary_url(value: object) -> bool:
    return isinstance(value, str) and _ANY_CLOUDINARY_RE.search(value) is not None


def r2_url_for_key(key: str, base_url: str) -> str:
    return base_url.rstrip("/") + "/" + quote(key, safe="/")


def map_cloudinary_url(url: object, base_url: str) -> UrlMapping | None:
    """Map a Cloudinary URL to its R2 key/URL.

    Returns None when ``url`` is not a Cloudinary delivery URL (nothing to do),
    a ``UrlMapping`` with ``skip_reason`` when it is Cloudinary but cannot be
    mapped safely, or a ``UrlMapping`` with ``key``/``new_url`` on success.
    """

    if not isinstance(url, str):
        return None
    match = _CLOUDINARY_RE.match(url.strip())
    if not match:
        return None

    rest = match.group("rest")
    # Drop query string / fragment; they are not part of the object key.
    rest = rest.split("#", 1)[0].split("?", 1)[0]
    segments = rest.split("/")

    if segments:
        head = segments[0]
        if _VERSION_RE.match(head):
            segments.pop(0)
        elif _SIGNED_RE.match(head):
            return UrlMapping(skip_reason="signed")
        elif _TRANSFORM_RE.match(head):
            return UrlMapping(skip_reason="transformation")

    key = unquote("/".join(segments)).lstrip("/")
    if not key or key.endswith("/") or ".." in key.split("/"):
        return UrlMapping(skip_reason="empty_key")
    return UrlMapping(key=key, new_url=r2_url_for_key(key, base_url))
