import os
import httpx
from typing import Optional, Dict, Tuple


class GoogleMapsService:
    """Google Maps routing/distance service (Routes API v2 primary, Distance Matrix fallback)."""

    def __init__(self):
        self.routes_url = "https://routes.googleapis.com/directions/v2:computeRoutes"
        self.matrix_url = "https://maps.googleapis.com/maps/api/distancematrix/json"

    @property
    def api_key(self) -> Optional[str]:
        return os.getenv("GOOGLE_MAPS_API_KEY") or os.getenv("google-api")

    async def get_route_by_coordinates(
        self,
        origin: Tuple[float, float],
        destination: Tuple[float, float],
    ) -> Optional[Dict]:
        """Compute exact driving distance & duration using Google Routes API v2 (falls back to Distance Matrix)."""
        key = self.api_key
        if not key:
            return None

        origin_lat, origin_lng = origin
        dest_lat, dest_lng = destination

        # 1. Try Google Routes API v2 (new standard, supports accurate short-range driving routes)
        try:
            headers = {
                "Content-Type": "application/json",
                "X-Goog-Api-Key": key,
                "X-Goog-FieldMask": "routes.duration,routes.distanceMeters",
            }
            payload = {
                "origin": {
                    "location": {
                        "latLng": {"latitude": origin_lat, "longitude": origin_lng}
                    }
                },
                "destination": {
                    "location": {
                        "latLng": {"latitude": dest_lat, "longitude": dest_lng}
                    }
                },
                "travelMode": "DRIVE",
                "routingPreference": "TRAFFIC_UNAWARE",
            }
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.post(self.routes_url, headers=headers, json=payload)
                if response.status_code == 200:
                    data = response.json()
                    routes = data.get("routes") or []
                    if routes:
                        route = routes[0]
                        meters = float(route.get("distanceMeters", 0))
                        dur_str = str(route.get("duration", "0s")).rstrip("s")
                        seconds = int(float(dur_str)) if dur_str else 0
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
            print(f"Google Routes API v2 error: {e}")

        # 2. Fallback to Distance Matrix with exact lat,lng
        return await self.get_distance_matrix(
            f"{origin_lat},{origin_lng}",
            f"{dest_lat},{dest_lng}",
        )

    async def get_distance_matrix(self, origin: str, destination: str) -> Optional[Dict]:
        """Get driving distance & duration using Google Distance Matrix API."""
        key = self.api_key
        if not key:
            return None

        params = {
            "origins": origin,
            "destinations": destination,
            "mode": "driving",
            "key": key,
        }

        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.get(self.matrix_url, params=params)
                data = response.json()

                if data.get("status") == "OK":
                    element = data["rows"][0]["elements"][0]
                    if element.get("status") == "OK":
                        distance_km = round(element["distance"]["value"] / 1000.0, 2)
                        return {
                            "distance_km": distance_km,
                            "distance_text": element["distance"]["text"],
                            "duration_minutes": max(1, int(round(element["duration"]["value"] / 60.0))),
                            "duration_text": element["duration"]["text"],
                        }
        except Exception as e:
            print(f"Google Maps Distance Matrix error: {e}")

        return None


google_maps_service = GoogleMapsService()
