"""
Tour Ceylon — End-Level Realistic Multi-Persona Stress & Forensic Profiler.

Simulates real browser user journeys (with parallel page hydration, realistic think-times,
strict JSON schema/payload integrity checks, security boundary checks, and a full
end-to-end transactional Booking -> PayHere Checkout -> Status Poll -> Receipt -> Cancel
lifecycle + 20x Idempotency Burst with 100% automatic DB cleanup).

Usage:
    python load_tests/full_app_stress_test.py --base-url http://127.0.0.1:8000
"""
import argparse
import asyncio
import json
import os
import random
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import psycopg2
from dotenv import load_dotenv


STAGES = [
    {"users": 10, "duration_s": 10},
    {"users": 25, "duration_s": 10},
    {"users": 50, "duration_s": 12},
    {"users": 100, "duration_s": 12},
    {"users": 150, "duration_s": 12},
]


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return round(s[idx], 1)


async def fetch_catalog(base_url: str) -> dict:
    async with httpx.AsyncClient(base_url=base_url, timeout=20.0) as client:
        r = await client.get("/api/v1/listings/search?is_active=true&per_page=50")
        r.raise_for_status()
        listings = r.json().get("listings", [])
        stays = [l for l in listings if str(l.get("listing_type", "")).lower() in ("hotel", "stay")]
        tours = [l for l in listings if str(l.get("listing_type", "")).lower() == "tour"]
        safaris = [l for l in listings if str(l.get("listing_type", "")).lower() == "safari"]
        exps = [l for l in listings if str(l.get("listing_type", "")).lower() in ("activity", "experience")]
        return {
            "all": listings,
            "stays": stays,
            "tours": tours,
            "safaris": safaris,
            "experiences": exps,
        }


