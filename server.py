"""
server.py — RESDOGS' HTTP layer.

FastAPI + Jinja2. Vercel-compatible (a plain ASGI app, no websockets, no
long-lived server), and the front end carries the `new kwizi` design verbatim.

Routes:
  GET  /                    the Market Explorer (the map page)
  GET  /api/map             the map payload: polygons + values + selection
  GET  /api/report          the report payload for a selection
  GET  /api/search          the area search
  GET  /api/distinct        the distinct values for the filter dropdowns
  GET  /api/status          the dataset status (summary bar)
"""

import readonly  # noqa: F401 - must load first: installs the READ_ONLY guard
import json
import os
import re
import time
import urllib.parse
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import accounts
import admin
import mailer
import protect
import ads
import engine
import geo
import firebase_data as fd
from metrics import (
    MAX_REPORT_AREAS,
    REPORT_TIMEOUT_MS,
    BOUNDARIES,
    BOUNDARY_BY_KEY,
    DEFAULT_BOUNDARY,
    DEFAULT_FILTERS,
    DEFAULT_METRIC,
    DEFAULT_PERIOD,
    FIXED_PALETTE,
    METRICS,
    METRIC_BY_KEY,
    PERIODS,
    RANGE_CONTROLS,
    RATING_OPTIONS,
    active_filter_count,
    format_metric_value,
)

# Vercel has no HOME. Set it before anything can load DuckDB / MotherDuck.
if not os.environ.get("HOME"):
    import tempfile as _tempfile_home

    os.environ["HOME"] = (
        os.environ.get("USERPROFILE") or _tempfile_home.gettempdir() or "/tmp"
    )

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="RESDOGS", docs_url=None, redoc_url=None)
# The boundary GeoJSON and the map payload compress ~4-5x.
app.add_middleware(GZipMiddleware, minimum_size=1000)
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
templates.env.globals["read_only"] = readonly.ENABLED
templates.env.globals["turnstile_site_key"] = protect.site_key()


# ── site settings set in the CMS (config/site in Firestore) ──────────────────
# The Google Analytics measurement ID lives here, not in Vercel: it is public
# (it is in every page) and the owner can change it in CMS → Settings.
_SITE = {"at": 0.0, "value": {}}
_GA_ID_RE = re.compile(r"^G-[A-Z0-9]{4,16}$")


def site_config() -> dict:
    now = time.time()
    if now - _SITE["at"] < 60:
        return _SITE["value"]
    try:
        value = fd.fs_get("config", "site") or {}
    except Exception:  # noqa: BLE001 - keep the last good settings
        value = _SITE["value"]
    _SITE.update(at=now, value=value)
    return value


def ga_id() -> str:
    """The GA4 measurement ID for the page tag ('' = no analytics; never in the sandbox)."""
    gid = str(site_config().get("gaMeasurementId") or "").strip().upper()
    return gid if _GA_ID_RE.match(gid) and not readonly.ENABLED else ""


templates.env.globals["ga_id"] = ga_id


# ── usage (CMS → Accounts / Costs) ───────────────────────────────────────────
import usage  # noqa: E402


@app.middleware("http")
async def _measure(request: Request, call_next):
    """Count every request and its server time (static files excluded), and
    note which signed-in members were active."""
    path = request.url.path
    if path.startswith("/static/") or path == "/healthz":
        return await call_next(request)
    t0 = time.perf_counter()
    try:
        return await call_next(request)
    finally:
        try:
            usage.add(requests=1, serverSeconds=time.perf_counter() - t0)
            auth = request.headers.get("authorization")
            if auth and path.startswith("/api/") and not path.startswith("/api/admin"):
                claims = accounts.cached_claims(auth)
                if claims:
                    usage.active_seen(claims.get("user_id") or claims.get("sub"))
        except Exception:  # noqa: BLE001 - measuring never breaks a request
            pass


def _uid_of(request: Request) -> str | None:
    claims = accounts.cached_claims(request.headers.get("authorization"))
    return (claims.get("user_id") or claims.get("sub")) if claims else None

# Bumped once per process: the browser always picks up a new CSS/JS build.
ASSET_VERSION = str(int(time.time()))

STATIC_DIR = os.path.join(BASE_DIR, "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ── warm-up ──────────────────────────────────────────────────────────────────
# The first map request after a restart paid ~1.4 s for connecting, reading
# the boundary file and the first aggregate. Do that work at startup, in the
# background, for the view every visitor opens first.

def _default_view_query() -> dict:
    """The query string the map page sends on first load (map.js filterQuery)."""
    q = {}
    for k, v in DEFAULT_FILTERS.items():
        if isinstance(v, list):
            if v:
                q[k] = "|".join(str(x) for x in v)
        elif v is not None and v != "":
            q[k] = str(v)
    q["period"] = DEFAULT_PERIOD
    return q


def _warm_up() -> None:
    t0 = time.time()
    try:
        filters = _filters_from_query(_default_view_query())
        # Guests open on Zip Codes, members on the default boundary.
        for boundary in dict.fromkeys(("zipcodes", DEFAULT_BOUNDARY)):
            _geo_body(boundary)
            engine.aggregate_by_poly(DEFAULT_METRIC, boundary, filters, DEFAULT_PERIOD)
        print(f"[warm-up] default map views ready in {time.time() - t0:.1f}s", flush=True)
    except Exception as exc:  # noqa: BLE001 - a failed warm-up only costs speed
        print(f"[warm-up] skipped: {exc}", flush=True)


@app.on_event("startup")
def _start_warm_up() -> None:
    import threading
    threading.Thread(target=_warm_up, name="warm-up", daemon=True).start()


# ── helpers ──────────────────────────────────────────────────────────────────

def _filters_from_query(q) -> dict:
    """Rebuild the filter dict from the query string."""
    f = dict(DEFAULT_FILTERS)
    for key in DEFAULT_FILTERS:
        if key in ("propertyTypes", "pool", "schoolDistricts", "cities",
                   "elementary", "middle", "highschools",
                   "elementaryRating", "middleRating", "highRating"):
            continue
        if key == "period":
            continue
        val = q.get(key)
        if val is not None and val != "":
            try:
                f[key] = float(val) if "." in str(val) else int(val)
            except ValueError:
                pass
    f["period"] = q.get("period") or DEFAULT_PERIOD
    for key in ("propertyTypes", "schoolDistricts", "cities", "elementary",
                "middle", "highschools", "elementaryRating", "middleRating",
                "highRating"):
        raw = q.get(key)
        if raw:
            f[key] = [v for v in raw.split("|") if v]
    pool = q.get("pool")
    if pool:
        f["pool"] = pool
    return f


def _report_selection(q) -> list[int]:
    """The selection of a report endpoint, refused above MAX_REPORT_AREAS."""
    ids = _selected_from_query(q)
    if len(ids) > MAX_REPORT_AREAS:
        raise HTTPException(status_code=413, detail="too_many_areas")
    return ids


def _selected_from_query(q) -> list[int]:
    """The selection as poly_ids (`selected=12|57|301`), like Real_Stat's
    selected_poly_ids. Anything that is not an integer is ignored."""
    raw = q.get("selected") or ""
    out = []
    for v in raw.split("|"):
        v = v.strip()
        if v.isdigit():
            out.append(int(v))
    return out


# ── registration gate ────────────────────────────────────────────────────────
# Guests (and accounts whose email is not verified yet) see Zip Codes only;
# every other boundary needs a registered member. This is the server-side half
# of the map's lock icons — the browser hiding a button is not enough.
GUEST_BOUNDARY = "zipcodes"


def _allowed_boundary(request: Request, boundary: str) -> str:
    boundary = boundary if boundary in BOUNDARY_BY_KEY else DEFAULT_BOUNDARY
    if boundary != GUEST_BOUNDARY and not accounts.member_claims(request.headers.get("authorization")):
        raise HTTPException(status_code=401, detail="register")
    return boundary


# ── pages ────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(
        request=request, name="home.html", context={"v": ASSET_VERSION}
    )


