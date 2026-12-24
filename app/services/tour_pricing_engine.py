"""Deterministic Tour Package Pricing Engine (LKR-first, Hotel Star Tiers + infinite Pax & Room mixes).

Supports Option A Clean 2-Table Selling Architecture with optional Hotel Star Tiers (3★ / 4★ / 5★):
  - When `hotelTiers` is populated (and `hasAccommodation=True`), each enabled star tier
    (`3_star`, `4_star`, `5_star`) carries its own `paxTiers`, `singleSupplement`, and `tripleReduction`.
  - When `hotelTiers` is empty (single-tier or day tour with `hasAccommodation=False`),
    uses top-level `paxTiers`, `singleSupplement`, and `tripleReduction`.

All arithmetic uses `Decimal` rounded to 2 decimal places (`ROUND_HALF_UP`) so
Admin Portal preview, Client Package selector, Cart, and PayHere server-side
checkout verification agree to the exact cent.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

CENT = Decimal("0.01")
TAX_RATE = Decimal("0.12")


def _money(val: Decimal | float | int | str) -> Decimal:
    return Decimal(str(val)).quantize(CENT, rounding=ROUND_HALF_UP)


def _dec(val: Any, default: Decimal = Decimal("0")) -> Decimal:
    if val is None or val == "":
        return default
    try:
        return Decimal(str(val))
    except Exception:
        return default


def _int(val: Any, default: Optional[int] = None) -> Optional[int]:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except Exception:
        return default


@dataclass(frozen=True)
class TourPriceBreakdown:
    currency: str
    pax: int
    hotel_tier_id: Optional[str]
    hotel_tier_name: Optional[str]
    hotel_tier_stars: Optional[int]
    tier_min_pax: int
    tier_max_pax: Optional[int]
    tier_label: str
    tier_rate_per_person: Decimal
    tier_includes_single_room: bool
    has_accommodation: bool
    rooms: dict[str, int]
    base_subtotal: Decimal
    single_supplement_unit: Decimal
    single_supplement_total: Decimal
    triple_reduction_unit: Decimal
    triple_reduction_total: Decimal
    subtotal: Decimal
    taxes: Decimal
    grand_total: Decimal
    per_person_before_tax: Decimal
    per_person_with_tax: Decimal


def _normalize_pax_tiers(raw_tiers: Any) -> list[dict]:
    if not isinstance(raw_tiers, list):
        return []
    tiers: list[dict] = []
    for idx, t in enumerate(raw_tiers):
        if not isinstance(t, dict):
            continue
        min_pax = _int(t.get("minPax") if t.get("minPax") is not None else t.get("min_pax"))
        max_pax = _int(t.get("maxPax") if t.get("maxPax") is not None else t.get("max_pax"))
        price_pp = _dec(
            t.get("pricePerPerson") if t.get("pricePerPerson") is not None else t.get("price_per_person"),
            Decimal("-1"),
        )
        if min_pax is None or min_pax < 1 or price_pp <= 0:
            continue
        if max_pax is not None and max_pax < min_pax:
            continue
        inc_single_raw = t.get("includesSingleRoom")
        if inc_single_raw is None:
            inc_single_raw = t.get("includes_single_room")
        includes_single = bool(inc_single_raw) if inc_single_raw is not None else (min_pax == 1 and max_pax == 1)
        label = str(t.get("label") or t.get("vehicleLabel") or t.get("vehicle_label") or "").strip()
        tiers.append(
            {
                "id": str(t.get("id") or f"tier-{idx + 1}"),
                "minPax": min_pax,
                "maxPax": max_pax,
                "pricePerPerson": float(_money(price_pp)),
                "includesSingleRoom": includes_single,
                "label": label,
            }
        )
    tiers.sort(key=lambda item: (item["minPax"], item["maxPax"] if item["maxPax"] is not None else 10**9))
    return tiers


def _validate_pax_tiers_no_overlap(tiers: list[dict], context_prefix: str = "") -> None:
    prefix = f"{context_prefix}: " if context_prefix else ""
    for i in range(1, len(tiers)):
        prev = tiers[i - 1]
        curr = tiers[i]
        prev_max = prev["maxPax"]
        if prev_max is None:
            raise ValueError(
                f"{prefix}Open-ended tier ({prev['minPax']}+ pax) must be the final row and cannot overlap with {curr['minPax']} pax."
            )
        if curr["minPax"] <= prev_max:
            raise ValueError(
                f"{prefix}Pax tiers overlap: {prev['minPax']}-{prev_max} pax overlaps with starting pax {curr['minPax']}."
            )


def _normalize_hotel_tiers(raw_hotel_tiers: Any) -> list[dict]:
    if not isinstance(raw_hotel_tiers, list):
        return []
    out: list[dict] = []
    seen_ids: set[str] = set()
    for idx, ht in enumerate(raw_hotel_tiers):
        if not isinstance(ht, dict):
            continue
        enabled_raw = ht.get("enabled")
        enabled = True if enabled_raw is None else bool(enabled_raw)
        tier_id = str(ht.get("id") or f"star-{idx + 1}").strip()
        if not tier_id or tier_id in seen_ids:
            continue
        stars = _int(ht.get("stars"), 3) or 3
        stars = max(1, min(5, stars))
        name = str(ht.get("name") or f"{stars}★ Hotel").strip()
        description = str(ht.get("description") or "").strip()
        single_supp = max(
            Decimal("0"),
            _dec(ht.get("singleSupplement") if ht.get("singleSupplement") is not None else ht.get("single_supplement")),
        )
        triple_red = max(
            Decimal("0"),
            _dec(ht.get("tripleReduction") if ht.get("tripleReduction") is not None else ht.get("triple_reduction")),
        )
        pax_tiers = _normalize_pax_tiers(
            ht.get("paxTiers") if ht.get("paxTiers") is not None else ht.get("pax_tiers")
        )
        seen_ids.add(tier_id)
        out.append(
            {
                "id": tier_id,
                "stars": stars,
                "name": name,
                "description": description,
                "enabled": enabled,
                "singleSupplement": float(_money(single_supp)),
                "tripleReduction": float(_money(triple_red)),
                "paxTiers": pax_tiers,
            }
        )
    out.sort(key=lambda item: (item["stars"], item["id"]))
    return out


def normalize_tour_pricing_config(raw: Any) -> Optional[dict]:
    """Normalize camelCase / snake_case tour pricing_config into canonical camelCase dict."""
    if not isinstance(raw, dict):
        return None

    has_accom_raw = raw.get("hasAccommodation")
    if has_accom_raw is None:
        has_accom_raw = raw.get("has_accommodation")
    has_accommodation = True if has_accom_raw is None else bool(has_accom_raw)

    hotel_tiers = _normalize_hotel_tiers(
        raw.get("hotelTiers") if raw.get("hotelTiers") is not None else raw.get("hotel_tiers")
    ) if has_accommodation else []

    raw_tiers = raw.get("paxTiers")
    if raw_tiers is None:
        raw_tiers = raw.get("pax_tiers")
    tiers = _normalize_pax_tiers(raw_tiers)

    single_supp = max(
        Decimal("0"),
        _dec(raw.get("singleSupplement") if raw.get("singleSupplement") is not None else raw.get("single_supplement")),
    )
    triple_red = max(
        Decimal("0"),
        _dec(raw.get("tripleReduction") if raw.get("tripleReduction") is not None else raw.get("triple_reduction")),
    )

    enabled_hotel_tiers = [ht for ht in hotel_tiers if ht.get("enabled", True)]
    # Keep top-level mirrors synced with the first enabled hotel tier so legacy readers still get valid defaults.
    if enabled_hotel_tiers:
        first_enabled = enabled_hotel_tiers[0]
        tiers = first_enabled["paxTiers"]
        single_supp = _dec(first_enabled["singleSupplement"])
        triple_red = _dec(first_enabled["tripleReduction"])

    allow_single = raw.get("allowSingle") if raw.get("allowSingle") is not None else raw.get("allow_single")
    allow_double = raw.get("allowDouble") if raw.get("allowDouble") is not None else raw.get("allow_double")
    allow_triple = raw.get("allowTriple") if raw.get("allowTriple") is not None else raw.get("allow_triple")

    max_online_pax = _int(raw.get("maxOnlinePax") if raw.get("maxOnlinePax") is not None else raw.get("max_online_pax"))
    if max_online_pax is not None and max_online_pax < 1:
        max_online_pax = None

    currency = str(raw.get("currency") or "LKR").strip().upper() or "LKR"
    base_occupancy = _int(raw.get("baseOccupancy") if raw.get("baseOccupancy") is not None else raw.get("base_occupancy"), 2) or 2

    return {
        "currency": currency,
        "baseOccupancy": base_occupancy,
        "hasAccommodation": has_accommodation,
        "singleSupplement": float(_money(single_supp)),
        "tripleReduction": float(_money(triple_red)),
        "allowSingle": True if allow_single is None else bool(allow_single),
        "allowDouble": True if allow_double is None else bool(allow_double),
        "allowTriple": True if allow_triple is None else bool(allow_triple),
        "maxOnlinePax": max_online_pax,
        "hotelTiers": hotel_tiers,
        "paxTiers": tiers,
    }


def validate_tour_pricing_config(raw: Any) -> dict:
    """Validate and normalize a tour pricing_config; raises ValueError on invalid brackets."""
    normalized = normalize_tour_pricing_config(raw)
    if normalized is None:
        raise ValueError("pricing_config must be a JSON object")

    hotel_tiers = normalized.get("hotelTiers") or []
    if hotel_tiers:
        enabled_tiers = [ht for ht in hotel_tiers if ht.get("enabled", True)]
        if not enabled_tiers:
            raise ValueError("At least one hotel star tier must be enabled.")
        for ht in enabled_tiers:
            if not ht.get("paxTiers"):
                raise ValueError(f"{ht['name']}: At least one valid pax pricing tier is required.")
            _validate_pax_tiers_no_overlap(ht["paxTiers"], context_prefix=ht["name"])
    else:
        _validate_pax_tiers_no_overlap(normalized["paxTiers"])

    if normalized["hasAccommodation"] and not (
        normalized["allowSingle"] or normalized["allowDouble"] or normalized["allowTriple"]
    ):
        raise ValueError("Enable at least one room type (Single, Double, or Triple) when accommodation is included.")

    return normalized


def resolve_active_hotel_tier(config: dict, hotel_tier_id: Optional[str] = None) -> Optional[dict]:
    """Select the requested hotel star tier (or first enabled tier if omitted)."""
    hotel_tiers = config.get("hotelTiers") or []
    if not hotel_tiers or not config.get("hasAccommodation", True):
        return None
    enabled_tiers = [ht for ht in hotel_tiers if ht.get("enabled", True)]
    if hotel_tier_id:
        key = str(hotel_tier_id).strip().lower()
        for ht in enabled_tiers:
            if ht["id"].lower() == key or ht["name"].lower() == key or f"{ht['stars']}_star" == key:
                return ht
        raise ValueError(f"Selected hotel category '{hotel_tier_id}' is not available for this tour.")
    if not enabled_tiers:
        raise ValueError("No enabled hotel categories are available for this tour.")
    return enabled_tiers[0]


def find_matching_tier(tiers: list[dict], pax: int) -> Optional[dict]:
    """Find the pax tier covering `pax`. Supports exact ranges and open-ended `maxPax=None`."""
    if pax < 1:
        return None
    for tier in tiers or []:
        min_p = int(tier["minPax"])
        max_p = tier.get("maxPax")
        if pax >= min_p and (max_p is None or pax <= int(max_p)):
            return tier
    return None


def suggest_default_tour_rooms(pax: int, config: dict) -> dict[str, int]:
    """Auto-suggest a valid room allocation for any `pax >= 1` respecting allowed room types."""
    if pax < 1 or not config.get("hasAccommodation", True):
        return {"single": 0, "double": 0, "triple": 0}

    allow_s = bool(config.get("allowSingle", True))
    allow_d = bool(config.get("allowDouble", True))
    allow_t = bool(config.get("allowTriple", True))

    if pax == 1:
        return {"single": 1, "double": 0, "triple": 0} if allow_s else {"single": 0, "double": 0, "triple": 0}

    if allow_d:
        if pax % 2 == 0:
            return {"single": 0, "double": pax // 2, "triple": 0}
        if allow_t and pax >= 3:
            return {"single": 0, "double": (pax - 3) // 2, "triple": 1}
        if allow_s:
            return {"single": 1, "double": (pax - 1) // 2, "triple": 0}

    if allow_t:
        for t in range(pax // 3, -1, -1):
            rem = pax - 3 * t
            if rem == 0:
                return {"single": 0, "double": 0, "triple": t}
            if allow_d and rem % 2 == 0:
                return {"single": 0, "double": rem // 2, "triple": t}
            if allow_s:
                return {"single": rem, "double": 0, "triple": t}

    if allow_s:
        return {"single": pax, "double": 0, "triple": 0}

    return {"single": 0, "double": 0, "triple": 0}


def calculate_tour_package_price(
    raw_config: Any,
    pax: int,
    rooms: Optional[dict[str, Any]] = None,
    *,
    hotel_tier_id: Optional[str] = None,
) -> TourPriceBreakdown:
    """Compute exact Tour Package pricing from normalized pricing_config, hotel star tier, pax, and room split."""
    config = normalize_tour_pricing_config(raw_config)
    if not config:
        raise ValueError("Tour package pricing tiers are not configured.")

    if not isinstance(pax, int) or pax < 1:
        raise ValueError("Number of travelers (pax) must be at least 1.")

    max_online = config.get("maxOnlinePax")
    if max_online is not None and pax > max_online:
        raise ValueError(f"Groups above {max_online} travelers require a custom quote.")

    active_hotel_tier = resolve_active_hotel_tier(config, hotel_tier_id)
    active_pax_tiers = active_hotel_tier["paxTiers"] if active_hotel_tier else config.get("paxTiers") or []
    if not active_pax_tiers:
        raise ValueError("Tour package pricing tiers are not configured.")

    tier = find_matching_tier(active_pax_tiers, pax)
    if tier is None:
        raise ValueError(f"No pricing tier configured for {pax} traveler(s). Please request a custom quote.")

    currency = config["currency"]
    has_accom = bool(config["hasAccommodation"])
    rate_pp = _money(_dec(tier["pricePerPerson"]))
    tier_inc_single = bool(tier.get("includesSingleRoom", False))
    single_supp_unit = _money(
        _dec(active_hotel_tier["singleSupplement"] if active_hotel_tier else config["singleSupplement"])
    )
    triple_red_unit = _money(
        _dec(active_hotel_tier["tripleReduction"] if active_hotel_tier else config["tripleReduction"])
    )

    if has_accom:
        if rooms is None:
            alloc = suggest_default_tour_rooms(pax, config)
        else:
            alloc = {
                "single": max(0, _int(rooms.get("single"), 0) or 0),
                "double": max(0, _int(rooms.get("double"), 0) or 0),
                "triple": max(0, _int(rooms.get("triple"), 0) or 0),
            }
        s_cnt, d_cnt, t_cnt = alloc["single"], alloc["double"], alloc["triple"]
        if s_cnt > 0 and not config["allowSingle"]:
            raise ValueError("Single rooms are not available for this tour.")
        if d_cnt > 0 and not config["allowDouble"]:
            raise ValueError("Double rooms are not available for this tour.")
        if t_cnt > 0 and not config["allowTriple"]:
            raise ValueError("Triple rooms are not available for this tour.")

        assigned_beds = s_cnt * 1 + d_cnt * 2 + t_cnt * 3
        if assigned_beds != pax:
            raise ValueError(
                f"Room capacity ({assigned_beds} guests) must match total travelers ({pax})."
            )
    else:
        alloc = {"single": 0, "double": 0, "triple": 0}
        s_cnt = d_cnt = t_cnt = 0

    base_subtotal = _money(rate_pp * pax)

    if not has_accom or (pax == 1 and tier_inc_single):
        single_supp_total = Decimal("0.00")
        triple_red_total = Decimal("0.00")
    else:
        single_supp_total = _money(single_supp_unit * s_cnt)
        triple_red_total = _money(triple_red_unit * (t_cnt * 3))

    subtotal = _money(base_subtotal + single_supp_total - triple_red_total)
    if subtotal < Decimal("0.00"):
        subtotal = Decimal("0.00")

    taxes = _money(subtotal * TAX_RATE)
    grand_total = _money(subtotal + taxes)
    per_person_before_tax = _money(subtotal / pax)
    per_person_with_tax = _money(grand_total / pax)

    return TourPriceBreakdown(
        currency=currency,
        pax=pax,
        hotel_tier_id=active_hotel_tier["id"] if active_hotel_tier else None,
        hotel_tier_name=active_hotel_tier["name"] if active_hotel_tier else None,
        hotel_tier_stars=active_hotel_tier["stars"] if active_hotel_tier else None,
        tier_min_pax=int(tier["minPax"]),
        tier_max_pax=tier.get("maxPax"),
        tier_label=str(tier.get("label") or ""),
        tier_rate_per_person=rate_pp,
        tier_includes_single_room=tier_inc_single,
        has_accommodation=has_accom,
        rooms=alloc,
        base_subtotal=base_subtotal,
        single_supplement_unit=single_supp_unit,
        single_supplement_total=single_supp_total,
        triple_reduction_unit=triple_red_unit,
        triple_reduction_total=triple_red_total,
        subtotal=subtotal,
        taxes=taxes,
        grand_total=grand_total,
        per_person_before_tax=per_person_before_tax,
        per_person_with_tax=per_person_with_tax,
    )