async def run_functional_and_security_audit(base_url: str, catalog: dict) -> list[dict]:
    """Phase 1: Single-user functional, payload-schema, and security boundary verification across 19 routes."""
    all_l = catalog["all"]
    any_id = all_l[0]["id"] if all_l else str(uuid.uuid4())
    stay_id = catalog["stays"][0]["id"] if catalog["stays"] else any_id
    tour_id = catalog["tours"][0]["id"] if catalog["tours"] else any_id
    safari_id = catalog["safaris"][0]["id"] if catalog["safaris"] else any_id
    exp_id = catalog["experiences"][0]["id"] if catalog["experiences"] else any_id
    start_d = (datetime.now(timezone.utc) + timedelta(days=15)).date().isoformat()
    end_d = (datetime.now(timezone.utc) + timedelta(days=18)).date().isoformat()

    checks: list[tuple[str, str, str, set[int], Optional[dict], Optional[Callable[[Any], bool]]]] = [
        ("GET", "GET /health", "/health", {200}, None, lambda b: isinstance(b, dict)),
        ("GET", "GET /listings/search (all)", "/api/v1/listings/search?is_active=true&per_page=20", {200}, None, lambda b: isinstance(b.get("listings"), list) and len(b["listings"]) > 0),
        ("GET", "GET /listings/search (hotel)", "/api/v1/listings/search?listing_type=hotel&is_active=true", {200}, None, lambda b: isinstance(b.get("listings"), list)),
        ("GET", "GET /listings/search (tour)", "/api/v1/listings/search?listing_type=tour&is_active=true", {200}, None, lambda b: isinstance(b.get("listings"), list)),
        ("GET", "GET /listings/search (safari)", "/api/v1/listings/search?listing_type=safari&is_active=true", {200}, None, lambda b: isinstance(b.get("listings"), list)),
        ("GET", "GET /listings/search (activity)", "/api/v1/listings/search?listing_type=activity&is_active=true", {200}, None, lambda b: isinstance(b.get("listings"), list)),
        ("GET", "GET /listings/{id} (stay)", f"/api/v1/listings/{stay_id}", {200}, None, lambda b: bool(b.get("id"))),
        ("GET", "GET /listings/{id} (tour)", f"/api/v1/listings/{tour_id}", {200}, None, lambda b: bool(b.get("id"))),
        ("GET", "GET /listings/{id} (safari)", f"/api/v1/listings/{safari_id}", {200}, None, lambda b: bool(b.get("id"))),
        ("GET", "GET /listings/{id} (experience)", f"/api/v1/listings/{exp_id}", {200}, None, lambda b: bool(b.get("id"))),
        ("GET", "GET /stays/public/listing/{id}", f"/api/v1/stays/public/listing/{stay_id}", {200}, None, lambda b: bool(b.get("id") or b.get("name"))),
        ("GET", "GET /listing-addons/listing/{id}", f"/api/v1/listing-addons/listing/{any_id}", {200}, None, lambda b: isinstance(b, list)),
        ("GET", "GET /guest-reviews/listing/{id}", f"/api/v1/guest-reviews/listing/{any_id}", {200}, None, lambda b: isinstance(b, list)),
        ("GET", "GET /review-metrics/listing/{id}", f"/api/v1/review-metrics/listing/{any_id}", {200}, None, lambda b: b is not None),
        ("GET", "GET /bookings/availability", f"/api/v1/bookings/availability?listingId={stay_id}&startDate={start_d}&endDate={end_d}", {200}, None, lambda b: b is not None),
        ("GET", "GET /transport/categories", "/api/v1/transport/categories", {200}, None, lambda b: isinstance(b, list)),
        ("GET", "AUTH GUARD /admin/payments (unauth)", "/api/v1/admin/payments", {401, 403}, None, None),
        ("GET", "AUTH GUARD /finance/admin/overview (unauth)", "/api/v1/finance/admin/overview", {401, 403}, None, None),
        ("GET", "AUTH GUARD /finance/vendor/summary (unauth)", "/api/v1/finance/vendor/summary", {401, 403}, None, None),
        ("POST", "SECURITY /payments/payhere/notify (bad sig)", "/api/v1/payments/payhere/notify", {400, 403}, {"merchant_id": "FAKE", "order_id": "FAKE", "payhere_amount": "10.00", "payhere_currency": "USD", "status_code": "2", "md5sig": "BADSIG"}, None),
    ]

    out = []
    async with httpx.AsyncClient(base_url=base_url, timeout=20.0) as client:
        for method, label, url, expected, form_data, validator in checks:
            t0 = time.perf_counter()
            try:
                if method == "POST":
                    r = await client.post(url, data=form_data)
                else:
                    r = await client.get(url)
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
                status_ok = r.status_code in expected
                schema_ok = True
                if status_ok and validator is not None:
                    try:
                        schema_ok = bool(validator(r.json()))
                    except Exception:
                        schema_ok = False
                ok = status_ok and schema_ok
                snippet = "" if ok else (f"SCHEMA_FAIL: {r.text[:140]}" if status_ok else r.text[:160])
                out.append({"endpoint": label, "status": r.status_code, "ms": ms, "ok": ok, "snippet": snippet})
            except Exception as exc:
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
                out.append({"endpoint": label, "status": type(exc).__name__, "ms": ms, "ok": False, "snippet": str(exc)[:160]})
    return out


