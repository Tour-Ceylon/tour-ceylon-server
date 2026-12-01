"""
Tour Ceylon API Stress & Breakpoint Load Test.

Runs a staged concurrency ramp (5 -> 15 -> 30 -> 60 -> 100 concurrent virtual users)
against the live FastAPI server, plus a 20-way simultaneous Idempotency-Key burst test
on POST /api/v1/payments/checkout, and writes a JSON summary for reporting.

Usage:
    python load_tests/stress_test.py --base-url http://127.0.0.1:8000 --out results.json
"""
import argparse
import asyncio
import json
import os
import random
import statistics
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg2
from dotenv import load_dotenv


STAGES = [
    {"users": 5, "duration_s": 8},
    {"users": 10, "duration_s": 8},
    {"users": 15, "duration_s": 10},
    {"users": 25, "duration_s": 10},
    {"users": 50, "duration_s": 10},
]


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return round(s[idx], 1)


async def fetch_sample_listings(base_url: str) -> list[dict]:
    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
        r = await client.get("/api/v1/listings/search?is_active=true&per_page=20")
        r.raise_for_status()
        return r.json().get("listings", [])


async def run_stage(base_url: str, listings: list[dict], users: int, duration_s: int) -> dict:
    listing_ids = [l["id"] for l in listings]
    stay_ids = [l["id"] for l in listings if l.get("listing_type") == "hotel"] or listing_ids

    endpoints = [
        ("GET /listings/search", 40, lambda: "/api/v1/listings/search?is_active=true&per_page=20"),
        ("GET /listings/{id}", 30, lambda: f"/api/v1/listings/{random.choice(listing_ids)}"),
        (
            "GET /bookings/availability",
            20,
            lambda: f"/api/v1/bookings/availability?listing_id={random.choice(stay_ids)}&start_date=2026-12-15&end_date=2026-12-18",
        ),
        ("GET /health", 10, lambda: "/health"),
    ]
    names = [e[0] for e in endpoints]
    weights = [e[1] for e in endpoints]
    url_makers = {e[0]: e[2] for e in endpoints}

    records: list[tuple[str, int | str, float]] = []
    stop_at = time.perf_counter() + duration_s

    limits = httpx.Limits(max_connections=users + 20, max_keepalive_connections=users)
    async with httpx.AsyncClient(base_url=base_url, timeout=20.0, limits=limits) as client:
        async def worker():
            while time.perf_counter() < stop_at:
                name = random.choices(names, weights=weights, k=1)[0]
                url = url_makers[name]()
                t0 = time.perf_counter()
                try:
                    resp = await client.get(url)
                    ms = (time.perf_counter() - t0) * 1000.0
                    records.append((name, resp.status_code, ms))
                except httpx.TimeoutException:
                    ms = (time.perf_counter() - t0) * 1000.0
                    records.append((name, "TIMEOUT", ms))
                except Exception as exc:
                    ms = (time.perf_counter() - t0) * 1000.0
                    records.append((name, f"ERR:{type(exc).__name__}", ms))

        t_start = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(users)))
        elapsed = time.perf_counter() - t_start

    all_lat = [r[2] for r in records]
    ok_count = sum(1 for r in records if isinstance(r[1], int) and 200 <= r[1] < 400)
    err_counts = Counter(str(r[1]) for r in records if not (isinstance(r[1], int) and 200 <= r[1] < 400))

    per_ep: dict[str, dict] = {}
    grouped = defaultdict(list)
    for rec in records:
        grouped[rec[0]].append(rec)

    for ep_name, ep_recs in grouped.items():
        ep_lats = [r[2] for r in ep_recs]
        ep_ok = sum(1 for r in ep_recs if isinstance(r[1], int) and 200 <= r[1] < 400)
        ep_errs = Counter(str(r[1]) for r in ep_recs if not (isinstance(r[1], int) and 200 <= r[1] < 400))
        per_ep[ep_name] = {
            "requests": len(ep_recs),
            "rps": round(len(ep_recs) / elapsed, 2) if elapsed > 0 else 0,
            "ok": ep_ok,
            "error_rate_pct": round(((len(ep_recs) - ep_ok) / len(ep_recs)) * 100.0, 2) if ep_recs else 0.0,
            "errors": dict(ep_errs),
            "p50_ms": percentile(ep_lats, 50),
            "p95_ms": percentile(ep_lats, 95),
            "p99_ms": percentile(ep_lats, 99),
            "max_ms": round(max(ep_lats), 1) if ep_lats else 0.0,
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
        "p95_ms": percentile(all_lat, 95),
        "p99_ms": percentile(all_lat, 99),
        "max_ms": round(max(all_lat), 1) if all_lat else 0.0,
        "endpoints": per_ep,
    }