@app.get("/map", response_class=HTMLResponse)
def map_page(request: Request):
    from datetime import datetime as _dt
    _y = _dt.now().year
    bootstrap = {
        "boundaries": BOUNDARIES,
        "metrics": METRICS,
        "periods": PERIODS,
        "rangeControls": RANGE_CONTROLS,
        "ratingOptions": RATING_OPTIONS,
        "defaultBoundary": DEFAULT_BOUNDARY,
        "defaultMetric": DEFAULT_METRIC,
        "defaultPeriod": DEFAULT_PERIOD,
        "palette": FIXED_PALETTE,
        "defaultFilters": DEFAULT_FILTERS,
        "maxReportAreas": MAX_REPORT_AREAS,
        "reportTimeoutMs": REPORT_TIMEOUT_MS,
        # Rolling windows are anchored on the dataset's last close date — the
        # same anchor the original analytics app uses. The UI shows the exact
        # range so "Last 12 months" can never be confused with "Calendar 2025".
        "referenceDate": engine.reference_date().strftime("%Y-%m-%d"),
        # Start of "All data", so it shows its range like every other period.
        "firstDate": (engine.first_date().strftime("%Y-%m-%d") if engine.first_date() else None),
    }
    return templates.TemplateResponse(
        request=request,
        name="map.html",
        context={
            "boundaries": BOUNDARIES,
            "metrics": METRICS,
            "periods": PERIODS,
            "range_controls": RANGE_CONTROLS,
            "rating_options": RATING_OPTIONS,
            "default_boundary": DEFAULT_BOUNDARY,
            "default_metric": DEFAULT_METRIC,
            "default_period": DEFAULT_PERIOD,
            "palette": FIXED_PALETTE,
            "default_filters": DEFAULT_FILTERS,
            "bootstrap": bootstrap,
            "years_from": _y - 5,
            "years_to": _y,
            "v": ASSET_VERSION,
        },
    )


# ── map ──────────────────────────────────────────────────────────────────────

@app.get("/api/map")
def api_map(
    request: Request,
    boundary: str = DEFAULT_BOUNDARY,
    metric: str = DEFAULT_METRIC,
    period: str = DEFAULT_PERIOD,
    scale: str = "off",
    reverse: str = "0",
    selected: str = "",
):
    t0 = time.time()
    q = request.query_params
    filters = _filters_from_query(q)
    boundary = _allowed_boundary(request, boundary)
    metric = metric if metric in METRIC_BY_KEY else DEFAULT_METRIC

    features = engine.boundary_features(boundary)
    if not features:
        return JSONResponse(
            {"error": "No boundary geometry available for this class.", "features": []},
            status_code=200,
        )

    # Per-polygon values keyed by poly_id. Names and labels travel once, with
    # the geometry (/api/geojson) — not on every recolour.
    values = engine.aggregate_by_poly(metric, boundary, filters, period)

    scale_on = scale == "on"
    # Auto-scale on robust percentiles: a single $1 row must not flatten the
    # whole map into one colour. Values outside the range still paint (they
    # clamp to the end colours); only the legend bounds are robust.
    nums = sorted(v["value"] for v in values.values() if v.get("value") is not None)
    if nums:
        def _pct(p: float) -> float:
            idx = int(round(p * (len(nums) - 1)))
            return float(nums[max(0, min(len(nums) - 1, idx))])
        vmin, vmax = _pct(0.02), _pct(0.98)
    else:
        vmin, vmax = 0.0, 1.0
    if vmax <= vmin:
        vmax = vmin + 1.0

    # Real_Stat's metricValues shape: {poly_id: {value, count}}, only the
    # polygons that have data (JSON object keys are strings).
    payload = {
        str(pid): {"value": stat["value"], "count": stat["count"]}
        for pid, stat in values.items()
    }

    return JSONResponse({
        "boundary": boundary,
        "metric": metric,
        "period": period,
        "scale": scale_on,
        "reverse": reverse == "1",
        "palette": FIXED_PALETTE,
        "vmin": vmin,
        "vmax": vmax,
        "values": payload,
        "featureCount": len(features),
        "elapsedMs": int((time.time() - t0) * 1000),
    })


_geo_bytes: dict[str, tuple[int, bytes, str]] = {}


def _geo_body(boundary: str) -> tuple[bytes, str]:
    """(gzipped GeoJSON, content hash) for a boundary, built once per payload.

    Keyed on the payload object: after an admin upload the engine rebuilds
    it, and the poly_ids the browser holds must match the new geometry.
    """
    import gzip as _gzip
    import hashlib as _hashlib

    raw = engine.geojson_payload(boundary)
    hit = _geo_bytes.get(boundary)
    if hit is None or hit[0] != id(raw):
        body = _gzip.compress(json.dumps(raw, separators=(",", ":")).encode("utf-8"), 6)
        hit = (id(raw), body, _hashlib.sha1(body).hexdigest()[:20])
        _geo_bytes[boundary] = hit
    return hit[1], hit[2]


@app.get("/api/geojson")
def api_geojson(request: Request, boundary: str = DEFAULT_BOUNDARY):
    """The polygons — the map draws them client-side.

    The compressed body is built once per boundary per process: compressing
    3.6 MB of coordinates on every request costs ~0.5 s for no benefit.
    """
    import gzip as _gzip

    boundary = _allowed_boundary(request, boundary)
    body, digest = _geo_body(boundary)
    gz = "gzip" in (request.headers.get("accept-encoding") or "")
    # The browser keeps the geometry and revalidates on each visit: an
    # unchanged boundary costs a 304, not a multi-MB download. The tag
    # follows the content, so an admin upload is picked up immediately.
    etag = f'"{digest}-{"gz" if gz else "id"}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    inm = request.headers.get("if-none-match") or ""
    if etag in [t.strip().removeprefix("W/") for t in inm.split(",")]:
        return Response(status_code=304, headers=headers)
    if gz:
        return Response(content=body, media_type="application/json",
                        headers={**headers, "Content-Encoding": "gzip"})
    return Response(content=_gzip.decompress(body), media_type="application/json",
                    headers=headers)


# ── map layers ───────────────────────────────────────────────────────────────
_listing_bytes: dict[str, tuple[int, bytes]] = {}


@app.get("/api/listings")
def api_listings(request: Request, kind: str = "sale"):
    """Active listings for the Current Sales / Current Rentals layers."""
    import gzip as _gzip

    if kind not in engine.LISTING_TABLES:
        return JSONResponse({"error": "kind must be sale or rent"}, status_code=400)
    raw = engine.current_listings(kind)
    hit = _listing_bytes.get(kind)
    if hit is None or hit[0] != id(raw):
        hit = (id(raw), _gzip.compress(json.dumps(raw, separators=(",", ":")).encode("utf-8"), 6))
        _listing_bytes[kind] = hit
    if "gzip" in (request.headers.get("accept-encoding") or ""):
        return Response(content=hit[1], media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding",
                                 "Cache-Control": "public, max-age=300"})
    return Response(content=_gzip.decompress(hit[1]), media_type="application/json")


# Real_Stat's vector tiles on R2. The browser cannot read them directly (the
# bucket sends no CORS headers for this site), so ranged reads are relayed.
_TILE_FILES = {"flood.pmtiles"}