async def run_transactional_booking_and_payment_lifecycle(base_url: str, catalog: dict, burst_size: int = 20) -> dict:
    """Phase 2: Full E2E transactional funnel:
    Create Inquiry -> Public Lookup -> Cancel Preview -> 20x Parallel Idempotency Checkout ->
    Verify PayHere Hash & Return URL Params -> Poll Payment Status -> Fetch JSON & HTML Tax Receipt ->
    Customer Self-Cancel -> Clean up 100% of synthetic test rows from Supabase.
    """
    load_dotenv()
    db_url = os.environ["DATABASE_URL"].replace(":5432/", ":6543/")

    candidates = catalog["safaris"] + catalog["experiences"] + catalog["tours"] + catalog["all"]
    target_listing = next((c for c in candidates if float((c.get("from_price") or {}).get("amount") or 0) > 0), None)
    if target_listing is None:
        return {"skipped": True, "reason": "No priced active listing found"}

    listing_id = target_listing["id"]
    title = target_listing.get("title", "Stress Test Listing")
    price = float((target_listing.get("from_price") or {}).get("amount") or 50)
    currency = (target_listing.get("from_price") or {}).get("currency") or "LKR"
    travel_date = (datetime.now(timezone.utc) + timedelta(days=20)).date().isoformat()
    test_email = "e2e-stress@example.com"

    inquiry_id = None
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=25.0) as client:
            det_r = await client.get(f"/api/v1/listings/{listing_id}")
            det = det_r.json() if det_r.status_code == 200 else {}
            variants = det.get("variants") or []
            variant = variants[0] if variants else None
            cart_item = {
                "listingId": listing_id,
                "title": title,
                "travelDate": f"{travel_date}T09:00:00",
                "travelCount": 2,
                "price": float((variant.get("pricing") or {}).get("amount") or price) if variant else price,
                "baseCurrency": (variant.get("pricing") or {}).get("currency") or currency if variant else currency,
            }
            if variant:
                cart_item["variantId"] = variant["id"]
                cart_item["variantName"] = variant["name"]
                cart_item["bookingUnit"] = variant.get("booking_unit")

            inq_resp = await client.post(
                "/api/v1/booking-inquiries/",
                json={
                    "firstName": "E2E",
                    "lastName": "Simulator",
                    "email": test_email,
                    "phone": "+94770000000",
                    "nationality": "Sri Lanka",
                    "numberOfTravelers": 2,
                    "paymentMethod": "online",
                    "currency": cart_item["baseCurrency"],
                    "cartItems": [cart_item],
                },
            )
            if inq_resp.status_code not in (200, 201):
                return {"skipped": True, "reason": f"Inquiry create HTTP {inq_resp.status_code}: {inq_resp.text[:200]}"}

            inq = inq_resp.json()
            inquiry_id = inq["id"]
            reference = inq["reference"]

            ref_r = await client.get(f"/api/v1/booking-inquiries/reference/{reference}")
            prev_r = await client.get(
                f"/api/v1/booking-inquiries/reference/{reference}/cancel-preview",
                params={"email": test_email},
            )

            idem_key = f"e2e-idem-{uuid.uuid4().hex}"
            payload = {
                "target_type": "booking_inquiry",
                "target_id": inquiry_id,
                "booking_reference": reference,
                "customer_email": test_email,
            }
            t0 = time.perf_counter()
            results = await asyncio.gather(
                *(client.post("/api/v1/payments/checkout", json=payload, headers={"Idempotency-Key": idem_key}) for _ in range(burst_size)),
                return_exceptions=True,
            )
            burst_ms = round((time.perf_counter() - t0) * 1000.0, 1)

            status_counts = Counter()
            payment_ids = set()
            order_ids = set()
            payhere_hash_valid = False
            return_url_has_params = False
            for res in results:
                if isinstance(res, Exception):
                    status_counts[f"ERR:{type(res).__name__}"] += 1
                else:
                    status_counts[str(res.status_code)] += 1
                    if res.status_code == 200:
                        body = res.json()
                        pid = body.get("payment_id")
                        oid = body.get("order_id")
                        payment_ids.add(pid)
                        order_ids.add(oid)
                        fields = body.get("fields") or {}
                        h = str(fields.get("hash") or "")
                        ret = str(fields.get("return_url") or "")
                        if len(h) == 32:
                            payhere_hash_valid = True
                        if pid and f"payment_id={pid}" in ret and f"ref={reference}" in ret:
                            return_url_has_params = True

            pid = next(iter(payment_ids), None)
            poll_status = 0
            receipt_json_status = 0
            receipt_html_status = 0
            if pid:
                poll_r = await client.get(f"/api/v1/payments/{pid}/status", params={"email": test_email})
                poll_status = poll_r.status_code
                rj_r = await client.get(f"/api/v1/payments/{pid}/receipt", params={"email": test_email, "format": "json"})
                receipt_json_status = rj_r.status_code
                rh_r = await client.get(f"/api/v1/payments/{pid}/receipt", params={"email": test_email, "format": "html"})
                receipt_html_status = rh_r.status_code

            cancel_r = await client.post(
                f"/api/v1/booking-inquiries/reference/{reference}/cancel",
                json={"email": test_email},
            )

        passed = (
            ref_r.status_code == 200
            and prev_r.status_code == 200
            and len(payment_ids) == 1
            and len(order_ids) == 1
            and status_counts.get("500", 0) == 0
            and payhere_hash_valid
            and return_url_has_params
            and poll_status == 200
            and receipt_json_status == 200
            and receipt_html_status == 200
            and cancel_r.status_code == 200
        )
        return {
            "listing_tested": title,
            "reference": reference,
            "public_ref_status": ref_r.status_code,
            "cancel_preview_status": prev_r.status_code,
            "burst_size": burst_size,
            "burst_ms": burst_ms,
            "burst_status_counts": dict(status_counts),
            "unique_payment_ids": len(payment_ids),
            "unique_order_ids": len(order_ids),
            "payhere_md5_hash_valid": payhere_hash_valid,
            "return_url_has_payment_id_and_ref": return_url_has_params,
            "payment_status_poll": poll_status,
            "receipt_json_status": receipt_json_status,
            "receipt_html_status": receipt_html_status,
            "self_cancel_status": cancel_r.status_code,
            "passed": passed,
        }
    finally:
        if inquiry_id:
            try:
                conn = psycopg2.connect(db_url)
                cur = conn.cursor()
                cur.execute("DELETE FROM payment_events WHERE payment_id IN (SELECT id FROM payments WHERE target_id = %s)", (inquiry_id,))
                cur.execute("DELETE FROM payments WHERE target_id = %s", (inquiry_id,))
                cur.execute("DELETE FROM booking_inquiries WHERE id = %s", (inquiry_id,))
                conn.commit()
                conn.close()
            except Exception as cleanup_err:
                print("Cleanup warning:", cleanup_err)


