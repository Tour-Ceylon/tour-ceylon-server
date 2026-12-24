/**
 * Tour Ceylon — End-Level Realistic Multi-Persona Stress Test (Grafana k6)
 *
 * Simulates real tourist sessions matching tour-ceylon-client's exact parallel API hydration:
 *   - Stay Shopper (35%): Search hotels -> Parallel Detail+Stay+AddOns+Reviews+Metrics -> Live Availability
 *   - Safari & Experience Shopper (30%): Search safari/activity -> Parallel Detail+AddOns+Reviews+Metrics -> Availability
 *   - Tour Package Shopper (20%): Search tours -> Parallel Detail+AddOns+Reviews+Metrics -> Availability
 *   - Transport Shopper (15%): Vehicle Categories -> Location Autocomplete Searches
 *
 * Install k6 on Windows:
 *   winget install Grafana.k6 --source winget
 *
 * Run against local or staging server:
 *   k6 run -e BASE_URL=http://127.0.0.1:8000 load_tests/k6_full_app.js
 *   k6 run -e BASE_URL=https://your-staging-api.example.com load_tests/k6_full_app.js
 */
import http from "k6/http";
import { check, group, sleep } from "k6";
import { Trend, Rate, Counter } from "k6/metrics";

const BASE_URL = (__ENV.BASE_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");

const tSearch = new Trend("ep_listings_search_ms", true);
const tDetail = new Trend("ep_listing_detail_ms", true);
const tStay = new Trend("ep_stay_public_ms", true);
const tAddons = new Trend("ep_addons_ms", true);
const tReviews = new Trend("ep_reviews_ms", true);
const tMetrics = new Trend("ep_metrics_ms", true);
const tAvail = new Trend("ep_availability_ms", true);
const tTransport = new Trend("ep_transport_ms", true);

const journeySuccess = new Rate("journey_success_rate");
const payloadValidRate = new Rate("payload_integrity_rate");
const failedReqs = new Counter("failed_requests_total");

export const options = {
  stages: [
    { duration: "15s", target: 10 },  // warm-up
    { duration: "20s", target: 25 },  // normal traffic
    { duration: "20s", target: 50 },  // busy traffic
    { duration: "20s", target: 100 }, // peak traffic
    { duration: "15s", target: 150 }, // spike / breakpoint probe
    { duration: "10s", target: 0 },   // cool-down
  ],
  thresholds: {
    http_req_failed: ["rate<0.01"],          // < 1% HTTP errors
    payload_integrity_rate: ["rate>0.99"],   // > 99% valid JSON schemas
    journey_success_rate: ["rate>0.98"],     // > 98% end-to-end journeys succeed
    ep_listings_search_ms: ["p(95)<1500"],
    ep_listing_detail_ms: ["p(95)<1500"],
    ep_stay_public_ms: ["p(95)<1500"],
    ep_availability_ms: ["p(95)<2000"],
  },
};

export function setup() {
  const res = http.get(`${BASE_URL}/api/v1/listings/search?is_active=true&per_page=50`);
  check(res, { "setup fetched catalog": (r) => r.status === 200 });
  const listings = (res.json("listings") || []).map((l) => ({
    id: l.id,
    type: String(l.listing_type || "").toLowerCase(),
  }));
  const stays = listings.filter((l) => l.type === "hotel" || l.type === "stay").map((l) => l.id);
  const tours = listings.filter((l) => l.type === "tour").map((l) => l.id);
  const safaris = listings.filter((l) => l.type === "safari").map((l) => l.id);
  const experiences = listings.filter((l) => l.type === "activity" || l.type === "experience").map((l) => l.id);
  const all = listings.map((l) => l.id);

  return {
    all,
    stays: stays.length ? stays : all,
    tours: tours.length ? tours : all,
    safaris: safaris.length ? safaris : all,
    experiences: experiences.length ? experiences : all,
  };
}

function pick(arr) {
  return arr[Math.floor(Math.random() * arr.length)];
}

function think(minS = 0.25, maxS = 0.65) {
  sleep(minS + Math.random() * (maxS - minS));
}

function verifyJson(res, label, validator) {
  let ok = res.status === 200;
  if (ok && validator) {
    try {
      const body = res.json();
      ok = Boolean(validator(body));
    } catch (_) {
      ok = false;
    }
  }
  const passed = check(res, { [`${label} valid`]: () => ok });
  payloadValidRate.add(passed);
  if (!passed) failedReqs.add(1);
  return passed;
}

export default function (data) {
  if (!data.all || data.all.length === 0) return;

  const roll = Math.random();
  let journeyOk = true;

  if (roll < 0.35) {
    // Persona A: Stay Shopper (35%)
    const stayId = pick(data.stays);
    group("Persona A: Stay Shopper", () => {
      const rSearch = http.get(`${BASE_URL}/api/v1/listings/search?listing_type=hotel&is_active=true&per_page=20`, {
        tags: { endpoint: "GET /listings/search", persona: "stay" },
      });
      tSearch.add(rSearch.timings.duration);
      journeyOk = verifyJson(rSearch, "stay search", (b) => Array.isArray(b.listings)) && journeyOk;
      think();

      const batch = http.batch([
        ["GET", `${BASE_URL}/api/v1/listings/${stayId}`, null, { tags: { endpoint: "GET /listings/{id}" } }],
        ["GET", `${BASE_URL}/api/v1/stays/public/listing/${stayId}`, null, { tags: { endpoint: "GET /stays/public/listing/{id}" } }],
        ["GET", `${BASE_URL}/api/v1/listing-addons/listing/${stayId}`, null, { tags: { endpoint: "GET /listing-addons" } }],
        ["GET", `${BASE_URL}/api/v1/guest-reviews/listing/${stayId}`, null, { tags: { endpoint: "GET /guest-reviews" } }],
        ["GET", `${BASE_URL}/api/v1/review-metrics/listing/${stayId}`, null, { tags: { endpoint: "GET /review-metrics" } }],
      ]);
      tDetail.add(batch[0].timings.duration);
      tStay.add(batch[1].timings.duration);
      tAddons.add(batch[2].timings.duration);
      tReviews.add(batch[3].timings.duration);
      tMetrics.add(batch[4].timings.duration);

      journeyOk = verifyJson(batch[0], "stay listing detail", (b) => b && b.id) && journeyOk;
      journeyOk = verifyJson(batch[1], "stay public detail", (b) => b && (b.id || b.name)) && journeyOk;
      journeyOk = verifyJson(batch[2], "stay addons", (b) => Array.isArray(b)) && journeyOk;
      journeyOk = verifyJson(batch[3], "stay reviews", (b) => Array.isArray(b)) && journeyOk;
      journeyOk = verifyJson(batch[4], "stay metrics", (b) => b !== null) && journeyOk;
      think();

      const rAvail = http.get(
        `${BASE_URL}/api/v1/bookings/availability?listingId=${stayId}&startDate=2027-01-10&endDate=2027-01-13`,
        { tags: { endpoint: "GET /bookings/availability", persona: "stay" } }
      );
      tAvail.add(rAvail.timings.duration);
      journeyOk = verifyJson(rAvail, "stay availability", (b) => b !== null) && journeyOk;
    });
  } else if (roll < 0.65) {
    // Persona B: Safari & Experience Shopper (30%)
    const isSafari = Math.random() < 0.5;
    const ltype = isSafari ? "safari" : "activity";
    const lid = pick(isSafari ? data.safaris : data.experiences);
    group("Persona B: Safari & Experience Shopper", () => {
      const rSearch = http.get(`${BASE_URL}/api/v1/listings/search?listing_type=${ltype}&is_active=true&per_page=20`, {
        tags: { endpoint: "GET /listings/search", persona: ltype },
      });
      tSearch.add(rSearch.timings.duration);
      journeyOk = verifyJson(rSearch, `${ltype} search`, (b) => Array.isArray(b.listings)) && journeyOk;
      think();

      const batch = http.batch([
        ["GET", `${BASE_URL}/api/v1/listings/${lid}`, null, { tags: { endpoint: "GET /listings/{id}" } }],
        ["GET", `${BASE_URL}/api/v1/listing-addons/listing/${lid}`, null, { tags: { endpoint: "GET /listing-addons" } }],
        ["GET", `${BASE_URL}/api/v1/guest-reviews/listing/${lid}`, null, { tags: { endpoint: "GET /guest-reviews" } }],
        ["GET", `${BASE_URL}/api/v1/review-metrics/listing/${lid}`, null, { tags: { endpoint: "GET /review-metrics" } }],
      ]);
      tDetail.add(batch[0].timings.duration);
      tAddons.add(batch[1].timings.duration);
      tReviews.add(batch[2].timings.duration);
      tMetrics.add(batch[3].timings.duration);
      journeyOk = verifyJson(batch[0], `${ltype} detail`, (b) => b && b.id) && journeyOk;
      journeyOk = verifyJson(batch[1], `${ltype} addons`, (b) => Array.isArray(b)) && journeyOk;
      think();

      const rAvail = http.get(
        `${BASE_URL}/api/v1/bookings/availability?listingId=${lid}&startDate=2027-01-15&endDate=2027-01-16`,
        { tags: { endpoint: "GET /bookings/availability", persona: ltype } }
      );
      tAvail.add(rAvail.timings.duration);
      journeyOk = verifyJson(rAvail, `${ltype} availability`, (b) => b !== null) && journeyOk;
    });
  } else if (roll < 0.85) {
    // Persona C: Tour Package Shopper (20%)
    const tourId = pick(data.tours);
    group("Persona C: Tour Package Shopper", () => {
      const rSearch = http.get(`${BASE_URL}/api/v1/listings/search?listing_type=tour&is_active=true&per_page=20`, {
        tags: { endpoint: "GET /listings/search", persona: "tour" },
      });
      tSearch.add(rSearch.timings.duration);
      journeyOk = verifyJson(rSearch, "tour search", (b) => Array.isArray(b.listings)) && journeyOk;
      think();

      const batch = http.batch([
        ["GET", `${BASE_URL}/api/v1/listings/${tourId}`, null, { tags: { endpoint: "GET /listings/{id}" } }],
        ["GET", `${BASE_URL}/api/v1/guest-reviews/listing/${tourId}`, null, { tags: { endpoint: "GET /guest-reviews" } }],
        ["GET", `${BASE_URL}/api/v1/review-metrics/listing/${tourId}`, null, { tags: { endpoint: "GET /review-metrics" } }],
      ]);
      tDetail.add(batch[0].timings.duration);
      tReviews.add(batch[1].timings.duration);
      tMetrics.add(batch[2].timings.duration);
      journeyOk = verifyJson(batch[0], "tour detail", (b) => b && b.id) && journeyOk;
      think();

      const rAvail = http.get(
        `${BASE_URL}/api/v1/bookings/availability?listingId=${tourId}&startDate=2027-02-01&endDate=2027-02-07`,
        { tags: { endpoint: "GET /bookings/availability", persona: "tour" } }
      );
      tAvail.add(rAvail.timings.duration);
      journeyOk = verifyJson(rAvail, "tour availability", (b) => b !== null) && journeyOk;
    });
  } else {
    // Persona D: Transport / Transfer Shopper (15%)
    group("Persona D: Transport Shopper", () => {
      const rCat = http.get(`${BASE_URL}/api/v1/transport/categories`, {
        tags: { endpoint: "GET /transport/categories", persona: "transport" },
      });
      tTransport.add(rCat.timings.duration);
      journeyOk = verifyJson(rCat, "transport categories", (b) => Array.isArray(b)) && journeyOk;
      think(0.15, 0.35);

      const q = pick(["Colombo", "Kandy", "Ella", "Galle", "Sigiriya"]);
      const rLoc = http.get(`${BASE_URL}/api/v1/transport/locations/search?q=${encodeURIComponent(q)}`, {
        tags: { endpoint: "GET /transport/locations/search", persona: "transport" },
      });
      tTransport.add(rLoc.timings.duration);
      journeyOk = verifyJson(rLoc, "transport location search", (b) => b !== null) && journeyOk;
    });
  }

  journeySuccess.add(journeyOk);
}

export function handleSummary(data) {
  return {
    "load_tests/k6_summary.json": JSON.stringify(data, null, 2),
  };
}