async def run_idempotency_burst_test(base_url: str, listings: list[dict], burst_size: int = 20) -> dict:
    """Create one temporary inquiry, fire N simultaneous checkout calls with the same Idempotency-Key, then clean up."""
    load_dotenv()
    db_url = os.environ["DATABASE_URL"].replace(":5432/", ":6543/")

    # Pick a low-price safari/experience/tour listing so pricing works cleanly
    target_listing = next((l for l in listings if l.get("listing_type") in ("safari", "experience", "tour")), listings[0])
    listing_id = target_listing["id"]
    title = target_listing.get("title", "Load Test Listing")
    price = float((target_listing.get("from_price") or {}).get("amount") or 50)
    currency = (target_listing.get("from_price") or {}).get("currency") or "USD"

    inquiry_id = None
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=20.0) as client:
            inq_resp = await client.post(
                "/api/v1/booking-inquiries/",
                json={
                    "firstName": "Load",
                    "lastName": "Tester",
                    "email": "loadtest@example.com",
                    "phone": "+94770000000",
                    "nationality": "Sri Lanka",
                    "numberOfTravelers": 1,
                    "paymentMethod": "online",
                    "currency": currency,
                    "cartItems": [
                        {
                            "listingId": listing_id,
                            "title": title,
                            "travelDate": "2026-12-20T09:00:00",
                            "travelCount": 1,
                            "price": price,
                            "baseCurrency": currency,
                        }
                    ],
                },
            )
            if inq_resp.status_code not in (200, 201):
                return {"skipped": True, "reason": f"Could not create test inquiry: HTTP {inq_resp.status_code} {inq_resp.text[:200]}"}

            inq = inq_resp.json()
            inquiry_id = inq["id"]
            reference = inq["reference"]
            idem_key = f"loadtest-idem-{uuid.uuid4().hex}"

            payload = {
                "target_type": "booking_inquiry",
                "target_id": inquiry_id,
                "booking_reference": reference,
                "customer_email": "loadtest@example.com",
            }
            headers = {"Idempotency-Key": idem_key}

            t0 = time.perf_counter()
            results = await asyncio.gather(
                *(client.post("/api/v1/payments/checkout", json=payload, headers=headers) for _ in range(burst_size)),
                return_exceptions=True,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        status_counts = Counter()
        payment_ids = set()
        order_ids = set()
        for res in results:
            if isinstance(res, Exception):
                status_counts[f"ERR:{type(res).__name__}"] += 1
            else:
                status_counts[str(res.status_code)] += 1
                if res.status_code == 200:
                    body = res.json()
                    payment_ids.add(body.get("payment_id"))
                    order_ids.add(body.get("order_id"))

        return {
            "burst_size": burst_size,
            "elapsed_ms": elapsed_ms,
            "status_counts": dict(status_counts),
            "unique_payment_ids": len(payment_ids),
            "unique_order_ids": len(order_ids),
            "passed": len(payment_ids) == 1 and len(order_ids) == 1 and status_counts.get("500", 0) == 0,
        }
    finally:
        # Clean up temporary load-test rows so Supabase stays clean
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


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--out", default="load_test_results.json")
    args = parser.parse_args()

    listings = await fetch_sample_listings(args.base_url)
    print(f"Loaded {len(listings)} active listings.")

    print("-> Running 20-way concurrent Idempotency-Key burst test (on clean pool)...")
    idem_result = await run_idempotency_burst_test(args.base_url, listings, burst_size=20)
    print("   Idempotency burst:", idem_result)

    print("Starting staged ramp test...")
    stage_results = []
    for stage in STAGES:
        print(f"-> Running stage: {stage['users']} concurrent users for {stage['duration_s']}s...")
        res = await run_stage(args.base_url, listings, stage["users"], stage["duration_s"])
        stage_results.append(res)
        print(
            f"   {res['total_requests']} reqs | {res['rps']} req/s | "
            f"p50={res['p50_ms']}ms p95={res['p95_ms']}ms p99={res['p99_ms']}ms | "
            f"err={res['error_rate_pct']}% {res['errors']}"
        )
        await asyncio.sleep(3)

    output = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "base_url": args.base_url,
        "stages": stage_results,
        "idempotency_burst": idem_result,
    }
    Path(args.out).write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(f"Saved results to {args.out}")


if __name__ == "__main__":
    asyncio.run(main())
