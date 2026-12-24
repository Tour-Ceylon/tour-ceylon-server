"""Server-side price for a cart inquiry, rebuilt from database prices.

The browser sends its own prices and totals, so none of them can be charged as
they are. This module recomputes the amount the customer is shown (every line
at `price x nights`, plus 12% tax; see tour-ceylon-client `bookingTotals.ts`)
from the listing, room-type and variant prices stored here, and refuses to
price anything it cannot verify.
"""
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, List, Optional
from uuid import UUID

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models.enum import ListingType
from app.models.listing import Listing
from app.models.stay import StayProperty, StayRoomType
from app.payments.errors import PaymentError, PriceMismatchError
from app.services.stay_pricing import compute_effective_stay_room_price

TAX_RATE = Decimal("0.12")
CENT = Decimal("0.01")
TOLERANCE = Decimal("0.01")

UNVERIFIABLE = (
    "Online payment isn't available for this booking. "
    "Our team will contact you to arrange payment."
)
PRICE_CHANGED = "A price has changed since you added this to your cart. Please review your cart and try again."


@dataclass(frozen=True)
class PricedLine:
    title: str
    start: str
    end: Optional[str]
    nights: int
    rooms: List[dict]  # [{"name": str, "qty": int}] for stays, empty otherwise
    travelers: int
    total: Decimal


@dataclass(frozen=True)
class PricedCart:
    amount: Decimal
    currency: str
    subtotal: Decimal
    taxes: Decimal
    lines: List[PricedLine]


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0))
    except Exception:
        return Decimal(0)


def _get(item: dict, snake: str, camel: str) -> Any:
    value = item.get(snake)
    return value if value is not None else item.get(camel)


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").upper()


def _to_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def nights_between(start: Any, end: Any) -> int:
    """Same rule as the client's nightsBetween: at least one night."""
    first, last = _to_date(start), _to_date(end)
    if not first or not last:
        return 1
    nights = (last - first).days
    return nights if nights > 0 else 1


def _close(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) <= TOLERANCE


def is_stay_line(db: Session, item: Any) -> bool:
    """A stay line carries chosen rooms, or points at a hotel listing."""
    if not isinstance(item, dict):
        return False
    if item.get("selected_rooms") or item.get("selectedRooms"):
        return True
    try:
        listing = db.get(Listing, UUID(str(_get(item, "listing_id", "listingId") or "")))
    except (ValueError, TypeError):
        return False
    return listing is not None and getattr(listing.listing_type, "value", listing.listing_type) == "hotel"


def contains_stay(db: Session, cart_items: Any) -> bool:
    return any(is_stay_line(db, item) for item in (cart_items or []))


INSTANT_CONFIRMATION_TYPES = frozenset({"hotel", "safari", "experience", "activity"})