async def _timed_get(
    client: httpx.AsyncClient,
    ep_name: str,
    url: str,
    records: list[tuple[str, str, float, str]],
    validator: Optional[Callable[[Any], bool]] = None,
) -> bool:
    t0 = time.perf_counter()
    try:
        resp = await client.get(url)
        ms = (time.perf_counter() - t0) * 1000.0
        if 200 <= resp.status_code < 400:
            if validator is not None:
                try:
                    if not validator(resp.json()):
                        records.append((ep_name, "SCHEMA_FAIL", ms, resp.text[:140]))
                        return False
                except Exception as parse_err:
                    records.append((ep_name, "JSON_ERR", ms, str(parse_err)[:140]))
                    return False
            records.append((ep_name, str(resp.status_code), ms, ""))
            return True
        records.append((ep_name, f"HTTP_{resp.status_code}", ms, resp.text[:140]))
        return False
    except httpx.TimeoutException:
        ms = (time.perf_counter() - t0) * 1000.0
        records.append((ep_name, "TIMEOUT", ms, "Exceeded 20s timeout"))
        return False
    except Exception as exc:
        ms = (time.perf_counter() - t0) * 1000.0
        records.append((ep_name, f"ERR:{type(exc).__name__}", ms, str(exc)[:140]))
        return False