@app.get("/api/tiles/{name}")
def api_tiles(name: str, request: Request):
    import urllib.error
    import urllib.request

    if name not in _TILE_FILES:
        return Response(status_code=404)
    headers = {"User-Agent": "kwizi-resdogs"}
    rng = request.headers.get("range")
    if rng:
        headers["Range"] = rng
    req = urllib.request.Request(f"{engine.R2_BASE}/{name}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            status = r.status
            src = r.headers
    except urllib.error.HTTPError as exc:
        return Response(status_code=exc.code)
    except Exception:  # noqa: BLE001
        return Response(status_code=502)
    out = {
        "Accept-Ranges": "bytes",
        # PMTiles reads byte ranges: the response must not be re-compressed
        # (the gzip middleware skips responses that declare an encoding).
        "Content-Encoding": "identity",
        "Cache-Control": "public, max-age=3600",
    }
    for h in ("Content-Range", "ETag", "Last-Modified"):
        if src.get(h):
            out[h] = src.get(h)
    return Response(content=body, status_code=status,
                    media_type="application/octet-stream", headers=out)


# ── report ───────────────────────────────────────────────────────────────────

def _window_days(q, name: str, allowed=None, default=None) -> int:
    """A card's window: N days (30/60/90/180, or 90/180/365 for the long
    cards), or 0 = the report's whole Time Period ("period")."""
    allowed = allowed or engine.CARD_WINDOW_DAYS
    default = default or engine.DEFAULT_CARD_WINDOW_DAYS
    raw = str(q.get(name) or "").strip().lower()
    if raw == "period":
        return 0
    try:
        days = int(raw or default)
    except (TypeError, ValueError):
        days = default
    return days if days in allowed else default


def _long_days(q, name: str) -> int:
    return _window_days(q, name, engine.LONG_WINDOW_DAYS, engine.DEFAULT_LONG_WINDOW_DAYS)


def _with_window(result: dict, days: int, period: str) -> dict:
    """A card's result labelled with its window (a copy: results are cached)."""
    start, end = engine.window_dates(days, period)
    return {**(result or {}), "window": days or "period",
            "start": start.strftime("%Y-%m-%d"), "end": end.strftime("%Y-%m-%d")}


def _health_days(q) -> int:
    return _window_days(q, "healthDays")


def _sales_window(stats: dict, days: int, period: str) -> dict:
    """Sales · Tax · Rent card: its Sold / Rented / Tax figures, labelled with their window."""
    start, end = engine.window_dates(days, period)
    return {**stats, "window": days or "period", "start": start.strftime("%Y-%m-%d"), "end": end.strftime("%Y-%m-%d")}


@app.get("/api/market-health")
def api_market_health(
    request: Request,
    boundary: str = DEFAULT_BOUNDARY,
    metric: str = DEFAULT_METRIC,
    period: str = DEFAULT_PERIOD,
):
    """Just the Market Health card (its own period selector refreshes only it)."""
    q = request.query_params
    filters = _filters_from_query(q)
    boundary = _allowed_boundary(request, boundary)
    metric = metric if metric in METRIC_BY_KEY else DEFAULT_METRIC
    poly_ids = _report_selection(q)
    selection = engine.valid_poly_ids(boundary, poly_ids) if poly_ids else None
    return JSONResponse({"marketHealth": engine.market_health(
        filters, boundary, selection, metric, _health_days(q), period=period)})


@app.get("/api/report-card")
def api_report_card(
    request: Request,
    card: str = "",
    boundary: str = DEFAULT_BOUNDARY,
    period: str = DEFAULT_PERIOD,
):
    """One report card over its own window (its Period dropdown): card=yield or deals."""
    q = request.query_params
    filters = _filters_from_query(q)
    boundary = _allowed_boundary(request, boundary)
    poly_ids = _report_selection(q)
    selection = engine.valid_poly_ids(boundary, poly_ids) if poly_ids else None
    days = _long_days(q, "days")
    if card == "yield":
        out = engine.investor_yield(filters, period, boundary, selection, days or None)
    elif card == "deals":
        out = engine.deal_finder(filters, period, boundary, selection, 10, days or None)
    else:
        raise HTTPException(status_code=400, detail="unknown card")
    return JSONResponse({"card": card, "data": _with_window(out, days, period)})


@app.get("/api/sales-tax-rent")
def api_sales_tax_rent(
    request: Request,
    boundary: str = DEFAULT_BOUNDARY,
    period: str = DEFAULT_PERIOD,
):
    """Just the Sold / Rented / Tax figures of the Sales · Tax · Rent card (its own window selector)."""
    q = request.query_params
    filters = _filters_from_query(q)
    boundary = _allowed_boundary(request, boundary)
    poly_ids = _report_selection(q)
    selection = engine.valid_poly_ids(boundary, poly_ids) if poly_ids else None
    days = _window_days(q, "stpDays")
    stats = engine.area_stats(filters, period, selection, boundary, days=days or None)
    return JSONResponse({"salesWindow": _sales_window(stats, days, period)})


@app.get("/api/forecast")
def api_forecast(
    request: Request,
    boundary: str = DEFAULT_BOUNDARY,
    metric: str = DEFAULT_METRIC,
    period: str = DEFAULT_PERIOD,
):
    """Forecast (next 5 years): Real_Stat's Prophet model for the selection.

    Separate from /api/report because a Prophet fit takes a second or two;
    the rest of the report should not wait for it.
    """
    q = request.query_params
    filters = _filters_from_query(q)
    boundary = _allowed_boundary(request, boundary)
    metric = metric if metric in METRIC_BY_KEY else DEFAULT_METRIC
    poly_ids = _report_selection(q)
    selection = engine.valid_poly_ids(boundary, poly_ids) if poly_ids else None
    return JSONResponse(engine.prophet_forecast(metric, filters, period, boundary, selection))


@app.get("/api/home-stats")
def api_home_stats():
    """Home page numbers: sales, leases and listings in the data, plus the
    latest 30-year mortgage rate (from the Market Overview's cached feed)."""
    import macro

    out = dict(engine.home_stats())
    try:
        r30 = macro.overview()["series"].get("rate30") or {}
        if r30.get("status") == "ok":
            out["rate30"] = {"value": r30["value"], "date": r30["date"]}
    except Exception as exc:  # noqa: BLE001 - the page shows the other numbers
        print(f"[home] mortgage rate unavailable: {exc}")
    return JSONResponse(out)


@app.get("/api/market-overview")
def api_market_overview():
    """Houston Market Overview card: our MLS snapshot for all of Houston plus
    public series (mortgage rates, metro listings, prices, jobs, permits,
    consumer sentiment). Not tied to filters or the selection."""
    import macro
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_snap = pool.submit(engine.market_snapshot)
        f_macro = pool.submit(macro.overview)
        return JSONResponse({"snapshot": f_snap.result(), "macro": f_macro.result()})


@app.get("/api/time-series")
def api_time_series(
    request: Request,
    boundary: str = DEFAULT_BOUNDARY,
    metric: str = DEFAULT_METRIC,
    period: str = DEFAULT_PERIOD,
    grain: str = "",
):
    """Time Series card: medians per week/month/quarter/year in the Time
    Period, closings per bucket, and all of Houston for comparison."""
    q = request.query_params
    filters = _filters_from_query(q)
    boundary = _allowed_boundary(request, boundary)
    metric = metric if metric in METRIC_BY_KEY else DEFAULT_METRIC
    poly_ids = _report_selection(q)
    selection = engine.valid_poly_ids(boundary, poly_ids) if poly_ids else None
    return JSONResponse(engine.time_series_detail(metric, filters, period, boundary, selection, grain))


@app.get("/api/forecast-comparison")
def api_forecast_comparison(
    request: Request,
    boundary: str = DEFAULT_BOUNDARY,
    metric: str = DEFAULT_METRIC,
    period: str = DEFAULT_PERIOD,
):
    """Top Areas card: Real_Stat's Forecast Comparison for the selected areas."""
    q = request.query_params
    filters = _filters_from_query(q)
    boundary = _allowed_boundary(request, boundary)
    metric = metric if metric in METRIC_BY_KEY else DEFAULT_METRIC
    poly_ids = _report_selection(q)
    selection = engine.valid_poly_ids(boundary, poly_ids) if poly_ids else None
    return JSONResponse(engine.forecast_comparison(metric, filters, period, boundary, selection))


@app.get("/api/report")
def api_report(
    request: Request,
    boundary: str = DEFAULT_BOUNDARY,
    metric: str = DEFAULT_METRIC,
    period: str = DEFAULT_PERIOD,
    selected: str = "",
):
    q = request.query_params
    filters = _filters_from_query(q)
    boundary = _allowed_boundary(request, boundary)
    metric = metric if metric in METRIC_BY_KEY else DEFAULT_METRIC
    poly_ids = _report_selection(q)
    # Only poly_ids that exist in this boundary; a selection that resolves to
    # no polygon matches nothing (it must not silently become city-wide).
    valid_ids = engine.valid_poly_ids(boundary, poly_ids)
    selection = valid_ids if poly_ids else None

    # The four report queries are independent — run them concurrently so the
    # card set arrives in ~one query's time, not four.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=8) as pool:
        f_stats = pool.submit(engine.area_stats, filters, period, selection, boundary)
        # Listings on the market now (no period: they are today's listings).
        f_current = pool.submit(engine.current_stats, filters, boundary, selection)
        # Rental Yield and Deal Finder: their own window (default the last 12 months).
        yield_days, deal_days = _long_days(q, "yieldDays"), _long_days(q, "dealDays")
        f_yield = pool.submit(engine.investor_yield, filters, period, boundary, selection, yield_days or None)
        f_deals = pool.submit(engine.deal_finder, filters, period, boundary, selection, 10, deal_days or None)
        f_years = pool.submit(engine.year_built_histogram, filters, period, boundary, selection)
        # Market Health has its own window (last N days, as in Real_Stat),
        # independent of the report's period.
        f_health = pool.submit(engine.market_health, filters, boundary, selection, metric,
                               _health_days(q), period)
        # Sales · Tax · Rent: Sold / Rented / Tax over the card's own window
        # (default the last 90 days); "period" reuses the report's stats.
        stp_days = _window_days(q, "stpDays")
        f_window = pool.submit(engine.area_stats, filters, period, selection, boundary, stp_days) if stp_days else None
        # The forecast always uses the FULL uploaded history (a 5-year trend
        # cannot be fitted on a single month), and the grouped bars show every
        # month of every uploaded year.
        f_series_all = pool.submit(engine.time_series, metric, filters, 'all', boundary, selection)
        f_monthly = pool.submit(engine.monthly_by_year, metric, filters, boundary, selection)
        stats = f_stats.result()
        current = f_current.result()
        rental_yield = f_yield.result()
        deals = f_deals.result()
        years = f_years.result()
        health = f_health.result()
        window_stats = f_window.result() if f_window else stats
        series_all = f_series_all.result()
        monthly = f_monthly.result()

    # Top areas: the polygons with the highest values in this selection.
    values = engine.aggregate_by_poly(metric, boundary, filters, period)
    if poly_ids:
        wanted = set(valid_ids)
        pool_vals = [v for pid, v in values.items() if pid in wanted]
    else:
        pool_vals = list(values.values())
    top = sorted(pool_vals, key=lambda d: -(d["value"] or 0))[:10]
    labels = engine.poly_index(boundary)["labels"]
    usage.record(_uid_of(request), "report")

    return JSONResponse({
        "stats": stats,
        "salesWindow": _sales_window(window_stats, stp_days, period),
        "current": current,
        "rentalYield": _with_window(rental_yield, yield_days, period),
        "deals": _with_window(deals, deal_days, period),
        "marketHealth": health,
        "forecast": engine.build_forecast(series_all),
        "monthly": monthly,
        "yearBuilt": years,
        "topAreas": [
            {"poly_id": t["poly_id"], "label": labels[t["poly_id"]],
             "value": t["value"], "count": t["count"]}
            for t in top
        ],
        "metricLabel": METRIC_BY_KEY[metric]["label"],
        "metric": metric,
        "selectionCount": len(valid_ids),
    })


def _search_tokens(text: str) -> list[str]:
    """Uppercase words with a light singular form (SPRINGS -> SPRING)."""
    clean = "".join(ch if ch.isalnum() else " " for ch in (text or "").upper())
    out = []
    for word in clean.split():
        if len(word) > 3 and word.endswith("S"):
            word = word[:-1]
        out.append(word)
    return out


def _search_score(query: str, name: str) -> int:
    """0 = no match; higher is better. Token-based so 'Eagle Spring Pkwy'
    still finds 'EAGLE SPRINGS PKWY TO TIMBER FOREST DRIVE'."""
    q_tokens = _search_tokens(query)
    if not q_tokens:
        return 0
    n_tokens = _search_tokens(name)
    if not n_tokens:
        return 0
    q_compact = " ".join(q_tokens)
    n_compact = " ".join(n_tokens)
    if q_compact in n_compact:
        return 100 + len(q_tokens)
    score = 0
    for qt in q_tokens:
        hit = False
        for nt in n_tokens:
            if nt == qt or nt.startswith(qt) or qt.startswith(nt):
                hit = True
                break
        if not hit:
            return 0
        score += 1
    return score


_GROUP_NOUN = {"subdivisions": "subdivisions", "neighborhoods": "neighborhoods", "highschools": "high school zones",
               "middle": "middle school zones", "elementary": "elementary school zones"}
_ZIP_TERM = re.compile(r"^(?:zip(?:\s*code)?\s*)?(\d{3,5})$", re.I)


def _zip_groups(term: str, boundary: str, limit: int = 5) -> list[dict]:
    """[{zip, label, poly_ids}] for a typed ZIP (3-5 digits, "zip 77494" too) when
    the map shows another boundary: the areas lying mostly inside each ZIP."""
    m = _ZIP_TERM.match(term.strip())
    if not m or boundary == "zipcodes":
        return []
    digits = m.group(1)
    zidx = engine.poly_index("zipcodes")
    zips = sorted((key, pid) for pid, key in enumerate(zidx["keys"]) if key and key.startswith(digits))
    if not zips:
        return []
    exact = [z for z in zips if z[0] == digits]
    name = _GROUP_NOUN.get(boundary, BOUNDARY_BY_KEY[boundary]["name"].lower())
    out = []
    for key, pid in (exact or zips)[:limit]:
        try:
            ids = engine.areas_within(boundary, "zipcodes", [pid])
        except Exception as exc:  # noqa: BLE001
            print("[search] areas_within failed:", exc)
            continue
        if ids:
            out.append({"zip": key, "label": f"All {len(ids)} {name} in ZIP {key}", "poly_ids": ids})
    return out


@app.get("/api/search")
def api_search(request: Request, q: str = "", boundary: str = DEFAULT_BOUNDARY, limit: int = 20,
               geocode: int = 0):
    """Search areas by name (the sidebar's Search section)."""
    term = (q or "").strip()
    if not term:
        return JSONResponse({"results": []})
    boundary = _allowed_boundary(request, boundary)
    pidx = engine.poly_index(boundary)
    scored = []
    for poly_id, (key, label) in enumerate(zip(pidx["keys"], pidx["labels"])):
        if not key:
            continue
        # Score the human label too: a key the cleaner garbled
        # ("THE WESTESTOODLANDS …") must still be found by "woodlands".
        score = max(_search_score(term, key), _search_score(term, label.upper()))
        if score:
            scored.append((score, len(key), poly_id))
    scored.sort(key=lambda s: (-s[0], s[1]))
    results = [
        {"poly_id": poly_id, "label": pidx["labels"][poly_id]}
        for _s, _l, poly_id in scored[:limit]
    ]

    # A ZIP code (or its first digits) on another boundary: offer every area
    # of that boundary inside the ZIP as one choice, ahead of the name matches.
    groups = _zip_groups(term, boundary)
    if groups:
        # Names that only share a digit ("Sec 7" for 77494) are noise next to the ZIP.
        digits = re.sub(r"\D", "", term)
        results = [r for r in results if digits in r["label"]]
        return JSONResponse({"results": results, "groups": groups})

    # Address lookup (only when the user presses Go / Enter: geocode=1, so
    # typing does not send a request per keystroke): geocode, then return
    # the polygon that contains the address.
    if not results and geocode and geo.looks_like_address(term):
        hit = geo.geocode(term)
        if hit:
            lat, lng, matched = hit
            try:
                area = geo.area_at(boundary, lat, lng)
                if area:
                    results = [{"poly_id": area["poly_id"], "label": area["label"], "address": matched}]
                else:
                    return JSONResponse({"results": [], "address": matched,
                                         "message": "That address is outside the mapped areas."})
            except Exception as exc:  # noqa: BLE001
                print("[search] polygon lookup failed:", exc)

    return JSONResponse({"results": results})


@app.get("/api/distinct")
def api_distinct(column: str = "property_type"):
    allowed = {"property_type", "city", "school_district", "elementary",
               "middle", "highschools", "listing_type"}
    if column not in allowed:
        return JSONResponse({"values": []})
    return JSONResponse({"values": engine.distinct_values(column)})


_zip_fallback_cache = {"at": 0.0, "data": None}


@app.get("/api/diag")
def api_diag(request: Request):
    """Temporary, read-only deployment diagnostic (no secrets in the response).

    Tells exactly which piece is failing on Vercel: the duckdb library, the
    MotherDuck token, the connection, or the properties table.
    """
    # Admins only (it describes the deployment); shown in Admin > Dashboard.
    admin.verify_admin(request.headers.get("authorization"))
    import os as _os

    out = {
        "python": _os.sys.version.split()[0] if hasattr(_os, "sys") else "",
        "duckdb": False,
        "duckdb_version": None,
        "motherduck_token_present": bool(_os.environ.get("MOTHERDUCK_TOKEN")),
        "motherduck_token_length": len(_os.environ.get("MOTHERDUCK_TOKEN") or ""),
        "motherduck_database": _os.environ.get("MOTHERDUCK_DATABASE") or "(unset)",
        "allow_firebase_sql": _os.environ.get("ALLOW_FIREBASE_SQL") or "(unset)",
    }
    try:
        import duckdb as _duckdb
        out["duckdb"] = True
        out["duckdb_version"] = _duckdb.__version__
    except Exception as exc:  # noqa: BLE001
        out["duckdb_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        return JSONResponse(out)
    try:
        import md_data
        out["dotenv_file_present"] = _os.path.exists(getattr(md_data, "_ENV_FILE", ""))
        out["effective_token_present"] = bool(md_data._env("MOTHERDUCK_TOKEN"))
        out["effective_database"] = md_data._env("MOTHERDUCK_DATABASE") or "(unset)"
        con = md_data._connection()
        out["connected"] = True
        out["properties_rows"] = int(con.execute("select count(*) from properties").fetchone()[0])
        try:
            out["geo_files_boundaries"] = int(
                con.execute("select count(*) from geo_files").fetchone()[0]
            )
        except Exception as exc:  # noqa: BLE001
            out["geo_files_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    except Exception as exc:  # noqa: BLE001
        out["connect_error"] = f"{type(exc).__name__}: {str(exc)[:400]}"
    try:
        import engine as _engine

        out["subdivisions_features"] = len(_engine.boundary_features("subdivisions"))
        out["boundary_cache_dir"] = _engine.GEOM_CACHE_DIR
        out["boundaries"] = {}
        for _b in _engine.RS_BOUNDARIES:
            _n = len(_engine.boundary_features(_b))
            out["boundaries"][_b] = _n if _n else (_engine._boundary_errors.get(_b) or "0 features")
    except Exception as exc:  # noqa: BLE001
        out["boundary_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    return JSONResponse(out)


@app.get("/api/ad-media/{ad_id}")
def api_ad_media(ad_id: str):
    """Campaign image/video stored in MotherDuck (ads no longer need Storage)."""
    try:
        import md_data

        row = md_data._connection().execute(
            "SELECT content_type, data FROM ad_media WHERE ad_id = ?", [ad_id]
        ).fetchone()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"ad media unavailable: {str(exc)[:120]}") from None
    if not row:
        raise HTTPException(status_code=404, detail="Ad media not found")
    ctype, data = row
    return Response(
        content=bytes(data),
        media_type=ctype or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/zip-fallback")
def api_zip_fallback():
    """Rows that were placed by proximity (approximate ZIP fallback).

    The table cannot carry a provenance column (the app's DB role is not the
    table owner), so the manifest lives in Firestore `cms_meta/zip_fallback`.
    The map tooltip marks the affected polygons with it.
    """
    import time as _time

    if _zip_fallback_cache["data"] is not None and _time.time() - _zip_fallback_cache["at"] < 600:
        return JSONResponse(_zip_fallback_cache["data"])
    data = {"rows": 0, "byPolygon": {}, "method": "nearest polygon within 1.5 km"}
    try:
        for doc in fd._fs_list("cms_meta"):
            if str(doc.get("_id")) == "zip_fallback":
                data = {
                    "rows": int(doc.get("rows") or 0),
                    "byPolygon": doc.get("byPolygon") or {},
                    "method": doc.get("method") or data["method"],
                }
                break
    except Exception:  # noqa: BLE001
        pass
    _zip_fallback_cache["at"] = _time.time()
    _zip_fallback_cache["data"] = data
    return JSONResponse(data)


@app.get("/api/status")
def api_status():
    st = engine.dataset_status()
    return JSONResponse(st)


@app.get("/api/filter-count")
def api_filter_count(request: Request):
    filters = _filters_from_query(request.query_params)
    return JSONResponse({"count": active_filter_count(filters)})


# ── admin / CMS ──────────────────────────────────────────────────────────────

# RESDOGS' own CSV / boundary uploads are RETIRED. The property data and the
# polygons come from Real_Stat's pipeline (houston-realestate/scripts/
# monthly_update.py), which writes the shared tables RESDOGS reads. Uploading
# here would only fill the old `properties` table, which nothing reads.
# The endpoints stay (410 Gone) so the change is easy to reverse.
_UPLOADS_RETIRED_MSG = (
    "Data and boundary uploads moved to the shared pipeline: run "
    "scripts/monthly_update.py in houston-realestate. RESDOGS reads its tables."
)


def _uploads_retired() -> None:
    raise HTTPException(status_code=410, detail=_UPLOADS_RETIRED_MSG)


@app.get("/api/admin/data-source")
def admin_data_source(request: Request):
    """What the map reads now: the shared tables and boundary files."""
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(engine.data_source_status())


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    from fastapi.responses import RedirectResponse

    next_url = request.query_params.get("next") or "/map"
    return templates.TemplateResponse(
        request=request, name="login.html", context={"v": ASSET_VERSION, "next": next_url}
    )


@app.get("/register")
def register_page(request: Request):
    from fastapi.responses import RedirectResponse

    q = urllib.parse.urlencode({"mode": "register", "next": request.query_params.get("next") or "/map"})
    return RedirectResponse(f"/login?{q}", status_code=302)


def _page(request: Request, name: str, **ctx):
    return templates.TemplateResponse(request=request, name=name, context={"v": ASSET_VERSION, **ctx})


@app.get("/terms", response_class=HTMLResponse)
def terms_page(request: Request):
    return _page(request, "terms.html", terms_version=accounts.TERMS_VERSION)


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request):
    return _page(request, "privacy.html", terms_version=accounts.TERMS_VERSION,
                 privacy_version=accounts.PRIVACY_VERSION)


@app.get("/contact", response_class=HTMLResponse)
def contact_page(request: Request):
    return _page(request, "contact.html", topics=accounts.CONTACT_TOPICS)


# ── TREC notices (22 TAC §531.20) ────────────────────────────────────────────
# The homepage must link to the broker's completed IABS form and to TREC's
# Consumer Protection Notice. The templates link only to these two routes, so
# to change a document, change the URL here. Both are the broker's forms on HAR.
TREC_IABS_URL = "https://members.har.com/mhf/terms/dispBrokerInfo.cfm?sitetype=bkr&cid=991828"
TREC_CPN_URL = "https://content.harstatic.com/pdf/TREC_CPN.pdf"


@app.get("/iabs")
def iabs_notice():
    from fastapi.responses import RedirectResponse

    return RedirectResponse(TREC_IABS_URL, status_code=302)


@app.get("/consumer-protection-notice")
def consumer_protection_notice():
    from fastapi.responses import RedirectResponse

    return RedirectResponse(TREC_CPN_URL, status_code=302)


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
    return templates.TemplateResponse(
        request=request, name="account.html",
        context={"v": ASSET_VERSION, "boundary_names": {b["key"]: b["name"] for b in BOUNDARIES}},
    )


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    return templates.TemplateResponse(
        request=request, name="admin.html", context={"v": ASSET_VERSION}
    )


@app.get("/api/admin/config")
def admin_config():
    """Public Firebase config for the client SDK (no secrets)."""
    return JSONResponse(admin.public_firebase_config())


@app.get("/api/admin/status")
def admin_status(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.dataset_status())


@app.post("/api/admin/upload-boundary")
async def admin_upload_boundary(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    form = await request.form()
    cls = str(form.get("class") or "")
    upload = form.get("file")
    if upload is None:
        return JSONResponse({"error": "No file received"}, status_code=400)
    content = await upload.read()
    if len(content) > 200 * 1024 * 1024:
        return JSONResponse({"error": "File too large (200 MB max)"}, status_code=400)
    result = admin.upload_boundary(cls, admin.BOUNDARY_FILE_NAME.get(cls, upload.filename), content)
    # AUTOMATIC: a new subdivision boundary immediately re-runs the exact
    # name+ZIP match, so the rows it covers are placed without another click.
    if cls == "subdivisions":
        try:
            result["exactMatch"] = admin.apply_exact_names()
        except Exception as exc:  # noqa: BLE001 - the upload itself succeeded
            result["exactMatchError"] = str(exc)
    return JSONResponse(result)


@app.get("/api/admin/missing-subdivisions")
def admin_missing_subdivisions(request: Request, limit: int = 300, all: int = 0, section: str = ""):
    """Unplaced rows by subdivision + ZIP — the exact polygons still missing."""
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.missing_subdivisions(None if all else max(1, min(limit, 5000)), section))


@app.get("/api/admin/polygons-without-data")
def admin_polygons_without_data(request: Request, limit: int = 500, all: int = 0, threshold: int = 0, section: str = ""):
    """Polygons that exist in the boundary but have no rows — upload the CSVs."""
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.polygons_without_data(
        None if all else max(1, min(limit, 5000)), max(0, min(threshold, 100)), section
    ))


@app.get("/api/admin/polygons-without-data-by-year")
def admin_polygons_without_data_by_year(request: Request, section: str = "", limit: int = 300):
    """Polygons with no rows, split by dataset year (the map is per year)."""
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.polygons_without_data_by_year(max(1, min(limit, 2000)), section))


@app.get("/api/admin/polygons-without-data-month-counts")
def admin_gap_month_counts(request: Request, section: str = "", year: int = 0):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.polygons_without_data_month_counts(section, year))


