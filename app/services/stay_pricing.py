"""Pure Decimal helpers for Stay room effective pricing (room discounts + rate plans)."""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

CENT = Decimal("0.01")
MIN_ROOM_PRICE = Decimal("1.00")
MAX_NON_REFUNDABLE_DISCOUNT = Decimal("50")
_NR_DISCOUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*(?:early-bird\s*)?discount", re.IGNORECASE)


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value).strip())
    except Exception:
        return None


def parse_non_refundable_discount_percent(policies: dict | None) -> Decimal:
    """Extract the non-refundable discount percentage (0..50) from StayProperty.policies."""
    if not isinstance(policies, dict):
        return Decimal("0")

    rate_plans = policies.get("ratePlans") or policies.get("rate_plans")
    sources = [rate_plans, policies] if isinstance(rate_plans, dict) else [policies]

    for src in sources:
        for key in ("nonRefundableDiscountPercent", "non_refundable_discount_percent"):
            raw = src.get(key)
            dec = _to_decimal(raw)
            if dec is not None:
                return min(max(dec, Decimal("0")), MAX_NON_REFUNDABLE_DISCOUNT)

    for src in sources:
        for key in (
            "nonRefundablePolicy",
            "non_refundable_policy",
            "nonRefundablePriceNote",
            "non_refundable_price_note",
        ):
            text = src.get(key)
            if isinstance(text, str) and text.strip():
                match = _NR_DISCOUNT_RE.search(text)
                if match:
                    dec = _to_decimal(match.group(1))
                    if dec is not None:
                        return min(max(dec, Decimal("0")), MAX_NON_REFUNDABLE_DISCOUNT)

    return Decimal("0")


def compute_effective_stay_room_price(
    base_price: Any,
    discounts: list[dict[str, Any]] | None = None,
    rate_plan: str | None = "standard",
    policies: dict[str, Any] | None = None,
) -> tuple[Decimal, Decimal, dict[str, Any]]:
    """Compute effective nightly price for a StayRoomType after active room discounts and rate plan.

    Returns ``(effective_price, original_base_price, breakdown_dict)`` rounded with ROUND_HALF_UP to 2 decimals.
    """
    raw_base = _to_decimal(base_price)
    original_base = _money(raw_base) if raw_base is not None and raw_base > Decimal("0") else Decimal("0.00")
    normalized_plan = str(rate_plan or "standard").strip().lower() or "standard"

    if original_base <= Decimal("0.00"):
        return (
            Decimal("0.00"),
            Decimal("0.00"),
            {
                "base_price": "0.00",
                "effective_price": "0.00",
                "discount_total": "0.00",
                "rate_plan": normalized_plan,
                "non_refundable_discount_percent": "0",
                "applied_discounts": [],
            },
        )

    current = original_base
    applied: list[dict[str, Any]] = []

    for disc in discounts or []:
        if not isinstance(disc, dict):
            continue
        if disc.get("isActive") is False or disc.get("is_active") is False or disc.get("active") is False:
            continue

        val = _to_decimal(disc.get("value"))
        if val is None or val <= Decimal("0"):
            continue

        d_type = str(disc.get("type") or disc.get("discountType") or "percentage").strip().lower()
        label = str(disc.get("label") or "").strip()

        if d_type in ("percentage", "percent", "pct"):
            pct = min(max(val, Decimal("0")), Decimal("100"))
            reduction = current * (pct / Decimal("100"))
            next_price = max(MIN_ROOM_PRICE, current - reduction)
            actual_reduction = current - next_price
            current = next_price
            applied.append(
                {
                    "label": label or f"{pct}% off",
                    "type": "percentage",
                    "value": float(pct),
                    "reduction": str(_money(actual_reduction)),
                }
            )
        elif d_type in ("flat", "fixed", "amount"):
            next_price = max(MIN_ROOM_PRICE, current - val)
            actual_reduction = current - next_price
            current = next_price
            applied.append(
                {
                    "label": label or "Flat discount",
                    "type": "flat",
                    "value": float(val),
                    "reduction": str(_money(actual_reduction)),
                }
            )

    nr_pct = Decimal("0")
    if normalized_plan == "non_refundable":
        nr_pct = parse_non_refundable_discount_percent(policies)
        if nr_pct > Decimal("0"):
            nr_reduction = current * (nr_pct / Decimal("100"))
            next_price = max(MIN_ROOM_PRICE, current - nr_reduction)
            actual_reduction = current - next_price
            current = next_price
            applied.append(
                {
                    "label": f"Non-refundable ({nr_pct}%)",
                    "type": "non_refundable",
                    "value": float(nr_pct),
                    "reduction": str(_money(actual_reduction)),
                }
            )

    effective = _money(current)
    discount_total = _money(max(Decimal("0.00"), original_base - effective))

    breakdown = {
        "base_price": str(original_base),
        "effective_price": str(effective),
        "discount_total": str(discount_total),
        "rate_plan": normalized_plan,
        "non_refundable_discount_percent": str(nr_pct),
        "applied_discounts": applied,
    }
    return effective, original_base, breakdown