def is_instant_confirmation_cart(db: Session, cart_items: Any) -> bool:
    """OTA standard (Booking.com / Agoda / GetYourGuide):
    Stays, Safaris, and Experiences with real-time calendar inventory confirm
    instantly upon payment (or immediately for Pay-at-Property Stays).
    Tour Packages (custom itineraries) and Transfers remain manual / on-request.
    """
    items = [item for item in (cart_items or []) if isinstance(item, dict)]
    if not items:
        return False
    for item in items:
        raw_id = _get(item, "listing_id", "listingId")
        listing = None
        if raw_id:
            try:
                lid = UUID(str(raw_id))
                listing = db.get(Listing, lid)
                if listing is None:
                    stay = db.query(StayProperty).filter(StayProperty.id == lid).first()
                    if stay and stay.listing_id:
                        listing = db.get(Listing, stay.listing_id)
            except (ValueError, TypeError):
                listing = None

        if listing is None:
            # Stay lines carrying selectedRooms without a listing row still count as stays.
            if item.get("selected_rooms") or item.get("selectedRooms"):
                continue
            return False

        ltype = str(getattr(listing.listing_type, "value", listing.listing_type) or "").lower()
        if ltype == "tour":
            try:
                with db.begin_nested():
                    detail = getattr(listing, "tour_detail", None)
                extra = getattr(detail, "extra_details", None) if detail else None
                if isinstance(extra, dict) and extra.get("instantConfirmation") is True:
                    continue
            except Exception:
                pass
            return False

        if ltype not in INSTANT_CONFIRMATION_TYPES:
            return False

        # Respect explicit instant_confirmation = False if set in listing policies/extra_details.
        if ltype == "hotel":
            try:
                with db.begin_nested():
                    stay = db.query(StayProperty).filter(StayProperty.listing_id == listing.id).first()
                if stay and isinstance(stay.policies, dict) and stay.policies.get("instantConfirmation") is False:
                    return False
            except Exception:
                pass
        elif ltype == "safari":
            try:
                with db.begin_nested():
                    detail = getattr(listing, "safari_detail", None)
                extra = getattr(detail, "extra_details", None) if detail else None
                if isinstance(extra, dict) and extra.get("instantConfirmation") is False:
                    return False
            except Exception:
                pass
        elif ltype in ("experience", "activity"):
            try:
                with db.begin_nested():
                    detail = getattr(listing, "activity_detail", None)
                extra = getattr(detail, "extra_details", None) if detail else None
                if isinstance(extra, dict) and extra.get("instantConfirmation") is False:
                    return False
            except Exception:
                pass
    return True


def _price_selected_addons(db: Session, listing_id: UUID, item: dict, currency: str) -> Decimal:
    """Server-side verification for optional ListingAddOn entries attached to a cart item."""
    raw_addons = _get(item, "selected_add_ons", "selectedAddOns") or []
    if not raw_addons:
        return Decimal("0.00")
    if not isinstance(raw_addons, list):
        raise PriceMismatchError(PRICE_CHANGED)

    from app.models.listingAddOn import ListingAddOn

    total = Decimal("0")
    for entry in raw_addons:
        if not isinstance(entry, dict):
            raise PriceMismatchError(PRICE_CHANGED)
        try:
            addon_id = UUID(str(entry.get("id") or ""))
        except (ValueError, TypeError):
            raise PriceMismatchError(PRICE_CHANGED)

        try:
            with db.begin_nested():
                addon = (
                    db.query(ListingAddOn)
                    .filter(
                        ListingAddOn.id == addon_id,
                        ListingAddOn.listing_id == listing_id,
                        ListingAddOn.is_active.is_(True),
                    )
                    .first()
                )
        except OperationalError:
            raise PaymentError(409, UNVERIFIABLE)

        if addon is None:
            raise PriceMismatchError(PRICE_CHANGED)

        addon_currency = _enum_value(addon.base_currency)
        if addon_currency and addon_currency != currency:
            raise PaymentError(409, UNVERIFIABLE)

        addon_price = _dec(addon.price)
        if entry.get("price") is not None and not _close(_dec(entry.get("price")), addon_price):
            raise PriceMismatchError(PRICE_CHANGED)

        qty = max(1, int(_dec(entry.get("quantity") if entry.get("quantity") is not None else entry.get("qty") or 1)))
        total += addon_price * qty

    return _money(total)


def _lookup_variant_child_price(listing: Listing, matched_variant: Any) -> Optional[Decimal]:
    """Return numeric childPrice for the matched variant from activity/safari extra_details if defined."""
    vname = (getattr(matched_variant, "name", None) or "").strip().lower()
    if not vname:
        return None

    ltype = str(getattr(listing.listing_type, "value", listing.listing_type) or "").lower()
    pkgs: list = []
    try:
        if ltype in ("experience", "activity"):
            detail = getattr(listing, "activity_detail", None)
            extra = getattr(detail, "extra_details", None) if detail else None
            if isinstance(extra, dict):
                pkgs = extra.get("packages") or []
        elif ltype == "safari":
            detail = getattr(listing, "safari_detail", None)
            extra = getattr(detail, "extra_details", None) if detail else None
            if isinstance(extra, dict):
                pkgs = extra.get("jeepPackages") or extra.get("safariPackages") or []
    except OperationalError:
        return None

    if not isinstance(pkgs, list):
        return None

    matched_pkg = next(
        (
            p
            for p in pkgs
            if isinstance(p, dict)
            and p.get("name")
            and (
                str(p["name"]).strip().lower() == vname
                or (ltype == "safari" and str(p["name"]).strip().lower() in vname)
            )
        ),
        None,
    )
    if not matched_pkg:
        return None

    raw_child = matched_pkg.get("childPrice")
    if raw_child is None:
        raw_child = matched_pkg.get("child_price")
    if raw_child is None or isinstance(raw_child, bool) or str(raw_child).strip() == "":
        return None
    try:
        child_dec = Decimal(str(raw_child))
        return child_dec if child_dec >= Decimal("0") else None
    except Exception:
        return None


