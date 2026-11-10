import math
import httpx

NOMINATIM = "https://nominatim.openstreetmap.org"
HEADERS = {"User-Agent": "wa-business-bot/0.1 (contact: nishanthvijay365@gmail.com)"}


def _short(display_name: str) -> str:
    return ", ".join(p.strip() for p in display_name.split(",")[:3])


async def geocode(text: str):
    """Returns (lat, lng, readable_name) or None."""
    async with httpx.AsyncClient(timeout=10, headers=HEADERS) as c:
        r = await c.get(f"{NOMINATIM}/search", params={
            "q": text, "format": "json", "limit": 1, "countrycodes": "in",
        })
        if r.status_code != 200:
            print(f"Geocoding API failed with status {r.status_code}")
            return None
        data = r.json()
    if not data:
        return None
    top = data[0]
    return float(top["lat"]), float(top["lon"]), _short(top["display_name"])


async def reverse_geocode(lat: float, lng: float) -> str:
    try:
        async with httpx.AsyncClient(timeout=10, headers=HEADERS) as c:
            r = await c.get(f"{NOMINATIM}/reverse", params={
                "lat": lat, "lon": lng, "format": "json", "zoom": 16,
            })
            return _short(r.json().get("display_name", f"{lat:.4f}, {lng:.4f}"))
    except Exception:
        return f"{lat:.4f}, {lng:.4f}"


def haversine_km(lat1, lng1, lat2, lng2) -> float:
    R = 6371
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def nearest_branch(branches, lat: float, lng: float):
    candidates = []
    for b in branches:
        if b["latitude"] is None or b["longitude"] is None:
            continue
        d = haversine_km(lat, lng, float(b["latitude"]), float(b["longitude"]))
        radius = float(b["service_radius_km"] or 5)
        candidates.append((d, b, d <= radius))

    if not candidates:
        return None, None, False

    in_range = [c for c in candidates if c[2]]
    d, b, ok = min(in_range or candidates, key=lambda c: c[0])
    return b, d, ok