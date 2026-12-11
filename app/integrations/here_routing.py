import os
from typing import Dict, Optional, Tuple
import httpx


class HereRoutingService:
    """HERE Routing API v8 (250,000 free transactions/month, no credit card required)."""

    def __init__(self):
        self.router_url = "https://router.hereapi.com/v8/routes"
        self.geocode_url = "https://geocode.search.hereapi.com/v1/geocode"

    @property
    def api_key(self) -> Optional[str]:
        return os.getenv("HERE_API_KEY")

    async def geocode(self, query: str) -> Optional[Tuple[float, float]]:
        """Resolve a Sri Lanka place name/address to (lat, lng) using HERE Geocoding API."""
        key = self.api_key
        if not key or not query or not query.strip():
            return None

        params = {
            "q": query.strip(),
            "in": "countryCode:LKA",
            "limit": 1,
            "apiKey": key,
        }
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                response = await client.get(self.geocode_url, params=params)
                if response.status_code == 200:
                    items = response.json().get("items") or []
                    if items and items[0].get("position"):
                        pos = items[0]["position"]
                        return (float(pos["lat"]), float(pos["lng"]))
        except Exception as e:
            print(f"HERE Geocode error: {e}")
        return None

    async def get_route_by_coordinates(
        self,
        origin: Tuple[float, float],
        destination: Tuple[float, float],
    ) -> Optional[Dict]:
        """Compute driving distance & duration using HERE Routing API v8."""
        key = self.api_key
        if not key:
            return None

        origin_lat, origin_lng = origin
        dest_lat, dest_lng = destination

        params = {
            "transportMode": "car",
            "origin": f"{origin_lat},{origin_lng}",
            "destination": f"{dest_lat},{dest_lng}",
            "return": "summary",
            "apiKey": key,
        }

        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.get(self.router_url, params=params)
                if response.status_code == 200:
                    routes = response.json().get("routes") or []
                    if routes:
                        sections = routes[0].get("sections") or []
                        if sections:
                            summary = sections[0].get("summary") or {}
                            meters = float(summary.get("length", 0))
                            seconds = int(summary.get("duration", 0))
                            if meters > 0:
                                distance_km = round(meters / 1000.0, 2)
                                duration_minutes = max(1, int(round(seconds / 60.0)))
                                return {
                                    "distance_km": distance_km,
                                    "distance_text": f"{distance_km:.1f} km",
                                    "duration_minutes": duration_minutes,
                                    "duration_text": f"{duration_minutes} mins",
                                }
        except Exception as e:
            print(f"HERE Routing API error: {e}")

        return None

    async def get_distance_matrix(self, origin: str, destination: str) -> Optional[Dict]:
        """Geocode text origin/destination via HERE and compute driving route."""
        if not self.api_key:
            return None
        origin_coords = await self.geocode(origin)
        dest_coords = await self.geocode(destination)
        if not origin_coords or not dest_coords:
            return None
        return await self.get_route_by_coordinates(origin_coords, dest_coords)


here_routing_service = HereRoutingService()