@app.get("/api/admin/polygons-without-data-month")
def admin_gap_month(request: Request, section: str = "", year: int = 0, month: int = 0, limit: int = 300):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.polygons_without_data_month(section, year, month, max(1, min(limit, 3000))))


@app.post("/api/admin/apply-exact-names")
def admin_apply_exact_names(request: Request):
    """Automatic pass: place unplaced rows whose CSV subdivision matches a
    polygon under the normalized name+ZIP bridge (no proximity)."""
    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    return JSONResponse(admin.apply_exact_names())


@app.post("/api/admin/assign")
async def admin_assign(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    cls = str(body.get("class") or "subdivisions")
    after = body.get("after")
    return JSONResponse(admin.assign_chunk(cls, after))


@app.get("/api/admin/db-stats")
def admin_db_stats(request: Request, section: str = "sales"):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.db_stats(section))


@app.get("/api/admin/coverage")
def admin_coverage(request: Request, cls: str = "subdivisions"):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.coverage_for(cls))


@app.post("/api/admin/upload-data")
async def admin_upload_data(request: Request):
    """Parse a property CSV, import its rows and publish them right away."""
    import cms_import

    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    form = await request.form()
    section = str(form.get("section") or "")
    if section not in cms_import.SECTION_CATEGORY:
        return JSONResponse({"error": "Unknown section"}, status_code=400)
    upload = form.get("file")
    if upload is None:
        return JSONResponse({"error": "No file received"}, status_code=400)
    content = await upload.read()
    if len(content) > 200 * 1024 * 1024:
        return JSONResponse({"error": "File too large (200 MB max)"}, status_code=400)
    result = cms_import.stage_import(section, upload.filename, content)
    # Publish immediately: the owner asked to skip the dashboard "Add All"
    # trip. If the commit fails the rows stay staged and the dashboard
    # session list still lets them publish or discard.
    if result.get("sessionId"):
        try:
            result["committed"] = cms_import.commit_session(result["sessionId"])
            result["published"] = True
            # AUTOMATIC POLYGON ASSIGNMENT — a published row without a polygon
            # is invisible on the map for every period. This is exactly what hid
            # the July–September rentals from 30d/90d (2026-10-30 incident).
            try:
                assigned = 0
                for _ in range(6):
                    chunk = admin.assign_chunk("subdivisions", None, 15000)
                    assigned += int(chunk.get("assigned") or 0)
                    if chunk.get("done") or chunk.get("error"):
                        break
                result["assignedRows"] = assigned
            except Exception as exc:  # noqa: BLE001 - the upload itself succeeded
                result["assignError"] = str(exc)[:200]
            engine._agg_cache.clear()
            engine._ref_date["value"] = None
        except Exception as exc:  # noqa: BLE001
            result["published"] = False
            result["commitError"] = str(exc)[:200]
    return JSONResponse(result)


