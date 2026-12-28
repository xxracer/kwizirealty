"""Street-address lookup shared by the sidebar search and Ressy.

geocode() turns an address into a point (Google when GOOGLE_MAPS_API_KEY is
set, otherwise the free U.S. Census Bureau geocoder); area_at() finds the
boundary polygon that contains the point. Ressy must use this, never guess
an area from an address.
"""
import json
import re
import urllib.parse

import engine
import firebase_data as fd


def looks_like_address(term: str) -> bool:
    """A house number plus a street: "1600 Main St", "20333 Katy Fwy 77450"."""
    return bool(re.search(r"\d", term)) and bool(re.search(r"[A-Za-z]{2,}", term)) and len(term) >= 6


_CACHE: dict = {}   # address -> (lat, lng, matched); successes only


def geocode(term: str):
    """(lat, lng, matched address) for a Houston-area address, or None.

    Google Geocoding when GOOGLE_MAPS_API_KEY is set; otherwise (or if Google
    fails) the free U.S. Census Bureau geocoder, which needs no key."""
    cache_key = " ".join(term.upper().split())
    if cache_key in _CACHE:
        return _CACHE[cache_key]
    hit = _remote(term)
    if hit:
        if len(_CACHE) > 2000:
            _CACHE.clear()
        _CACHE[cache_key] = hit
    return hit


def _remote(term: str):
    import urllib.request

    q = term if re.search(r"\b(TX|Texas)\b", term, re.I) else f"{term}, TX"
    key = fd._env("GOOGLE_MAPS_API_KEY")
    if key:
        try:
            url = ("https://maps.googleapis.com/maps/api/geocode/json?address="
                   + urllib.parse.quote(q) + "&key=" + key)
            with urllib.request.urlopen(url, timeout=10) as r:
                res = (json.loads(r.read().decode()).get("results") or [None])[0]
            if res:
                loc = res["geometry"]["location"]
                return float(loc["lat"]), float(loc["lng"]), res.get("formatted_address") or term
        except Exception as exc:  # noqa: BLE001
            print("[geo] Google geocode failed, trying Census:", exc)
    try:
        url = ("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?"
               + urllib.parse.urlencode({"address": q, "benchmark": "Public_AR_Current", "format": "json"}))
        with urllib.request.urlopen(url, timeout=12) as r:
            matches = json.loads(r.read().decode())["result"]["addressMatches"]
        if matches:
            m = matches[0]
            return float(m["coordinates"]["y"]), float(m["coordinates"]["x"]), m.get("matchedAddress") or term
    except Exception as exc:  # noqa: BLE001
        print("[geo] Census geocode failed:", exc)
    return None


def area_at(boundary: str, lat: float, lng: float, max_km: float = 2.0) -> dict | None:
    """The polygon of `boundary` containing the point, else the nearest one
    within max_km (flagged inside=False), else None."""
    from shapely.geometry import Point

    tree, geoms, _names, fids, _bases = engine._get_index(boundary)
    if not len(geoms):
        return None
    pt = Point(lng, lat)
    hits = [k for k in tree.query(pt) if geoms[k].intersects(pt)]
    inside = bool(hits)
    idx = min(hits, key=lambda k: geoms[k].area) if hits else tree.nearest(pt)
    dist_km = 0.0 if inside else geoms[idx].distance(pt) * 111.0
    if dist_km > max_km:
        return None
    # idx is a position in the STRtree, which skips unusable features:
    # fids maps it to the poly_id.
    poly_id = int(fids[idx])
    return {"poly_id": poly_id, "label": engine.poly_index(boundary)["labels"][poly_id],
            "inside": inside, "distanceM": int(round(dist_km * 1000))}