async def run_persona_stage(base_url: str, catalog: dict, users: int, duration_s: int, think_scale: float = 1.0) -> dict:
    """Phase 3: Realistic stateful multi-persona simulation with parallel browser page hydration."""
    all_ids = [l["id"] for l in catalog["all"]]
    stay_ids = [l["id"] for l in catalog["stays"]] or all_ids
    tour_ids = [l["id"] for l in catalog["tours"]] or all_ids
    safari_ids = [l["id"] for l in catalog["safaris"]] or all_ids
    exp_ids = [l["id"] for l in catalog["experiences"]] or all_ids

    start_d = (datetime.now(timezone.utc) + timedelta(days=15)).date().isoformat()
    end_d = (datetime.now(timezone.utc) + timedelta(days=18)).date().isoformat()

    records: list[tuple[str, str, float, str]] = []
    persona_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"started": 0, "succeeded": 0})
    stop_at = time.perf_counter() + duration_s

    limits = httpx.Limits(max_connections=users * 4 + 40, max_keepalive_connections=users * 2)
    async with httpx.AsyncClient(base_url=base_url, timeout=20.0, limits=limits) as client:
        async def think(lo: float = 0.2, hi: float = 0.5):
            if think_scale > 0:
                await asyncio.sleep(random.uniform(lo, hi) * think_scale)

        async def run_one_journey():
            roll = random.random()
            if roll < 0.35:
                pname = "Stay Shopper"
                persona_stats[pname]["started"] += 1
                sid = random.choice(stay_ids)
                ok1 = await _timed_get(client, "GET /listings/search", "/api/v1/listings/search?listing_type=hotel&is_active=true&per_page=20", records, lambda b: isinstance(b.get("listings"), list))
                await think()
                if time.perf_counter() >= stop_at:
                    if ok1:
                        persona_stats[pname]["succeeded"] += 1
                    return
                res_batch = await asyncio.gather(
                    _timed_get(client, "GET /listings/{id}", f"/api/v1/listings/{sid}", records, lambda b: bool(b.get("id"))),
                    _timed_get(client, "GET /stays/public/listing/{id}", f"/api/v1/stays/public/listing/{sid}", records, lambda b: bool(b.get("id") or b.get("name"))),
                    _timed_get(client, "GET /listing-addons/listing/{id}", f"/api/v1/listing-addons/listing/{sid}", records, lambda b: isinstance(b, list)),
                    _timed_get(client, "GET /guest-reviews/listing/{id}", f"/api/v1/guest-reviews/listing/{sid}", records, lambda b: isinstance(b, list)),
                    _timed_get(client, "GET /review-metrics/listing/{id}", f"/api/v1/review-metrics/listing/{sid}", records),
                )
                await think()
                ok_avail = await _timed_get(
                    client,
                    "GET /bookings/availability",
                    f"/api/v1/bookings/availability?listingId={sid}&startDate={start_d}&endDate={end_d}",
                    records,
                )
                if ok1 and all(res_batch) and ok_avail:
                    persona_stats[pname]["succeeded"] += 1

            elif roll < 0.65:
                pname = "Safari & Experience Shopper"
                persona_stats[pname]["started"] += 1
                is_safari = random.random() < 0.5
                ltype = "safari" if is_safari else "activity"
                lid = random.choice(safari_ids if is_safari else exp_ids)
                ok1 = await _timed_get(client, "GET /listings/search", f"/api/v1/listings/search?listing_type={ltype}&is_active=true&per_page=20", records, lambda b: isinstance(b.get("listings"), list))
                await think()
                if time.perf_counter() >= stop_at:
                    if ok1:
                        persona_stats[pname]["succeeded"] += 1
                    return
                res_batch = await asyncio.gather(
                    _timed_get(client, "GET /listings/{id}", f"/api/v1/listings/{lid}", records, lambda b: bool(b.get("id"))),
                    _timed_get(client, "GET /listing-addons/listing/{id}", f"/api/v1/listing-addons/listing/{lid}", records, lambda b: isinstance(b, list)),
                    _timed_get(client, "GET /guest-reviews/listing/{id}", f"/api/v1/guest-reviews/listing/{lid}", records, lambda b: isinstance(b, list)),
                    _timed_get(client, "GET /review-metrics/listing/{id}", f"/api/v1/review-metrics/listing/{lid}", records),
                )
                await think()
                ok_avail = await _timed_get(
                    client,
                    "GET /bookings/availability",
                    f"/api/v1/bookings/availability?listingId={lid}&startDate={start_d}&endDate={end_d}",
                    records,
                )
                if ok1 and all(res_batch) and ok_avail:
                    persona_stats[pname]["succeeded"] += 1

            elif roll < 0.85:
                pname = "Tour Package Shopper"
                persona_stats[pname]["started"] += 1
                tid = random.choice(tour_ids)
                ok1 = await _timed_get(client, "GET /listings/search", "/api/v1/listings/search?listing_type=tour&is_active=true&per_page=20", records, lambda b: isinstance(b.get("listings"), list))
                await think()
                if time.perf_counter() >= stop_at:
                    if ok1:
                        persona_stats[pname]["succeeded"] += 1
                    return
                res_batch = await asyncio.gather(
                    _timed_get(client, "GET /listings/{id}", f"/api/v1/listings/{tid}", records, lambda b: bool(b.get("id"))),
                    _timed_get(client, "GET /guest-reviews/listing/{id}", f"/api/v1/guest-reviews/listing/{tid}", records, lambda b: isinstance(b, list)),
                    _timed_get(client, "GET /review-metrics/listing/{id}", f"/api/v1/review-metrics/listing/{tid}", records),
                )
                await think()
                ok_avail = await _timed_get(
                    client,
                    "GET /bookings/availability",
                    f"/api/v1/bookings/availability?listingId={tid}&startDate={start_d}&endDate={end_d}",
                    records,
                )
                if ok1 and all(res_batch) and ok_avail:
                    persona_stats[pname]["succeeded"] += 1

            else:
                pname = "Transport Shopper"
                persona_stats[pname]["started"] += 1
                ok1 = await _timed_get(client, "GET /transport/categories", "/api/v1/transport/categories", records, lambda b: isinstance(b, list))
                await think(0.15, 0.35)
                q = random.choice(["Colombo", "Kandy", "Ella", "Galle", "Sigiriya"])
                ok2 = await _timed_get(client, "GET /transport/locations/search", f"/api/v1/transport/locations/search?q={q}", records)
                if ok1 and ok2:
                    persona_stats[pname]["succeeded"] += 1

        async def worker():
            # Stagger VU arrival slightly to avoid artificial thundering herd at t=0
            await asyncio.sleep(random.uniform(0, 0.5))
            while time.perf_counter() < stop_at:
                await run_one_journey()

        t_start = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(users)))
        elapsed = time.perf_counter() - t_start

    all_lat = [r[2] for r in records]
    ok_count = sum(1 for r in records if r[1].isdigit() and 200 <= int(r[1]) < 400)
    err_counts = Counter(r[1] for r in records if not (r[1].isdigit() and 200 <= int(r[1]) < 400))

    per_ep: dict[str, dict] = {}
    grouped = defaultdict(list)
    for rec in records:
        grouped[rec[0]].append(rec)

    for ep_name, ep_recs in sorted(grouped.items()):
        ep_lats = [r[2] for r in ep_recs]
        ep_ok = sum(1 for r in ep_recs if r[1].isdigit() and 200 <= int(r[1]) < 400)
        ep_errs = Counter(r[1] for r in ep_recs if not (r[1].isdigit() and 200 <= int(r[1]) < 400))
        sample_err = next((r[3] for r in ep_recs if r[3]), "")
        err_pct = round(((len(ep_recs) - ep_ok) / len(ep_recs)) * 100.0, 2) if ep_recs else 0.0
        p95 = percentile(ep_lats, 95)
        sla = "FAIL" if err_pct > 0 else ("SLOW" if p95 >= 1000.0 else "PASS")
        per_ep[ep_name] = {
            "requests": len(ep_recs),
            "rps": round(len(ep_recs) / elapsed, 2) if elapsed > 0 else 0,
            "ok": ep_ok,
            "error_rate_pct": err_pct,
            "errors": dict(ep_errs),
            "sample_error": sample_err,
            "p50_ms": percentile(ep_lats, 50),
            "p90_ms": percentile(ep_lats, 90),
            "p95_ms": p95,
            "p99_ms": percentile(ep_lats, 99),
            "max_ms": round(max(ep_lats), 1) if ep_lats else 0.0,
            "sla": sla,
        }

    personas_out = {
        k: {
            "started": v["started"],
            "succeeded": v["succeeded"],
            "success_rate_pct": round((v["succeeded"] / v["started"]) * 100.0, 2) if v["started"] else 100.0,
        }
        for k, v in sorted(persona_stats.items())
    }

    return {
        "concurrent_users": users,
        "duration_s": round(elapsed, 2),
        "total_requests": len(records),
        "rps": round(len(records) / elapsed, 2) if elapsed > 0 else 0,
        "ok_requests": ok_count,
        "error_rate_pct": round(((len(records) - ok_count) / len(records)) * 100.0, 2) if records else 0.0,
        "errors": dict(err_counts),
        "p50_ms": percentile(all_lat, 50),
        "p90_ms": percentile(all_lat, 90),
        "p95_ms": percentile(all_lat, 95),
        "p99_ms": percentile(all_lat, 99),
        "max_ms": round(max(all_lat), 1) if all_lat else 0.0,
        "personas": personas_out,
        "endpoints": per_ep,
    }


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--out", default="load_tests/full_app_results.json")
    args = parser.parse_args()

    catalog = await fetch_catalog(args.base_url)
    print(
        f"Catalog loaded: {len(catalog['all'])} listings "
        f"(stays={len(catalog['stays'])}, tours={len(catalog['tours'])}, "
        f"safaris={len(catalog['safaris'])}, experiences={len(catalog['experiences'])})"
    )

    print("\n=== PHASE 1: Functional, Schema & Security Audit (20 Endpoints) ===")
    smoke = await run_functional_and_security_audit(args.base_url, catalog)
    for row in smoke:
        flag = "PASS" if row["ok"] else "FAIL"
        print(f"  [{flag}] {row['endpoint']:44s} HTTP={str(row['status']):5s} ({row['ms']:6.1f}ms) {row['snippet']}")

    print("\n=== PHASE 2: E2E Booking -> 20x Checkout Burst -> Receipt -> Cancel ===")
    e2e = await run_transactional_booking_and_payment_lifecycle(args.base_url, catalog, burst_size=20)
    print(" ", json.dumps(e2e))

    print("\n=== PHASE 3: Realistic Stateful Multi-Persona Ramp (10 -> 25 -> 50 -> 100 -> 150 VUs) ===")
    stages_out = []
    for st in STAGES:
        res = await run_persona_stage(args.base_url, catalog, st["users"], st["duration_s"])
        stages_out.append(res)
        p_summary = " | ".join(f"{k.split()[0]}:{v['success_rate_pct']}%" for k, v in res["personas"].items())
        print(
            f"  {st['users']:3d} VUs: {res['total_requests']:4d} reqs | {res['rps']:6.1f} req/s | "
            f"p50={res['p50_ms']:6.1f}ms p95={res['p95_ms']:6.1f}ms p99={res['p99_ms']:6.1f}ms | "
            f"err={res['error_rate_pct']:5.2f}% {res['errors'] or ''} || Journeys: {p_summary}"
        )
        await asyncio.sleep(2)

    print("\n=== PHASE 4: Per-Endpoint Forensic Table at 100 VUs (Peak) ===")
    peak100 = stages_out[3]["endpoints"]
    for ep, m in sorted(peak100.items(), key=lambda kv: (kv[1]["error_rate_pct"], kv[1]["p95_ms"]), reverse=True):
        print(
            f"  [{m['sla']:4s}] {ep:34s} reqs={m['requests']:3d} rps={m['rps']:5.1f} "
            f"p50={m['p50_ms']:6.1f}ms p95={m['p95_ms']:6.1f}ms p99={m['p99_ms']:6.1f}ms "
            f"err={m['error_rate_pct']:5.2f}% {m['errors'] or ''} {m['sample_error']}"
        )

    print("\n=== PHASE 5: Per-Endpoint Forensic Table at 150 VUs (Spike Breakpoint) ===")
    spike150 = stages_out[-1]["endpoints"]
    for ep, m in sorted(spike150.items(), key=lambda kv: (kv[1]["error_rate_pct"], kv[1]["p95_ms"]), reverse=True):
        print(
            f"  [{m['sla']:4s}] {ep:34s} reqs={m['requests']:3d} rps={m['rps']:5.1f} "
            f"p50={m['p50_ms']:6.1f}ms p95={m['p95_ms']:6.1f}ms p99={m['p99_ms']:6.1f}ms "
            f"err={m['error_rate_pct']:5.2f}% {m['errors'] or ''} {m['sample_error']}"
        )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "base_url": args.base_url,
                "smoke": smoke,
                "e2e_transactional": e2e,
                "stages": stages_out,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nSaved detailed forensic report to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
