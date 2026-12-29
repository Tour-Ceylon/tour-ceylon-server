"""Server-side totals for a booking inquiry (FLOW-3).

The browser used to send `subtotal` and `total`, and for a multi-night stay the
figure it sent was lower than the figure it displayed. The server now works the
totals out from the cart lines and ignores whatever the browser sends.

Rule (same as the customer site's `bookingTotals.ts` and `payments/pricing.py`):
  * a stay line costs `price x nights` (its `price` already covers every room);
  * every other line costs `price x travelers` (`travel_count`);
  * tax is 12% of the subtotal, rounded to cents.
"""
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable, Optional
from uuid import UUID

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.payments.pricing import _lookup_variant_child_price, nights_between

TAX_RATE = Decimal("0.12")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class InquiryTotals:
    subtotal: Decimal
    taxes: Decimal
    total: Decimal
    currency: str


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


FLAT_BOOKING_UNITS = frozenset({"per_vehicle", "per_group", "per_package"})


def _get_field(item: Any, snake: str, camel: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        val = item.get(snake)
        if val is None:
            val = item.get(camel)
        return default if val is None else val
    val = getattr(item, snake, None)
    if val is None:
        val = getattr(item, camel, None)
    return default if val is None else val


def _is_stay_line(item) -> bool:
    return bool(_get_field(item, "selected_rooms", "selectedRooms")) or _get_field(item, "travel_date_end", "travelDateEnd") is not None


def _booking_unit_val(item) -> str:
    raw_unit = _get_field(item, "booking_unit", "bookingUnit")
    return str(getattr(raw_unit, "value", raw_unit) or "").lower()


def _is_flat_unit_line(item) -> bool:
    return _booking_unit_val(item) in FLAT_BOOKING_UNITS


def _resolve_listing_for_item(item: Any, db: Optional[Session]):
    if db is None:
        return None
    raw_lid = _get_field(item, "listing_id", "listingId")
    if not raw_lid:
        return None
    try:
        from app.models.listing import Listing

        return db.get(Listing, UUID(str(raw_lid)))
    except Exception:
        return None


def _resolve_addons_total(item: Any, db: Optional[Session] = None) -> Decimal:
    raw_addons = _get_field(item, "selected_add_ons", "selectedAddOns") or []
    if not isinstance(raw_addons, list) or not raw_addons:
        return Decimal("0.00")

    listing = _resolve_listing_for_item(item, db)
    total = Decimal("0")
    for entry in raw_addons:
        if not isinstance(entry, dict):
            continue
        qty = max(1, int(entry.get("quantity") if entry.get("quantity") is not None else entry.get("qty") or 1))
        unit_price: Optional[Decimal] = None
        if db is not None and listing is not None and entry.get("id"):
            try:
                from app.models.listingAddOn import ListingAddOn

                addon_uuid = UUID(str(entry["id"]))
                with db.begin_nested():
                    addon = (
                        db.query(ListingAddOn)
                        .filter(
                            ListingAddOn.id == addon_uuid,
                            ListingAddOn.listing_id == listing.id,
                            ListingAddOn.is_active.is_(True),
                        )
                        .first()
                    )
                if addon is not None:
                    unit_price = Decimal(str(addon.price))
            except (ValueError, TypeError, OperationalError):
                pass
        if unit_price is None:
            try:
                unit_price = Decimal(str(entry.get("price") or 0))
            except Exception:
                unit_price = Decimal("0")
        total += unit_price * qty
    return _money(total)


def _resolve_child_price(item: Any, db: Optional[Session] = None) -> Optional[Decimal]:
    raw_inline = _get_field(item, "child_price", "childPrice")
    if raw_inline is not None and not isinstance(raw_inline, bool):
        try:
            val = Decimal(str(raw_inline))
            if val >= Decimal("0"):
                return val
        except Exception:
            pass

    listing = _resolve_listing_for_item(item, db)
    if listing is None:
        return None

    active_variants = [v for v in (getattr(listing, "variants", None) or []) if getattr(v, "is_active", True) is not False]
    matched = None
    raw_vid = _get_field(item, "variant_id", "variantId")
    if raw_vid:
        try:
            vid = UUID(str(raw_vid))
            matched = next((v for v in active_variants if v.id == vid), None)
        except (ValueError, TypeError):
            pass
    if matched is None:
        raw_vname = _get_field(item, "variant_name", "variantName")
        if raw_vname:
            vname_lower = str(raw_vname).strip().lower()
            matched = next((v for v in active_variants if (v.name or "").strip().lower() == vname_lower), None)
    if matched is None and active_variants:
        price = Decimal(str(_get_field(item, "price", "price", 0)))
        matched = next(
            (
                v
                for v in active_variants
                if v.pricing and abs(Decimal(str(v.pricing.get("amount") or 0)) - price) <= Decimal("0.01")
            ),
            active_variants[0],
        )
    if matched is None:
        return None
    return _lookup_variant_child_price(listing, matched)


def line_total(item, db: Optional[Session] = None) -> Decimal:
    price = Decimal(str(_get_field(item, "price", "price", 0)))
    unit_val = _booking_unit_val(item)
    addons_total = _resolve_addons_total(item, db=db)

    if unit_val == "per_vehicle":
        jeep_count = max(1, int(_get_field(item, "jeep_count", "jeepCount") or 1))
        return _money(price * jeep_count + addons_total)
    if unit_val in FLAT_BOOKING_UNITS:
        return _money(price + addons_total)
    if _is_stay_line(item):
        nights = nights_between(
            _get_field(item, "travel_date", "travelDate"),
            _get_field(item, "travel_date_end", "travelDateEnd"),
        )
        return _money(price * nights + addons_total)

    travel_count = max(int(_get_field(item, "travel_count", "travelCount") or 1), 1)
    child_count = max(0, int(_get_field(item, "child_count", "childCount") or 0))
    if child_count > 0:
        child_price = _resolve_child_price(item, db=db)
        if child_price is not None:
            adult_raw = _get_field(item, "adult_count", "adultCount")
            adult_count = max(0, int(adult_raw)) if adult_raw is not None else max(0, travel_count - child_count)
            return _money(price * adult_count + child_price * child_count + addons_total)

    return _money(price * travel_count + addons_total)


def compute_totals(
    cart_items: Iterable,
    fallback_currency: str = "LKR",
    *,
    db: Optional[Session] = None,
) -> InquiryTotals:
    items = list(cart_items)
    subtotal = _money(sum((line_total(i, db=db) for i in items), Decimal(0)))
    taxes = _money(subtotal * TAX_RATE)
    currency = fallback_currency
    for item in items:
        raw_curr = _get_field(item, "base_currency", "baseCurrency")
        code = getattr(raw_curr, "value", raw_curr)
        if code:
            currency = str(code)
            break
    return InquiryTotals(subtotal=subtotal, taxes=taxes, total=subtotal + taxes, currency=currency)