@app.post("/api/admin/commit-session")
async def admin_commit_session(request: Request):
    import cms_import

    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    body = await request.json()
    session_id = str(body.get("sessionId") or "")
    if not session_id:
        return JSONResponse({"error": "Missing sessionId"}, status_code=400)
    n = cms_import.commit_session(session_id)
    engine._agg_cache.clear()
    engine._ref_date["value"] = None
    return JSONResponse({"ok": True, "committed": n})


@app.post("/api/admin/discard-session")
async def admin_discard_session(request: Request):
    import cms_import

    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    body = await request.json()
    session_id = str(body.get("sessionId") or "")
    if not session_id:
        return JSONResponse({"error": "Missing sessionId"}, status_code=400)
    n = cms_import.discard_session(session_id)
    return JSONResponse({"ok": True, "discarded": n})


@app.post("/api/admin/commit-all")
def admin_commit_all(request: Request):
    import cms_import

    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    n = cms_import.commit_all()
    engine._agg_cache.clear()
    engine._ref_date["value"] = None
    return JSONResponse({"ok": True, "committed": n})


@app.post("/api/admin/cancel-all")
def admin_cancel_all(request: Request):
    import cms_import

    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    n = cms_import.discard_all()
    return JSONResponse({"ok": True, "discarded": n})