def _price_stay(db: Session, listing: Listing, item: dict, currency: str, nights: int) -> Decimal:
    stay = db.query(StayProperty).filter(StayProperty.listing_id == listing.id).first()
    variants_by_id = {
        v.id: v
        for v in (listing.variants or [])
        if getattr(v, "is_active", True) is not False
    }
    item_rate_plan = str(_get(item, "rate_plan", "ratePlan") or "standard").strip().lower()

    per_night = Decimal(0)
    for room in item.get("selected_rooms") or item.get("selectedRooms") or []:
        if not isinstance(room, dict):
            raise PaymentError(409, UNVERIFIABLE)
        try:
            room_id = UUID(str(room.get("roomId") or room.get("id")))
        except (ValueError, TypeError):
            raise PaymentError(409, UNVERIFIABLE)
        qty = int(_dec(room.get("qty") or 1))
        if qty < 1:
            raise PaymentError(409, UNVERIFIABLE)

        db_price: Optional[Decimal] = None
        db_currency: str = ""

        # 1. Check StayRoomType directly (apply active room discounts + rate plan)
        room_type = db.get(StayRoomType, room_id) if stay is not None else None
        if (
            room_type is not None
            and stay is not None
            and room_type.property_id == stay.id
            and room_type.base_price
        ):
            room_rate_plan = str(room.get("ratePlan") or room.get("rate_plan") or item_rate_plan).strip().lower()
            effective_price, _, _ = compute_effective_stay_room_price(
                room_type.base_price,
                discounts=getattr(room_type, "discounts", None),
                rate_plan=room_rate_plan,
                policies=getattr(stay, "policies", None),
            )
            db_price = effective_price
            db_currency = _enum_value(room_type.currency)

        # 2. Fall back to ListingVariant (client sends variant.id when stay has synced variants)
        if db_price is None and room_id in variants_by_id:
            variant = variants_by_id[room_id]
            pricing = variant.pricing or {}
            if pricing.get("amount"):
                db_price = _dec(pricing.get("amount"))
                db_currency = _enum_value(pricing.get("currency") or listing.base_currency)

        if db_price is None or db_price <= 0 or db_currency != currency:
            raise PaymentError(409, UNVERIFIABLE)
        if not _close(_dec(room.get("price")), db_price):
            raise PaymentError(409, PRICE_CHANGED)
        per_night += db_price * qty

    if per_night <= 0:
        raise PaymentError(409, UNVERIFIABLE)
    if not _close(_dec(item.get("price")), per_night):
        raise PaymentError(409, PRICE_CHANGED)
    return _money(per_night * nights)


def _travelers(item: dict) -> int:
    count = int(_dec(_get(item, "travel_count", "travelCount")))
    return count if count >= 1 else 1


FLAT_BOOKING_UNITS = frozenset({"per_vehicle", "per_group", "per_package"})


def _price_tour_pricing_config(listing: Listing, item: dict, currency: str) -> Optional[Decimal]:
    """Server-side verification for Tour Packages configured with Pax Tiers + Room Adjustments."""
    ltype = getattr(listing, "listing_type", None)
    ltype_str = str(getattr(ltype, "value", ltype) or "").lower()
    if ltype != ListingType.TOUR and ltype_str != "tour":
        return None
    try:
        tour_detail = getattr(listing, "tour_detail", None)
    except OperationalError:
        return None
    raw_cfg = getattr(tour_detail, "pricing_config", None) if tour_detail is not None else None
    if not isinstance(raw_cfg, dict) or not (
        raw_cfg.get("paxTiers")
        or raw_cfg.get("pax_tiers")
        or raw_cfg.get("hotelTiers")
        or raw_cfg.get("hotel_tiers")
    ):
        return None

    from app.services.tour_pricing_engine import calculate_tour_package_price, normalize_tour_pricing_config

    cfg = normalize_tour_pricing_config(raw_cfg)
    if not cfg or (not cfg.get("paxTiers") and not cfg.get("hotelTiers")):
        return None
    if cfg["currency"].upper() != currency:
        raise PaymentError(409, UNVERIFIABLE)

    pax = _travelers(item)
    rooms = (
        item.get("room_allocation")
        or item.get("roomAllocation")
        or item.get("tour_rooms")
        or item.get("tourRooms")
    )
    hotel_tier_id = (
        item.get("hotel_tier_id")
        or item.get("hotelTierId")
        or item.get("hotel_tier")
        or item.get("hotelTier")
    )
    try:
        breakdown = calculate_tour_package_price(
            cfg,
            pax=pax,
            rooms=rooms if isinstance(rooms, dict) else None,
            hotel_tier_id=str(hotel_tier_id) if hotel_tier_id else None,
        )
    except ValueError as exc:
        raise PaymentError(409, str(exc)) from exc

    submitted_price = _dec(item.get("price"))
    unit_val = str(_get(item, "booking_unit", "bookingUnit") or "").lower()
    if unit_val in FLAT_BOOKING_UNITS:
        expected_submitted = breakdown.subtotal
    else:
        expected_submitted = breakdown.per_person_before_tax

    if not _close(submitted_price, expected_submitted) and not _close(submitted_price, breakdown.subtotal):
        raise PaymentError(409, PRICE_CHANGED)

    return breakdown.subtotal


def _price_variant_listing(listing: Listing, item: dict, currency: str) -> Decimal:
    """Tours, packages, safaris and experiences.

    For Tour Packages with a configured Pax-Tier + Room-Adjustment pricing_config,
    recomputes the exact package subtotal from tour_detail.pricing_config.
    Otherwise, matches one of the listing's active variant prices.
    """
    tour_total = _price_tour_pricing_config(listing, item, currency)
    if tour_total is not None:
        return tour_total

    price = _dec(item.get("price"))
    active_variants = [
        v for v in (listing.variants or [])
        if getattr(v, "is_active", True) is not False
        and v.pricing
        and _enum_value(v.pricing.get("currency")) == currency
    ]
    if not active_variants:
        raise PaymentError(409, UNVERIFIABLE)

    matched_variant = None
    raw_vid = _get(item, "variant_id", "variantId")
    if raw_vid:
        try:
            vid = UUID(str(raw_vid))
            matched_variant = next((v for v in active_variants if v.id == vid), None)
        except (ValueError, TypeError):
            pass
    if matched_variant is None:
        raw_vname = _get(item, "variant_name", "variantName")
        if raw_vname:
            vname_lower = str(raw_vname).strip().lower()
            matched_variant = next(
                (v for v in active_variants if (v.name or "").strip().lower() == vname_lower),
                None,
            )
    if matched_variant is None:
        matched_variant = next(
            (v for v in active_variants if _close(price, _dec(v.pricing.get("amount")))),
            None,
        )

    if matched_variant is None or not _close(price, _dec(matched_variant.pricing.get("amount"))):
        raise PaymentError(409, PRICE_CHANGED)

    unit_val = str(
        getattr(matched_variant.booking_unit, "value", matched_variant.booking_unit)
        or _get(item, "booking_unit", "bookingUnit")
        or ""
    ).lower()
    if unit_val in FLAT_BOOKING_UNITS:
        if unit_val == "per_vehicle":
            jeep_count = max(1, int(_dec(_get(item, "jeep_count", "jeepCount") or 1)))
            return _money(price * jeep_count)
        return _money(price)

    child_count = max(0, int(_dec(_get(item, "child_count", "childCount") or 0)))
    if child_count > 0:
        child_price = _lookup_variant_child_price(listing, matched_variant)
        if child_price is not None:
            adult_raw = _get(item, "adult_count", "adultCount")
            adult_count = (
                max(0, int(_dec(adult_raw)))
                if adult_raw is not None
                else max(0, _travelers(item) - child_count)
            )
            return _money(price * adult_count + child_price * child_count)

    return _money(price * _travelers(item))