@app.get("/api/admin/pending")
def admin_pending(request: Request):
    import cms_import

    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse({"sessions": cms_import.pending_sessions()})


@app.get("/api/admin/files")
def admin_files(request: Request, category: str | None = None):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse({"files": admin.list_files(category)})


@app.get("/api/admin/file-preview")
def admin_file_preview(request: Request, id: str = ""):
    """The CMS Eye: the first rows of an uploaded CSV / GeoJSON stats."""
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(admin.file_preview(id))


@app.get("/api/admin/file-download")
def admin_file_download(request: Request, id: str = ""):
    """Download the original file (gzip is undone server-side)."""
    admin.verify_admin(request.headers.get("authorization"))
    data, name = admin.file_bytes(id)
    base = (name or "download").split("/")[-1] or "download"
    quoted = urllib.parse.quote(base)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quoted}"},
    )


@app.post("/api/admin/delete-file")
async def admin_delete_file(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    return JSONResponse(admin.delete_file(str(body.get("id") or ""), body.get("storagePath")))


@app.post("/api/admin/clear-section")
async def admin_clear_section(request: Request):
    """The CMS "Delete All Data": section files + the rows they created."""
    admin.verify_admin(request.headers.get("authorization"))
    _uploads_retired()
    body = await request.json()
    return JSONResponse(admin.clear_section(str(body.get("section") or "")))


@app.get("/api/admin/collection")
def admin_collection(request: Request, name: str = "users"):
    admin.verify_admin(request.headers.get("authorization"))
    if name not in ("users", "ads", "companies", "accessRequests"):
        return JSONResponse({"docs": []})
    return JSONResponse({"docs": admin.list_collection(name)})


# ── accounts / plans ────────────────────────────────────────────────────────

@app.get("/api/me")
def api_me(request: Request):
    """The effective account for this browser (free when not signed in)."""
    return JSONResponse(accounts.account_for_token(request.headers.get("authorization")))


# ── self-service account (profile page, saved areas) ───────────────────────

async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    return body if isinstance(body, dict) else {}


@app.get("/api/account/username-available")
def account_username_available(request: Request, u: str = ""):
    claims = accounts.cached_claims(request.headers.get("authorization")) or {}
    try:
        ok = accounts.username_available(u, claims.get("user_id") or claims.get("sub"))
    except HTTPException as exc:
        return JSONResponse({"available": False, "reason": exc.detail})
    return JSONResponse({"available": ok, "reason": None if ok else "That username is taken"})


@app.post("/api/account/register")
async def account_register(request: Request):
    """Email sign-up: bot check, then the server creates the login + profile."""
    body = await _json_body(request)
    protect.check_form(request, body, "register", limit=5, window_s=3600)
    return JSONResponse(accounts.register(body))


@app.post("/api/contact")
async def contact_submit(request: Request):
    """Contact Us: saved in Firestore (contactMessages, shown in the CMS) and
    emailed to CONTACT_TO_EMAIL with Reply-To set to the sender."""
    import datetime as _dt

    body = await _json_body(request)
    protect.check_form(request, body, "contact", limit=5, window_s=3600)
    msg = accounts.clean_contact(body)
    claims = accounts.member_claims(request.headers.get("authorization")) or accounts.cached_claims(request.headers.get("authorization")) or {}
    record = {
        **msg,
        "topicLabel": accounts.CONTACT_TOPICS[msg["topic"]],
        "uid": claims.get("user_id") or claims.get("sub") or "",
        "accountEmail": claims.get("email") or "",
        "createdAt": int(time.time() * 1000),
        "status": "new",
    }
    saved = emailed = False
    try:
        fd.fs_write("contactMessages", None, record)
        saved = True
    except Exception as exc:  # noqa: BLE001
        print(f"[contact] not saved: {exc}", flush=True)
    try:
        when = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        text = (
            f"New message from the RESDOGS Contact Us form\n\n"
            f"Topic:   {record['topicLabel']}\n"
            f"Name:    {msg['name']}\n"
            f"Email:   {msg['email']}\n"
            f"Phone:   {msg['phone'] or '-'}\n"
            f"Account: {record['accountEmail'] or 'not signed in'}\n"
            f"Sent:    {when}\n\n"
            f"{msg['message']}\n\n"
            f"-- Reply to this email to answer {msg['name']} directly."
        )
        mailer.send(f"[RESDOGS] {record['topicLabel']}: {msg['name']}", text, reply_to=msg["email"], reply_name=msg["name"])
        emailed = True
    except Exception as exc:  # noqa: BLE001
        print(f"[contact] not emailed: {exc}", flush=True)
    if not (saved or emailed):
        raise HTTPException(status_code=503, detail="We could not send your message right now. Please try again later.")
    return JSONResponse({"ok": True})


@app.get("/api/admin/messages")
def admin_messages(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    try:
        rows = fd._fs_list("contactMessages")
    except Exception:  # noqa: BLE001
        rows = []
    rows.sort(key=lambda r: -float(r.get("createdAt") or 0))
    return JSONResponse({"messages": rows, "emailConfigured": mailer.configured()})


@app.post("/api/admin/messages/update")
async def admin_message_update(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await _json_body(request)
    doc_id = str(body.get("id") or "")
    if not doc_id:
        raise HTTPException(status_code=400, detail="id required")
    if body.get("delete"):
        fd.fs_delete("contactMessages", doc_id)
    else:
        status = "done" if body.get("status") == "done" else "new"
        fd.fs_write("contactMessages", doc_id, {"status": status}, merge=True, must_exist=True)
    return JSONResponse({"ok": True})


@app.post("/api/account/profile")
async def account_profile(request: Request):
    """Create (at sign-up) or update the signed-in user's own profile.
    Works before the email is verified so sign-up can store name / phone."""
    claims = accounts.require_signed_in(request.headers.get("authorization"))
    return JSONResponse(accounts.save_profile(claims, await _json_body(request)))


@app.get("/api/account/areas")
def account_areas(request: Request):
    claims = accounts.require_member(request.headers.get("authorization"))
    return JSONResponse({"areas": accounts.list_saved_areas(claims.get("user_id") or claims["sub"])})


@app.post("/api/account/areas")
async def account_area_save(request: Request):
    claims = accounts.require_member(request.headers.get("authorization"))
    keys = {b["key"] for b in BOUNDARIES if b["key"] != "areas"}
    area = accounts.save_area(claims.get("user_id") or claims["sub"], await _json_body(request), keys)
    usage.record(claims.get("user_id") or claims["sub"], "savedArea")
    return JSONResponse({"area": area})


@app.post("/api/track")
async def api_track(request: Request):
    """Events only the browser sees (a PDF export). Signed-in members only."""
    body = await _json_body(request)
    uid = _uid_of(request)
    if uid and body.get("event") == "pdf":
        usage.record(uid, "pdf")
    return JSONResponse({"ok": True})


@app.post("/api/account/areas/delete")
async def account_area_delete(request: Request):
    claims = accounts.require_member(request.headers.get("authorization"))
    body = await _json_body(request)
    accounts.delete_saved_area(claims.get("user_id") or claims["sub"], str(body.get("id") or ""))
    return JSONResponse({"ok": True})


@app.post("/api/account/delete")
def account_delete(request: Request):
    claims = accounts.require_signed_in(request.headers.get("authorization"))
    accounts.delete_own_account(claims)
    return JSONResponse({"ok": True})


@app.get("/api/admin/admins")
def admin_admins_list(request: Request):
    """Who can open the CMS: owners (Vercel, permanent) and CMS-added admins."""
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse({"admins": accounts.list_admins()})


@app.post("/api/admin/admins")
async def admin_admins_change(request: Request):
    me = admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    email = str(body.get("email") or "")
    if body.get("action") == "remove":
        return JSONResponse({"admins": accounts.remove_admin(email, by=me)})
    return JSONResponse({"admins": accounts.add_admin(email)})


@app.get("/api/admin/gate")
def admin_gate_get(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse(accounts.get_gate())


@app.post("/api/admin/gate")
async def admin_gate_set(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    return JSONResponse(accounts.set_gate(bool(body.get("userManagementEnabled"))))


@app.get("/api/admin/accounts")
def admin_accounts(request: Request):
    """CMS → Accounts: every sign-in account with its profile, activity and status."""
    admin.verify_admin(request.headers.get("authorization"))
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_auth = pool.submit(accounts.auth_users)
        f_prof = pool.submit(accounts.list_users)
        f_act = pool.submit(usage.activity_by_uid)
        auth_list, profiles, activity = f_auth.result(), f_prof.result(), f_act.result()
    by_uid = {p.get("_id"): p for p in profiles}
    blocked = accounts._blocked()
    admins = accounts._admins()
    month = usage.month_key()
    rows = []
    for u in auth_list:
        prof = by_uid.get(u["uid"]) or {}
        act = activity.get(u["uid"]) or {}
        rows.append({
            **u,
            "name": prof.get("name") or u["name"],
            "username": prof.get("username") or "",
            "phone": prof.get("phone") or "",
            "plan": (prof.get("subscription") or {}).get("plan") or "",
            "status": (prof.get("subscription") or {}).get("status") or "",
            "admin": u["email"] in admins,
            "suspended": u["disabled"] or bool((blocked.get(u["uid"]) or {}).get("disabled")),
            "signedOutAt": (blocked.get(u["uid"]) or {}).get("since"),
            "lastActiveAt": act.get("lastActiveAt"),
            "counts": act.get("counts") or {},
            "month": (act.get("months") or {}).get(month) or {},
        })
    # Profiles whose sign-in is gone (removed outside the CMS): listed so they can be cleaned up.
    seen = {u["uid"] for u in auth_list}
    for p in profiles:
        if p.get("_id") and p["_id"] not in seen:
            sub = p.get("subscription") or {}
            rows.append({"uid": p["_id"], "email": (p.get("email") or "").lower(), "name": p.get("name") or "",
                         "username": p.get("username") or "", "noSignIn": True, "emailVerified": False,
                         "disabled": False, "suspended": False, "createdAt": p.get("createdAt"), "providers": [],
                         "plan": sub.get("plan") or "", "status": sub.get("status") or "", "admin": False,
                         "counts": {}, "month": {}})
    rows.sort(key=lambda r: -(r.get("lastActiveAt") or r.get("lastLoginAt") or r.get("createdAt") or 0))
    return JSONResponse({"accounts": rows, "month": month})


@app.post("/api/admin/accounts/action")
async def admin_account_action(request: Request):
    """suspend / restore / signout / delete one account."""
    me = admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    uid, action = str(body.get("uid") or ""), str(body.get("action") or "")
    if action == "delete":
        target = next((u for u in accounts.auth_users() if u["uid"] == uid), None)
        if target and target["email"] in accounts._admins():
            raise HTTPException(status_code=400, detail="This is an admin. Remove the admin rights first.")
        accounts.delete_user(uid)
        return JSONResponse({"ok": True, "uid": uid, "action": action})
    return JSONResponse(accounts.account_action(uid, action, by=me))


@app.get("/api/admin/costs")
def admin_costs(request: Request):
    """CMS → Costs: the saved prices and assumptions, the measured months and the active members."""
    admin.verify_admin(request.headers.get("authorization"))
    months = usage.months(6)
    activity = usage.activity_by_uid()
    for m in months:
        m["activeMembers"] = sum(1 for a in activity.values() if (a.get("months") or {}).get(m["month"]))
    try:
        total = len(accounts.auth_users())
    except Exception:  # noqa: BLE001
        total = None
    cfg = fd.fs_get("config", "costs") or {}
    cfg.pop("_id", None)
    return JSONResponse({"config": cfg, "months": months, "accounts": total})


@app.post("/api/admin/costs")
async def admin_costs_save(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    cfg = body.get("config")
    if not isinstance(cfg, dict) or len(json.dumps(cfg)) > 20000:
        raise HTTPException(status_code=400, detail="Bad settings")
    clean = {str(k)[:60]: (float(v) if isinstance(v, (int, float)) else str(v)[:200]) for k, v in cfg.items()}
    fd.fs_write("config", "costs", clean)
    return JSONResponse({"ok": True})


@app.get("/api/admin/site")
def admin_site_get(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    cfg = dict(site_config())
    cfg.pop("_id", None)
    return JSONResponse(cfg)


@app.post("/api/admin/site")
async def admin_site_set(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    gid = str(body.get("gaMeasurementId") or "").strip().upper()
    if gid and not _GA_ID_RE.match(gid):
        raise HTTPException(status_code=400, detail="A Google Analytics 4 measurement ID looks like G-XXXXXXXXXX")
    fd.fs_write("config", "site", {"gaMeasurementId": gid}, merge=True)
    _SITE.update(at=0.0)
    return JSONResponse({"gaMeasurementId": gid})


@app.get("/api/admin/users")
def admin_users(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse({"users": accounts.list_users()})


@app.post("/api/admin/users")
async def admin_user_create(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    return JSONResponse(accounts.create_user(
        email=body.get("email"), password=body.get("password"),
        name=body.get("name") or "", role=body.get("role") or "user",
        plan=body.get("plan") or "Basic", status=body.get("status") or "active",
    ))


@app.post("/api/admin/users/update")
async def admin_user_update(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    return JSONResponse(accounts.update_user(str(body.get("id") or ""), body))


@app.post("/api/admin/users/delete")
async def admin_user_delete(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    accounts.delete_user(str(body.get("id") or ""))
    return JSONResponse({"ok": True})


@app.get("/api/admin/my-company")
def admin_my_company(request: Request):
    """An Enterprise account's own company. Only its owner may change the seats."""
    acct = accounts.account_for_token(request.headers.get("authorization"))
    if acct.get("plan") != "enterprise" or not acct.get("company"):
        raise HTTPException(status_code=403, detail="Enterprise account required")
    company = next(
        (c for c in accounts.list_companies() if c.get("_id") == acct["company"]["id"]),
        None,
    )
    can_manage = bool(company) and (company.get("ownerEmail") or "").lower() == (acct.get("email") or "")
    return JSONResponse({"company": company, "account": acct, "canManage": can_manage})


@app.get("/api/admin/companies")
def admin_companies(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse({"companies": accounts.list_companies()})


@app.post("/api/admin/companies")
async def admin_company_create(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    return JSONResponse(accounts.create_company(
        body.get("name") or "", body.get("ownerEmail") or "",
        plan=body.get("plan") or "Enterprise", status=body.get("status") or "active",
        employees=body.get("employees") or [],
    ))


@app.post("/api/admin/companies/employee-add")
async def admin_company_add_employee(request: Request):
    body = await request.json()
    _admin_or_enterprise(request, str(body.get("companyId") or ""))
    return JSONResponse(accounts.add_employee(
        str(body.get("companyId") or ""), str(body.get("email") or "")
    ))


@app.post("/api/admin/companies/employee-remove")
async def admin_company_remove_employee(request: Request):
    body = await request.json()
    _admin_or_enterprise(request, str(body.get("companyId") or ""))
    return JSONResponse(accounts.remove_employee(
        str(body.get("companyId") or ""), str(body.get("email") or "")
    ))


@app.post("/api/admin/companies/delete")
async def admin_company_delete(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    accounts.delete_company(str(body.get("id") or ""))
    return JSONResponse({"ok": True})


@app.post("/api/admin/companies/subscription")
async def admin_company_subscription(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    return JSONResponse(accounts.update_company_subscription(
        str(body.get("id") or ""), body.get("plan") or "Enterprise",
        body.get("status") or "active",
    ))


def _admin_or_enterprise(request: Request, company_id: str) -> dict:
    """Admins manage every company; otherwise only the owner of an Enterprise
    company may change that company's seats (never another company's)."""
    auth = request.headers.get("authorization")
    try:
        admin.verify_admin(auth)
        return {"role": "admin"}
    except HTTPException:
        pass
    acct = accounts.account_for_token(auth)
    if acct.get("plan") != "enterprise" or not acct.get("company"):
        raise HTTPException(status_code=403, detail="Enterprise account required")
    if acct["company"].get("id") != company_id:
        raise HTTPException(status_code=403, detail="You can only manage your own company")
    company = next((c for c in accounts.list_companies() if c.get("_id") == company_id), None)
    if not company or (company.get("ownerEmail") or "").lower() != (acct.get("email") or ""):
        raise HTTPException(status_code=403, detail="Only the company owner can change its seats")
    return acct


# ── ads (sponsored local professionals) ─────────────────────────────────────

# Vercel refuses request bodies over ~4.5 MB; the CMS shrinks pictures in the
# browser first, so this limit only stops a stray huge upload.
AD_UPLOAD_MAX = 15 * 1024 * 1024


@app.get("/api/ads")
def api_ads(request: Request):
    """Sponsored professionals shown above the map: for a selection, the
    campaigns serving its ZIP codes plus Houston-wide ones; with nothing
    selected, the campaigns set to show anyway. Never cached."""
    q = request.query_params
    boundary = q.get("boundary") or ""
    zips: list[str] = []
    ids: list[int] = []
    try:
        ids = _selected_from_query(q)
        if boundary in engine.RS_BOUNDARIES and ids:
            zips = engine.zips_for_selection(boundary, engine.valid_poly_ids(boundary, ids[:400]))
    except Exception as exc:  # noqa: BLE001 - sponsors are optional; never break the report
        print(f"[ads] zip lookup failed: {exc}")
    return JSONResponse(
        {"zips": zips, "ads": ads.ads_for_zips(zips, selected=bool(ids))},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/admin/ads")
def admin_ads_list(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    return JSONResponse({
        "ads": ads.list_ads(),
        "categories": ads.CATEGORIES,
        "knownZips": ads.known_zips(),
    })


async def _ad_form(request: Request) -> tuple[dict, bytes | None]:
    form = await request.form()
    media = form.get("media")
    content = None
    if media is not None and getattr(media, "filename", ""):
        content = await media.read()
        if len(content) > AD_UPLOAD_MAX:
            raise HTTPException(status_code=400, detail="The picture is too large to upload")
    fields = {k: form.get(k) for k in ("id", "title", "category", "headline", "contactName", "phone",
                                       "email", "website", "zips", "beneficiaryName", "endDate", "imageFit", "showAlways", "theme")}
    return {k: (str(v) if v is not None else "") for k, v in fields.items()}, content


@app.post("/api/admin/ads")
async def admin_ad_create(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    form, content = await _ad_form(request)
    return JSONResponse(ads.create_ad(form, content))


@app.post("/api/admin/ads/edit")
async def admin_ad_edit(request: Request):
    """Edit a campaign; an attached picture replaces the current one."""
    admin.verify_admin(request.headers.get("authorization"))
    form, content = await _ad_form(request)
    return JSONResponse(ads.edit_ad(form["id"], form, content))


@app.post("/api/admin/ads/update")
async def admin_ad_update(request: Request):
    """Pause / resume a campaign or change its end date."""
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    ads.update_ad(
        str(body.get("id") or ""),
        status=body.get("status"),
        end_date=body.get("endDate"),
    )
    return JSONResponse({"ok": True})


@app.post("/api/admin/ads/delete")
async def admin_ad_delete(request: Request):
    admin.verify_admin(request.headers.get("authorization"))
    body = await request.json()
    ads.delete_ad(str(body.get("id") or ""))
    return JSONResponse({"ok": True})


@app.post("/api/chat")
async def api_chat(request: Request):
    """Ressy (AI assistant) — Gemini with tools over the live dataset."""
    import chat

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    context = body.get("context") or {}
    # Ressy is for registered members (signed in, email verified): it costs a
    # Gemini call per message, so guests are asked to create a free account.
    if not accounts.member_claims(request.headers.get("authorization")):
        return JSONResponse(
            {"detail": "register", "reply": "Please sign in to chat with Ressy.", "actions": []},
            status_code=401,
        )
    try:
        out = chat.reply(body.get("messages") or [], context)
        used = out.pop("usage", None) or {}
        usage.record(_uid_of(request), "chat", geminiCalls=used.get("calls", 0),
                     geminiIn=used.get("in", 0), geminiOut=used.get("out", 0))
        return JSONResponse(out)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"reply": f"The assistant is unavailable right now ({str(exc)[:160]}).",
             "actions": []},
            status_code=200,
        )


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"