def price_cart(db: Session, cart_items: Any) -> PricedCart:
    items = [i for i in (cart_items or []) if isinstance(i, dict)]
    if not items or len(items) != len(cart_items):
        raise PaymentError(409, UNVERIFIABLE)

    subtotal = Decimal(0)
    currencies = set()
    lines: List[PricedLine] = []
    for item in items:
        listing_id = str(_get(item, "listing_id", "listingId") or "")
        try:
            listing = db.get(Listing, UUID(listing_id))
        except (ValueError, TypeError):
            listing = None  # transfer-* and other non-listing lines cannot be verified
        if listing is None or getattr(listing, "is_active", True) is False:
            raise PaymentError(409, UNVERIFIABLE)

        currency = _enum_value(_get(item, "base_currency", "baseCurrency"))
        if not currency:
            raise PaymentError(409, UNVERIFIABLE)
        currencies.add(currency)

        start = str(_get(item, "travel_date", "travelDate") or "")[:10]
        end_raw = _get(item, "travel_date_end", "travelDateEnd")
        end = str(end_raw)[:10] if end_raw else None
        if item.get("selected_rooms") or item.get("selectedRooms"):
            nights = nights_between(start, end)
            line_total = _price_stay(db, listing, item, currency, nights)
            rooms = [
                {"name": str(r.get("roomName") or r.get("name") or "Room"), "qty": int(_dec(r.get("qty") or 1))}
                for r in (item.get("selected_rooms") or item.get("selectedRooms") or [])
                if isinstance(r, dict)
            ]
            travelers = 1
        else:
            nights, rooms, travelers = 1, [], _travelers(item)
            line_total = _price_variant_listing(listing, item, currency)

        addons_total = _price_selected_addons(db, listing.id, item, currency)
        line_total = _money(line_total + addons_total)
        subtotal += line_total
        lines.append(PricedLine(str(item.get("title") or listing.title or "Booking"), start, end, nights, rooms, travelers, line_total))

    if len(currencies) != 1:
        raise PaymentError(409, UNVERIFIABLE)

    subtotal = _money(subtotal)
    taxes = _money(subtotal * TAX_RATE)
    return PricedCart(amount=subtotal + taxes, currency=currencies.pop(), subtotal=subtotal, taxes=taxes, lines=lines)


def price_cart_for_charge(db: Session, cart_items: Any) -> PricedCart:
    """`price_cart`, converted to the currency guests are actually charged in (see `_to_charge_currency`)."""
    return _to_charge_currency(price_cart(db, cart_items))


def _to_charge_currency(cart: PricedCart) -> PricedCart:
    """Convert a verified LKR cart to the configured charge currency (USD) once, for payment.

    The total is converted as a whole and rounded once, so it equals the client's own
    `round(total_lkr / rate)`; subtotal and taxes are derived so the three always add up.
    """
    from app.config.settings import settings

    target = (settings.PAYMENT_CHARGE_CURRENCY or "").strip().upper()
    rate = Decimal(int(settings.PAYMENT_LKR_PER_USD or 0))
    if target != "USD" or cart.currency.upper() != "LKR" or rate <= 0:
        return cart

    amount = _money(cart.amount / rate)
    subtotal = min(_money(cart.subtotal / rate), amount)
    lines = [
        PricedLine(l.title, l.start, l.end, l.nights, l.rooms, l.travelers, _money(l.total / rate))
        for l in cart.lines
    ]
    return PricedCart(amount=amount, currency="USD", subtotal=subtotal, taxes=amount - subtotal, lines=lines)
