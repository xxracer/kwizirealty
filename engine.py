"""
engine.py — RESDOGS' data engine.

Two stages, exactly like the app we are porting:

  1. FILTERS + AGGREGATES  → run in Postgres (Cloud SQL) via the connector's
     `_executeReturning`. The database does the WHERE + the GROUP BY; Python
     never pulls 700k rows to the server.

  2. POINT-IN-POLYGON      → run in Python with shapely, because Cloud SQL has
     no PostGIS. The rows that carry coordinates are assigned to the polygon
     that contains them ("smallest containing polygon wins" — the reference
     app's semantics), and the per-polygon medians come out of that.

The result is one dict per polygon:
    {poly_id, name, value, count, ...}
which the map draws and the report reads.
"""

import json
from datetime import datetime, timedelta, timezone
import math
import os
import threading
import time
from collections import defaultdict

from shapely.geometry import Point, shape
from shapely.strtree import STRtree

import firebase_data as fd
import md_data
from metrics import (
    DEFAULT_FILTERS,
    METRIC_BY_KEY,
    period_window,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
def _pick_cache_dir() -> str:
    """Where downloaded GeoPackages are kept.

    Locally: next to the app, so they survive restarts. On a serverless host
    the app folder is read-only (Vercel: /var/task, and the VERCEL variable is
    not always visible at runtime), so test for writability instead of
    guessing from the environment, and fall back to the temp folder.
    """
    import tempfile
    candidates = [
        os.environ.get("RESDOGS_CACHE_DIR"),
        os.path.join(BASE_DIR, "data", "boundaries"),
        os.path.join(tempfile.gettempdir() or "/tmp", "resdogs-boundaries"),
    ]
    for d in candidates:
        if not d:
            continue
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, f".write-test-{os.getpid()}")
            with open(probe, "w") as fh:
                fh.write("ok")
            os.remove(probe)
            return d
        except OSError:
            continue
    return candidates[-1]


GEOM_CACHE_DIR = _pick_cache_dir()
R2_BASE = "https://pub-d823dd0101cc46d5987fa365053fb26e.r2.dev"

# ── Data source: Real_Stat's tables (shared, authoritative) ─────────────────
#
# `scripts/monthly_update.py` (houston-realestate) is the ONLY writer of the
# property data: it ingests the MLS CSVs into `sales` / `rentals`, spatially
# joins every row to the boundary GeoPackages (integer poly_id_* = row index
# in the .gpkg) and syncs to MotherDuck. RESDOGS reads those same tables, so
# both apps show the same numbers.
#
# The subquery below exposes them under the column names RESDOGS' queries use,
# applying the same rules RESDOGS' own CSV import applied (cms_import.py):
# zeros become NULL, rows without a price or coordinates are skipped, baths =
# full + half. Nothing is created in the database — it is read-only.
_SOURCE_COLS = """
    "MLS Number" AS mls_number,
    "Address" AS address,
    "City/Location" AS city,
    CAST("Zip" AS VARCHAR) AS zip,
    "Close Price" AS close_price,
    nullif("Original List Price", 0) AS list_price,
    coalesce(nullif("Price Sq Ft Sold", 0), nullif("Prc/SF", 0),
             CASE WHEN "SF" > 0 THEN "Close Price" / "SF" END) AS price_per_sqft,
    nullif("SF", 0) AS sqft,
    nullif("Lot Size", 0) AS lot_size,
    nullif("BR", 0) AS br,
    nullif(coalesce("FB", 0) + coalesce("HB", 0), 0) AS baths,
    nullif("YB", 0) AS year_built,
    nullif("DOM", 0) AS dom,
    nullif("CDOM", 0) AS cdom,
    strftime("Close Date", '%Y-%m-%d') AS close_date,
    year("Close Date") AS close_year,
    epoch_ms("Close Date") AS close_date_ts,
    year("Close Date") AS dataset_year,
    nullif("Maint Fee Amt", 0) AS maint_fee,
    nullif("Tax Rate", 0) AS tax_rate,
    nullif("Tax Year", 0) AS tax_year,
    nullif("Tax Amount", 0) AS tax_amount,
    "Subdivision" AS subdivisions,
    "School District" AS school_district,
    "School Elementary" AS elementary,
    "School Middle" AS middle,
    "School High" AS highschools,
    "Market Area" AS market_area,
    "Property Type" AS property_type,
    "Property Sub Type" AS property_sub_type,
    "Pool Private" AS pool,
    "Latitude" AS lat,
    "Longitude" AS lng,
    NULL::VARCHAR AS upload_session_id,
    poly_id_subdivisions, poly_id_zip, poly_id_elem, poly_id_middle,
    poly_id_high, poly_id_neighbors, poly_id_isd
"""
_SOURCE_WHERE = '"Close Price" > 0 AND "Latitude" IS NOT NULL AND "Longitude" IS NOT NULL'
SOURCE = (
    f"(SELECT {_SOURCE_COLS}, 'sale' AS listing_type FROM sales WHERE {_SOURCE_WHERE} "
    f"UNION ALL "
    f"SELECT {_SOURCE_COLS}, 'rent' AS listing_type FROM rentals WHERE {_SOURCE_WHERE}) AS properties"
)

# RESDOGS boundary key → (Real_Stat GeoPackage on R2, poly_id column).
# poly_id = the feature's row index in that .gpkg (Real_Stat's load_boundary).
RS_BOUNDARIES = {
    "subdivisions": ("subdivisions", "poly_id_subdivisions"),
    "neighborhoods": ("neighbors", "poly_id_neighbors"),
    "zipcodes": ("zip", "poly_id_zip"),
    "highschools": ("high", "poly_id_high"),
    "elementary": ("elem", "poly_id_elem"),
    "middle": ("middle", "poly_id_middle"),
}

# ── SQL helpers ──────────────────────────────────────────────────────────────


# Home type filter. Sales describe the home in "Property Type" (Free Standing,
# Patio Home, Duplex, ...; sometimes several), rentals in "Property Sub Type"
# (Single Family Detached, Townhouse Condominium, ...). Both are folded into
# one choice: single-family homes (the default), everything else, or all.
HOME_TYPES = {"single-family": "Single-family homes", "other": "Other types"}
HOME_TYPE_ALL = "all"


def _home_type_key(value) -> str:
    """A filter value as a HOME_TYPES key (old saved sessions stored raw
    Property Type values such as "Free Standing")."""
    v = str(value or "").strip()
    if v in HOME_TYPES or v == HOME_TYPE_ALL:
        return v
    return "single-family" if ("Free Standing" in v or v == "Single Family Detached") else "other"


def _home_type_sql(values, type_col: str, sub_type_col: str) -> str:
    """SQL condition for the Property Type filter, or "" for no filter."""
    keys = {_home_type_key(v) for v in (values or [])}
    if not keys or HOME_TYPE_ALL in keys or keys >= set(HOME_TYPES):
        return ""
    single = (f"(coalesce(CAST({type_col} AS VARCHAR), '') LIKE '%Free Standing%' "
              f"OR coalesce(CAST({sub_type_col} AS VARCHAR), '') = 'Single Family Detached')")
    return single if "single-family" in keys else f"(NOT {single})"


def _sql_escape(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return "NULL"
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def _filter_sql(f: dict) -> tuple[str, list]:
    """Build the WHERE clause for the property filters.

    A bound applies only when the user NARROWS it past the default (a min
    above the default min, or a max below the default max). Untouched
    filters filter nothing, exactly like Real_Stat — the old always-on
    defaults silently dropped e.g. every home built before 1920, so area
    counts disagreed with Real_Stat's for the same data.

    Rows with a NULL in a bounded column are kept: the reference app coerces
    them to 0, which would silently delete every row without a year/bed count.
    Keeping them is the conservative choice and matches the CSVs.
    """
    parts = ["upload_session_id IS NULL"]
    d = DEFAULT_FILTERS

    def _v(key: str) -> float:
        val = f.get(key)
        if val is None:
            return d[key]
        try:
            return float(val)
        except (TypeError, ValueError):
            return float(d[key])

    def _narrowed(expr: str, lo_key: str, hi_key: str) -> str:
        """`expr >= lo AND expr <= hi`, with only the sides the user moved."""
        conds = []
        lo, hi = _v(lo_key), _v(hi_key)
        if lo > d[lo_key]:
            conds.append(f"{expr} >= {lo}")
        if hi < d[hi_key]:
            conds.append(f"{expr} <= {hi}")
        return " AND ".join(conds)

    def _between(col: str, lo_key: str, hi_key: str) -> None:
        cond = _narrowed(col, lo_key, hi_key)
        if cond:
            parts.append(f"({col} IS NULL OR ({cond}))")

    # The Sale Price range binds SALES only: on a lease row close_price is the
    # monthly rent, so "Sale Price >= $300,000" used to drop every lease (and
    # empty the rental metrics). Mirrors the rent rule below.
    sale_cond = _narrowed("close_price", "saleMin", "saleMax")
    if sale_cond:
        parts.append(f"(listing_type IS NOT DISTINCT FROM 'rent' OR close_price IS NULL OR ({sale_cond}))")
    _between("sqft", "sqftMin", "sqftMax")
    _between("year_built", "yearMin", "yearMax")
    _between("br", "bedsMin", "bedsMax")
    _between("baths", "bathsMin", "bathsMax")
    _between("lot_size", "lotSizeMin", "lotSizeMax")

    # List-to-sale: only filter when the user actually narrows the range.
    # The old app (and the CSVs) count every closed sale by default; forcing
    # 50–150 here silently dropped legitimate outliers (e.g. a 152.6% sale),
    # which is why an area showed 913 instead of 915 properties.
    if _v("l2sMin") > d["l2sMin"] or _v("l2sMax") < d["l2sMax"]:
        parts.append(
            "(list_price IS NULL OR list_price <= 0 OR "
            f"(close_price * 100.0 / list_price) BETWEEN {_v('l2sMin')} AND {_v('l2sMax')})"
        )

    # Days on market: cdom when set, otherwise dom.
    dom_cond = _narrowed("coalesce(nullif(cdom, 0), dom, 0)", "domMin", "domMax")
    if dom_cond:
        parts.append(f"({dom_cond})")

    # Price per sqft falls back to close_price / sqft when the column is empty.
    ppsf_expr = "coalesce(nullif(price_per_sqft, 0), CASE WHEN sqft > 0 THEN close_price::numeric / sqft END)"
    ppsf_cond = _narrowed(ppsf_expr, "pricePerSqftMin", "pricePerSqftMax")
    if ppsf_cond:
        # A sale-price scale ($0–$5,000/sq.ft.): rents are about $1/sq.ft., so
        # the range binds sales only, like Sale Price.
        parts.append(f"(listing_type IS NOT DISTINCT FROM 'rent' OR {ppsf_expr} IS NULL OR ({ppsf_cond}))")

    # The rent range binds REAL rents only (owner rule: a sale row has no rent).
    rent_cond = _narrowed("close_price", "rentMin", "rentMax")
    if rent_cond:
        parts.append(f"(listing_type IS DISTINCT FROM 'rent' OR ({rent_cond}))")

    home = _home_type_sql(f.get("propertyTypes"), "property_type", "property_sub_type")
    if home:
        parts.append(home)

    pool = f.get("pool", "any")
    if pool == "yes":
        parts.append("pool IS TRUE")
    elif pool == "no":
        parts.append("pool IS NOT TRUE")

    cities = f.get("cities") or []
    if cities:
        parts.append("city IN (" + ", ".join(_sql_escape(c) for c in cities) + ")")

    districts = f.get("schoolDistricts") or []
    if districts:
        parts.append("school_district IN (" + ", ".join(_sql_escape(c) for c in districts) + ")")

    for col, key in (("elementary", "elementary"), ("middle", "middle"), ("highschools", "highschools")):
        vals = f.get(key) or []
        if vals:
            parts.append(f"{col} IN (" + ", ".join(_sql_escape(v) for v in vals) + ")")

    return " AND ".join(parts), []


_ref_date = {"value": None, "first": None, "at": 0.0}
_REF_DATE_TTL = 300.0       # same lifetime as the aggregate cache
_REF_DATE_RETRY = 30.0      # after a failed lookup, try again this soon


def reference_date():
    """The dataset's last close date — the anchor the original app used for
    its rolling windows, so its "5 years" and ours select the same rows.

    Re-read every _REF_DATE_TTL seconds: monthly_update.py adds a new month
    to the shared tables without telling this process, and a date cached
    forever kept "Last 12 months" ending on the previous month.
    """
    from datetime import datetime as _dt

    now = time.time()
    ttl = md_data.cache_ttl(_REF_DATE_TTL)   # long while the version marker works
    if _ref_date["value"] is not None and now - _ref_date["at"] < ttl:
        return _ref_date["value"]
    try:
        rows = fd.sql_rows(
            f"SELECT min(NULLIF(close_date,'')) AS mn, max(NULLIF(close_date,'')) AS mx "
            f"FROM {SOURCE} WHERE upload_session_id IS NULL",
            use_cache=False,
        )
        row = (rows[0] or {}) if rows else {}
        _ref_date["value"] = _dt.strptime(str(row.get("mx"))[:10], "%Y-%m-%d")
        try:
            _ref_date["first"] = _dt.strptime(str(row.get("mn"))[:10], "%Y-%m-%d")
        except ValueError:
            _ref_date["first"] = None
        _ref_date["at"] = now
    except Exception as exc:  # noqa: BLE001
        print(f"[engine] reference date lookup failed: {exc}")
        if _ref_date["value"] is None:
            _ref_date["value"] = _dt.now()
        # Keep the last good date, but retry soon instead of in 5 minutes.
        _ref_date["at"] = now - _REF_DATE_TTL + _REF_DATE_RETRY
    return _ref_date["value"]


def first_date():
    """The dataset's first close date (start of "All data"), or None."""
    reference_date()   # refreshes both dates together
    return _ref_date["first"]


CARD_WINDOW_DAYS = (30, 60, 90, 180)   # the Sales · Tax · Rent / Market Health choices
DEFAULT_CARD_WINDOW_DAYS = 90
# Rental Yield and Deal Finder need more sales for their medians / benchmarks.
LONG_WINDOW_DAYS = (90, 180, 365)
DEFAULT_LONG_WINDOW_DAYS = 365


def window_dates(days: int | None, period: str) -> tuple:
    """(start, end) datetimes of a card window: the last `days` days up to the
    last close date, or (days 0/None) the report's whole Time Period."""
    ref = reference_date().replace(hour=0, minute=0, second=0, microsecond=0)
    if days:
        return ref - timedelta(days=int(days)), ref
    win = period_window(period, ref)
    if win["startTs"] is not None:
        start = datetime.fromtimestamp(win["startTs"] / 1000, tz=timezone.utc).replace(tzinfo=None)
        return start, ref
    if win["datasetYearMin"] is not None:
        y0, y1 = int(win["datasetYearMin"]), int(win["datasetYearMax"] or win["datasetYearMin"])
        return datetime(y0, 1, 1), min(ref, datetime(y1, 12, 31))
    return (first_date() or ref.replace(year=ref.year - 5)), ref


def _days_sql(days: int) -> str:
    """close_date_ts clause for the last `days` days, ending (inclusive) on the last close date."""
    start, end = window_dates(days, "")
    start_ms = int(start.replace(tzinfo=timezone.utc).timestamp() * 1000)
    end_ms = int((end + timedelta(days=1)).replace(tzinfo=timezone.utc).timestamp() * 1000) - 1
    return f"close_date_ts >= {start_ms} AND close_date_ts <= {end_ms}"


def _period_sql(period: str) -> str:
    """The period clause — rolling windows anchored on the last close date,
    calendar-year buckets on dataset_year."""
    win = period_window(period, reference_date())
    parts = []
    if win["startTs"] is not None:
        parts.append(f"close_date_ts >= {int(win['startTs'])}")
    if win["endTs"] is not None:
        parts.append(f"close_date_ts <= {int(win['endTs'])}")
    if win["datasetYearMin"] is not None:
        parts.append(f"dataset_year >= {int(win['datasetYearMin'])}")
    if win["datasetYearMax"] is not None:
        parts.append(f"dataset_year <= {int(win['datasetYearMax'])}")
    return " AND ".join(parts)


def _kind_clause(metric: dict) -> str:
    """Which rows feed the metric.

    Sale metrics read CLOSED sales only: the table also holds active listings
    (`close_date` empty — the "Current for Sale" uploads, duplicated under
    year 0 and 2025) and tax rows. Including either skews the median and
    inflates the property count.
    """
    kind = metric["kind"]
    if kind == "sale":
        # A closed sale has a close DATE. The active-listing uploads carry a
        # timestamp but an empty close_date, and they appear twice (year 0 and
        # 2025) — counting them would inflate both the median and the count.
        return (
            "coalesce(listing_type, 'sale') NOT IN ('rent', 'tax') "
            "AND close_date IS NOT NULL AND close_date <> ''"
        )
    if kind == "rent":
        # Closed leases only: the "Current for Rent" rows (no lease date) are
        # active listings, not rental comps — the old app kept them in a
        # separate table and never used them for the rental median.
        return "listing_type = 'rent' AND close_date IS NOT NULL AND close_date <> ''"
    if kind == "both":
        return "coalesce(listing_type, 'sale') <> 'tax'"
    return ""


# ── Geometry ─────────────────────────────────────────────────────────────────

_geom_lock = threading.Lock()
_geom_cache: dict[str, dict] = {}
_geojson_cache: dict[str, dict] = {}


def _download(url: str, dest: str) -> str:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "kwizi-resdogs"})
    with urllib.request.urlopen(req, timeout=300) as r:
        data = r.read()
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as fh:
        fh.write(data)
    return dest


def _features_from_motherduck(boundary: str) -> list[dict]:
    """Boundary polygons stored in MotherDuck `geo_files` (no Firebase needed)."""
    try:
        import md_data

        con = md_data._connection()
        row = con.execute(
            "SELECT content FROM geo_files WHERE boundary = ?", [boundary]
        ).fetchone()
        if row and row[0]:
            import json

            fc = json.loads(row[0])
            return fc.get("features") or []
    except Exception as exc:  # noqa: BLE001
        print(f"[engine] MotherDuck boundary {boundary} unavailable: {exc}")
    return []


def invalidate_boundary(boundary: str) -> None:
    """Drop the cached geometry after an admin upload."""
    with _geom_lock:
        _geom_cache.pop(boundary, None)
        _geojson_cache.pop(boundary, None)
        _poly_index_cache.pop(boundary, None)
    with _index_lock:
        _index_cache.pop(boundary, None)


_BUNDLED_FILES = {
    "subdivisions": "subdivisions",
    "neighborhoods": "neighborhoods",
    "elementary": "elementary",
    "highschools": "highschools",
    "middle": "middle",
    "zipcodes": "zipcodes",
}


def _features_from_bundled(boundary: str) -> list[dict]:
    """Polygons shipped WITH the app (static/geojson/*.geojson.gz).

    This is the source that cannot fail because of Firebase billing (402) or
    network problems: the file travels with the deployment.
    """
    name = _BUNDLED_FILES.get(boundary)
    if not name:
        return []
    import gzip
    import json

    base = os.path.join(BASE_DIR, "static", "geojson", name)
    for path in (base + ".geojson.gz", base + ".geojson"):
        if not os.path.exists(path):
            continue
        try:
            data = open(path, "rb").read()
            if path.endswith(".gz"):
                data = gzip.decompress(data)
            fc = json.loads(data.decode("utf-8"))
            feats = fc.get("features") or []
            if feats:
                return feats
        except Exception as exc:  # noqa: BLE001
            print(f"[engine] bundled {boundary} unreadable: {exc}")
    return []


def boundary_features(boundary: str) -> list[dict]:
    """The polygons for a boundary class, as GeoJSON features.

    The six Real_Stat boundaries come ONLY from Real_Stat's GeoPackages on R2
    (published by monthly_update.py), with poly_id = row index in the .gpkg —
    the same ids the shared tables carry. A changed file on R2 is picked up
    automatically (checked every _R2_CHECK_EVERY seconds).

    Other classes (Custom Areas) keep the CMS → MotherDuck → bundled chain.
    """
    rs = boundary in RS_BOUNDARIES
    if rs:
        layer = RS_BOUNDARIES[boundary][0]
        before = r2_version(f"{layer}.gpkg")
        path = _ensure_rs_gpkg(layer)
        after = r2_version(f"{layer}.gpkg")
        if before and after and before != after:
            print(f"[engine] {layer}.gpkg changed on R2 — reloading {boundary}")
            invalidate_boundary(boundary)

    with _geom_lock:
        if boundary in _geom_cache:
            return _geom_cache[boundary]

    features: list[dict] = []
    if rs:
        if path:
            features = _features_from_rs(boundary, path)
        else:
            _note_boundary_error(boundary, _r2_errors.get(f"{layer}.gpkg") or f"{layer}.gpkg unavailable")
    else:
        try:
            fc = fd.fetch_boundary_geojson(boundary)
            if fc.get("features"):
                features = fc["features"]
        except Exception as exc:  # noqa: BLE001 - fall back
            print(f"[engine] CMS boundary for {boundary} unavailable: {exc}")
        if not features:
            features = _features_from_motherduck(boundary)
        if not features:
            features = _features_from_bundled(boundary)

    # A single NULL geometry makes the whole collection invalid for MapLibre
    # (the map then draws nothing at all), and degenerate rings make shapely
    # drop a polygon from the assignment index. Repair both here — every
    # consumer indexes into THIS list, so the map and the values stay aligned.
    valid = []
    skipped = 0
    for feat in features:
        geom = feat.get("geometry") or {}
        if not geom.get("type") or geom.get("coordinates") is None:
            skipped += 1
            continue
        clean = _sanitize_geometry(geom)
        if clean is None:
            skipped += 1
            continue
        feat = {**feat, "geometry": clean}
        valid.append(feat)
    if skipped:
        print(f"[engine] {boundary}: {len(valid)} features kept, {skipped} dropped")

    # Two different polygons often share a name (e.g. two "RIVERSIDE PARK").
    # Grouping by that name merged their properties and gave both areas the
    # same number. Give duplicates a stable suffix (their ZIP when available)
    # so each polygon keeps its own stats.
    from collections import Counter

    raw_names = [_feature_name(f) for f in valid]
    base_names = [fd.clean_boundary_name(r) for r in raw_names]
    totals = Counter(base_names)
    seen = Counter()
    for pos, (feat, raw, base) in enumerate(zip(valid, raw_names, base_names)):
        name = base
        suffix = ""
        if base and totals[base] > 1:
            seen[base] += 1
            props = feat.setdefault("properties", {})
            zipc = props.get("Zip_Code")
            suffix = f" ({zipc})" if zipc not in (None, "") else f" #{seen[base]}"
            candidate = base + suffix
            if candidate in totals:  # the ZIP alone was not unique
                suffix = f" #{seen[base]}"
                candidate = base + suffix
            name = candidate
            totals[name] += 1
        props = feat.setdefault("properties", {})
        props["base_name"] = base
        props["name"] = name
        # Real_Stat's model: a polygon is referenced by an integer poly_id.
        # Real_Stat boundaries carry their .gpkg row index (set by the loader,
        # stable even when a row with no geometry is skipped); other classes
        # use their position in this list.
        if not rs:
            props["poly_id"] = pos
        props["label"] = _display_label(raw) + suffix
    features = valid

    with _geom_lock:
        # Never remember a failed load: an empty list cached here kept the map
        # blank for the instance's whole life after one bad download.
        if features or not rs:
            _geom_cache[boundary] = features
    if rs and features:
        _boundary_errors.pop(boundary, None)
    return features


_R2_CHECK_EVERY = 600.0          # seconds between freshness checks per file
_r2_state: dict[str, dict] = {}   # file name -> {"etag": str, "checked": float}
_r2_lock = threading.Lock()
_r2_errors: dict[str, str] = {}   # file name -> last check/download error


def _r2_etag(fname: str) -> str | None:
    """The R2 object's current version (ETag, or Last-Modified)."""
    import urllib.request
    req = urllib.request.Request(
        f"{R2_BASE}/{fname}", method="HEAD", headers={"User-Agent": "kwizi-resdogs"}
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.headers.get("ETag") or r.headers.get("Last-Modified")


def _ensure_rs_gpkg(layer: str) -> str | None:
    """Local copy of Real_Stat's <layer>.gpkg, re-downloaded when R2 changes."""
    return ensure_r2_file(f"{layer}.gpkg")


def r2_version(fname: str) -> str | None:
    return (_r2_state.get(fname) or {}).get("etag")


def ensure_r2_file(fname: str) -> str | None:
    """Local copy of a Real_Stat file on R2 (.gpkg / .pmtiles), re-downloaded
    when R2 has a new version (checked every _R2_CHECK_EVERY seconds)."""
    local = os.path.join(GEOM_CACHE_DIR, fname)
    sidecar = local + ".etag"
    now = time.time()
    with _r2_lock:
        st = _r2_state.get(fname)
        if st and os.path.exists(local) and now - st["checked"] < _R2_CHECK_EVERY:
            return local
        stored = None
        if os.path.exists(sidecar):
            with open(sidecar, encoding="utf-8") as fh:
                stored = fh.read().strip() or None
        try:
            etag = _r2_etag(fname)
        except Exception as exc:  # noqa: BLE001 - offline: keep the local copy
            print(f"[engine] R2 check for {fname} failed: {exc}")
            _r2_errors[fname] = f"R2 check failed: {type(exc).__name__}: {exc}"[:300]
            etag = None
        if not os.path.exists(local) or (etag and etag != stored):
            try:
                _download(f"{R2_BASE}/{fname}", local + ".tmp")
                os.replace(local + ".tmp", local)
                if etag:
                    with open(sidecar, "w", encoding="utf-8") as fh:
                        fh.write(etag)
                stored = etag
                print(f"[engine] downloaded {fname} ({etag})")
            except Exception as exc:  # noqa: BLE001
                print(f"[engine] R2 download of {fname} failed: {exc}")
                _r2_errors[fname] = f"R2 download failed: {type(exc).__name__}: {exc}"[:300]
                if not os.path.exists(local):
                    return None
        _r2_state[fname] = {"etag": etag or stored, "checked": now}
        return local


def _rs_name_col(columns: list[str], boundary: str) -> str | None:
    """Real_Stat's _name_col(): the same name column per boundary kind."""
    if boundary == "zipcodes":
        cands = ["Zip_Code", "ZIP", "Zip", "ZipCode", "ZCTA5CE10", "GEOID10", "GEOID", "NAME"]
    elif boundary in ("elementary", "middle", "highschools"):
        cands = ["Name", "SCHOOL", "SCHOOLNAME", "SCHOOL_NAME", "NAME", "CAMPUS",
                 "CAMPUSNAME", "ZONE", "ZONENAME"]
    elif boundary == "neighborhoods":
        cands = ["name", "Name", "NAME", "neighborhood", "Neighborhood", "NEIGHBORHOOD"]
    else:
        cands = ["Subdivision", "SUBDIVISION", "Name", "NAME", "Neighborhood", "NEIGHBORHOOD"]
    for c in cands:
        if c in columns:
            return c
    return columns[0] if columns else None


_boundary_errors: dict[str, str] = {}   # boundary -> last load error (for /api/diag)


def _note_boundary_error(boundary: str, msg: str) -> None:
    print(f"[engine] {boundary}: {msg}")
    _boundary_errors[boundary] = msg[:300]


def _read_gpkg(path: str):
    """Read a GeoPackage's first feature table with the standard library.

    A GeoPackage is a SQLite database, so no GDAL/pyogrio is needed (that
    native library is the piece most likely to break on serverless hosts).
    Returns (crs, columns, {column: values}, [wkb or None]) in fid order —
    the order GDAL/geopandas read, so row index == Real_Stat's poly_id.
    """
    import sqlite3

    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        table, gcol, srs_id = con.execute(
            "SELECT c.table_name, g.column_name, g.srs_id FROM gpkg_contents c "
            "JOIN gpkg_geometry_columns g ON g.table_name = c.table_name "
            "WHERE c.data_type = 'features' ORDER BY c.rowid LIMIT 1"
        ).fetchone()
        org = con.execute(
            "SELECT organization, organization_coordsys_id FROM gpkg_spatial_ref_sys "
            "WHERE srs_id = ?", (srs_id,)
        ).fetchone()
        crs = f"{org[0]}:{org[1]}" if org else f"EPSG:{srs_id}"
        info = con.execute(f'PRAGMA table_info("{table}")').fetchall()
        pk = next((r[1] for r in info if r[5]), None)
        columns = [r[1] for r in info if r[1] != gcol and r[1] != pk]
        cols_sql = ", ".join(f'"{c}"' for c in [gcol] + columns)
        order = f' ORDER BY "{pk}"' if pk else " ORDER BY rowid"
        rows = con.execute(f'SELECT {cols_sql} FROM "{table}"{order}').fetchall()
    finally:
        con.close()

    env_size = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    geometry = []
    for row in rows:
        blob = row[0]
        if not blob or blob[:2] != b"GP" or (blob[3] >> 4) & 1:   # missing / empty
            geometry.append(None)
            continue
        flags = blob[3]
        geometry.append(bytes(blob[8 + env_size.get((flags >> 1) & 7, 0):]))
    by_name = {c: [r[i + 1] for r in rows] for i, c in enumerate(columns)}
    return crs, columns, by_name, geometry


def _features_from_rs(boundary: str, path: str) -> list[dict]:
    """Real_Stat's GeoPackage as features, poly_id = .gpkg row index.

    Mirrors Real_Stat's load_boundary(): make_valid + simplify(0.0001,
    preserve_topology). A row without usable geometry is skipped, but every
    other row keeps its own index, so the ids always match the tables.
    """
    import shapely
    try:
        crs, columns, by_name, geometry = _read_gpkg(path)
    except Exception as exc:  # noqa: BLE001
        _note_boundary_error(boundary, f"cannot read {os.path.basename(path)}: {exc}")
        return []
    # Real_Stat's load_boundary() reprojects to EPSG:4326; do the same.
    # subdivisions.gpkg is stored in Web Mercator (EPSG:3857), whose inverse
    # is closed-form — no pyproj needed.
    crs = str(crs or "EPSG:4326").upper()
    mercator = any(code in crs for code in ("3857", "900913", "102100", "102113"))
    if not mercator and "4326" not in crs and "CRS84" not in crs:
        _note_boundary_error(boundary, f"unsupported CRS {crs}; expected EPSG:4326 or 3857")
        return []

    def _to_wgs84(xy):
        import numpy as np
        r = 6378137.0
        lon = np.degrees(xy[:, 0] / r)
        lat = np.degrees(2.0 * np.arctan(np.exp(xy[:, 1] / r)) - np.pi / 2.0)
        return np.column_stack([lon, lat])

    name_col = _rs_name_col(columns, boundary)

    def _val(col, i):
        if col not in by_name:
            return None
        v = by_name[col][i]
        return v.item() if hasattr(v, "item") else v

    features = []
    for i, wkb in enumerate(geometry):
        if wkb is None:
            continue
        try:
            geom = shapely.from_wkb(bytes(wkb))
            if mercator:
                geom = shapely.transform(geom, _to_wgs84)
            geom = shapely.make_valid(geom)
            geom = shapely.simplify(geom, 0.0001, preserve_topology=True)
            if geom.geom_type == "GeometryCollection":
                # make_valid can return polygons + stray lines/points; keep
                # the polygonal parts (dropping the feature lost its data).
                parts = [p for p in shapely.get_parts(geom)
                         if p.geom_type in ("Polygon", "MultiPolygon")]
                geom = shapely.union_all(parts) if parts else None
        except Exception:  # noqa: BLE001
            continue
        if geom is None or geom.is_empty:
            continue
        features.append({
            "type": "Feature",
            "geometry": geom.__geo_interface__,
            "properties": {
                "Name": _val(name_col, i) if name_col else "",
                "Zip_Code": _val("Zip_Code", i),
                "poly_id": int(i),
                # School zones: the TEA campus number links the zone to
                # tea_school_ratings (the ETA Score metrics).
                "campus": _val("TEA Campus Number", i),
            },
        })
    return features


def _sanitize_geometry(geom: dict):
    """Repair a GeoJSON polygon so shapely AND MapLibre can both use it.

    The CMS file contains rings with fewer than 4 points (degenerate), which
    makes `shape()` throw and silently drops the polygon from the assignment
    index — its area then gets attributed to the enclosing, larger polygon.
    Returns a GeoJSON geometry dict, or None when nothing usable remains.
    """
    import shapely
    from shapely.geometry import shape as _shape

    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not gtype or coords is None:
        return None

    def clean_ring(ring):
        if not isinstance(ring, (list, tuple)):
            return None
        pts = [p for p in ring if isinstance(p, (list, tuple)) and len(p) >= 2]
        if len(pts) < 4:
            return None
        if pts[0] != pts[-1]:
            pts.append(pts[0])
        return pts if len(pts) >= 4 else None

    if gtype == "Polygon":
        rings = [r for r in (clean_ring(r) for r in coords) if r]
        if not rings:
            return None
        cleaned = {"type": "Polygon", "coordinates": rings}
    elif gtype == "MultiPolygon":
        polys = []
        for poly in coords:
            rings = [r for r in (clean_ring(r) for r in poly) if r]
            if rings:
                polys.append(rings)
        if not polys:
            return None
        cleaned = {"type": "MultiPolygon", "coordinates": polys}
    else:
        return None

    try:
        obj = _shape(cleaned)
    except Exception:  # noqa: BLE001
        return None
    if obj.is_empty:
        return None
    if not obj.is_valid:
        obj = shapely.make_valid(obj)
        parts = [
            p for p in shapely.get_parts(obj)
            if p.geom_type in ("Polygon", "MultiPolygon")
        ]
        if not parts:
            return None
        obj = shapely.union_all(parts)
        if obj.is_empty:
            return None
    return obj.__geo_interface__


def _round_coords(value, ndigits: int = 5):
    """Round a GeoJSON coordinate tree (~1 m precision at 5 decimals).

    Shrinks the boundary payload a lot: the CMS file carries 12+ decimals
    that no zoom level can resolve."""
    if isinstance(value, (int, float)):
        return round(float(value), ndigits)
    if isinstance(value, (list, tuple)):
        return [_round_coords(v, ndigits) for v in value]
    return value


def geojson_payload(boundary: str) -> dict:
    """The polygons as a display-ready FeatureCollection (cached).

    Each feature carries `poly_id` (the reference everything uses, as in
    Real_Stat), `name` (normalized, for search) and `label` (the human name).
    """
    with _geom_lock:
        cached = _geojson_cache.get(boundary)
        if cached is not None:
            return cached

    out = []
    for feat in boundary_features(boundary):
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        out.append({
            "type": "Feature",
            "geometry": {
                "type": geom.get("type"),
                "coordinates": _round_coords(geom.get("coordinates")),
            },
            "properties": {
                "poly_id": int(props["poly_id"]),
                "name": fd.clean_boundary_name(props.get("name")),
                "label": props.get("label") or "",
            },
        })
    payload = {"type": "FeatureCollection", "features": out}
    with _geom_lock:
        _geojson_cache[boundary] = payload
    return payload


def _feature_name(feature: dict) -> str:
    props = feature.get("properties") or {}
    for key in ("name", "NAME", "Name", "Zip_Code", "Subdivision"):
        val = props.get(key)
        if val not in (None, ""):
            return str(val)
    return ""


def _display_label(raw) -> str:
    """Human label from the ORIGINAL boundary name (never the cleaned key,
    whose abbreviation folding can garble a name — "HOUSTON S")."""
    v = " ".join(str(raw or "").split())
    return v.title() if v.isupper() or v.islower() else v


# ── poly_id (Real_Stat-style polygon references) ────────────────────────────
#
# A polygon is referenced by an integer poly_id everywhere: in the shared
# tables (poly_id_* columns written by monthly_update.py), in the API and in
# the browser. For Real_Stat boundaries it is the row index in the .gpkg.

_poly_index_cache: dict[str, dict] = {}


def poly_index(boundary: str) -> dict:
    """{keys[pid], labels[pid], valid{pid}} — lists indexed by poly_id."""
    with _geom_lock:
        hit = _poly_index_cache.get(boundary)
        if hit is not None:
            return hit
    feats = boundary_features(boundary)
    size = max((int(f["properties"]["poly_id"]) for f in feats), default=-1) + 1
    keys, labels = [""] * size, [""] * size
    for feat in feats:
        props = feat.get("properties") or {}
        pid = int(props["poly_id"])
        keys[pid] = fd.clean_boundary_name(props.get("name"))
        labels[pid] = props.get("label") or fd.expand_boundary_name(props.get("name"))
    idx = {"keys": keys, "labels": labels,
           "valid": {int(f["properties"]["poly_id"]) for f in feats}}
    with _geom_lock:
        _poly_index_cache[boundary] = idx
    return idx


def valid_poly_ids(boundary: str, poly_ids) -> list[int]:
    """The poly_ids that exist in this boundary (others dropped)."""
    valid = poly_index(boundary)["valid"]
    out = []
    for p in poly_ids or []:
        try:
            i = int(p)
        except (TypeError, ValueError):
            continue
        if i in valid and i not in out:
            out.append(i)
    return out


def _selection_sql(col: str | None, poly_ids: list[int] | None) -> str:
    """` AND col IN (1, 2, 3)` for a selection of poly_ids (integers only).

    None = no selection (everything); [] = a selection that resolved to no
    polygon, which must match nothing, not silently become city-wide.
    """
    if poly_ids is None or col is None:
        return ""
    if not poly_ids:
        return " AND FALSE"
    return " AND " + col + " IN (" + ", ".join(str(int(p)) for p in poly_ids) + ")"


def _build_index(boundary: str):
    """(STRtree, geoms, names, poly_ids, base_names) for a boundary class."""
    features = boundary_features(boundary)
    geoms, names, feature_ids, base_names = [], [], [], []
    import shapely

    for feature_id, feat in enumerate(features):
        try:
            geom = shape(feat["geometry"])
        except Exception:  # noqa: BLE001
            continue
        if geom is None or geom.is_empty:
            continue
        if not geom.is_valid:
            # Self-intersecting rings make containment tests unreliable.
            fixed = shapely.make_valid(geom)
            if fixed.geom_type == "GeometryCollection":
                parts = [
                    p for p in shapely.get_parts(fixed)
                    if p.geom_type in ("Polygon", "MultiPolygon")
                ]
                fixed = shapely.union_all(parts) if parts else None
            geom = fixed
            if geom is None or geom.is_empty:
                continue
        name = fd.clean_boundary_name(_feature_name(feat))
        props = feat.get("properties") or {}
        base = fd.clean_boundary_name(props.get("base_name") or name)
        geoms.append(geom)
        names.append(name)
        feature_ids.append(int(props.get("poly_id", feature_id)))
        base_names.append(base)
    if not geoms:
        return None, [], [], [], []
    return STRtree(geoms), geoms, names, feature_ids, base_names


_index_cache: dict[str, tuple] = {}
_index_lock = threading.Lock()


def _get_index(boundary: str):
    with _index_lock:
        if boundary in _index_cache:
            return _index_cache[boundary]
    tree, geoms, names, fids, bases = _build_index(boundary)
    with _index_lock:
        _index_cache[boundary] = (tree, geoms, names, fids, bases)
    return tree, geoms, names, fids, bases


_zip_cover_cache: dict[tuple, list[str]] = {}


def zips_for_selection(boundary: str, poly_ids: list[int]) -> list[str]:
    """ZIP codes the selected areas lie in (for sponsored professionals).

    ZIP areas: their own names. Other boundaries: every ZIP polygon covering at
    least 10% of a selected area, and always the one covering most of it, so
    an edge that only touches a neighbouring ZIP does not count."""
    if boundary not in RS_BOUNDARIES or not poly_ids:
        return []
    if boundary == "zipcodes":
        keys = poly_index("zipcodes")["keys"]
        return sorted({keys[p] for p in poly_ids if 0 <= p < len(keys) and keys[p]})
    out: set[str] = set()
    _tree, geoms, _names, fids, _bases = _get_index(boundary)
    by_id = dict(zip(fids, geoms))
    ztree, zgeoms, znames, _zf, _zb = _get_index("zipcodes")
    if ztree is None:
        return []
    for pid in poly_ids:
        key = (boundary, int(pid))
        hit = _zip_cover_cache.get(key)
        if hit is None:
            hit = []
            geom = by_id.get(int(pid))
            if geom is not None and geom.area > 0:
                shares = []
                for i in ztree.query(geom):
                    try:
                        share = zgeoms[i].intersection(geom).area / geom.area
                    except Exception:  # noqa: BLE001 - invalid geometry: skip it
                        continue
                    if share > 0 and znames[i]:
                        shares.append((share, znames[i]))
                shares.sort(reverse=True)
                hit = sorted({n for sh, n in shares if sh >= 0.10} | ({shares[0][1]} if shares else set()))
            _zip_cover_cache[key] = hit
        out.update(hit)
    return sorted(out)


def areas_within(boundary: str, outer_boundary: str, outer_ids: list[int], min_share: float = 0.5) -> list[int]:
    """poly_ids of `boundary` that lie inside the given areas of `outer_boundary`
    (e.g. every subdivision in ZIP 77494): at least `min_share` of an area's
    surface must fall inside them, so one that only crosses the edge is left out."""
    if boundary not in RS_BOUNDARIES or outer_boundary not in RS_BOUNDARIES or not outer_ids:
        return []
    otree, ogeoms, _on, ofids, _ob = _get_index(outer_boundary)
    tree, geoms, _names, fids, _bases = _get_index(boundary)
    if otree is None or tree is None:
        return []
    by_id = dict(zip(ofids, ogeoms))
    outer = [by_id[int(p)] for p in outer_ids if int(p) in by_id]
    if not outer:
        return []
    from shapely.ops import unary_union

    try:
        region = unary_union(outer)
    except Exception:  # noqa: BLE001 - invalid geometry: repair it
        region = unary_union([g.buffer(0) for g in outer])
    found = []
    for i in tree.query(region):
        geom = geoms[i]
        if geom.area <= 0:
            continue
        try:
            share = region.intersection(geom).area / geom.area
        except Exception:  # noqa: BLE001 - invalid geometry: skip it
            continue
        if share >= min_share:
            found.append(int(fids[i]))
    return sorted(set(found))


def assign_points(boundary: str, lats: list, lngs: list) -> list[int | None]:
    """Assign each point to a poly_id (smallest containing polygon wins)."""
    tree, geoms, _names, fids, _bases = _get_index(boundary)
    if tree is None:
        return []
    out = []
    for lat, lng in zip(lats, lngs):
        if lat is None or lng is None:
            out.append(None)
            continue
        try:
            pt = Point(float(lng), float(lat))
        except (TypeError, ValueError):
            out.append(None)
            continue
        hits = tree.query(pt)
        # STRtree returns bounding-box CANDIDATES — keep only the polygons
        # that really contain the point, or every point near a polygon's
        # bbox would be assigned to it.
        hits = [i for i in hits if geoms[i].intersects(pt)]
        if len(hits) == 0:
            out.append(None)
            continue
        # smallest containing polygon wins
        best = min(hits, key=lambda i: geoms[i].area)
        out.append(fids[best])
    return out


# ── Aggregates ───────────────────────────────────────────────────────────────

_METRIC_EXPR = {
    # Sanitized inside the metric: corrupt list prices (e.g. $449) must not
    # skew the ratio, but the row itself still counts as a sale elsewhere.
    "__l2s": (
        "CASE WHEN list_price > 0 "
        "AND (close_price * 100.0 / list_price) BETWEEN 10 AND 1000 "
        "THEN (close_price * 100.0 / list_price) END"
    ),
    "__dom": "(coalesce(cdom,0) + coalesce(dom,0))",
    "__r2s": "CASE WHEN close_price > 0 AND listing_type = 'rent' THEN (close_price * 12.0) / close_price END",
}


def _metric_expr(metric: dict) -> str:
    col = metric["col"]
    if col in _METRIC_EXPR:
        return _METRIC_EXPR[col]
    return col


# Legacy: the text columns of RESDOGS' own `properties` table, still used by
# the admin's coverage tools. The map and reports use RS_BOUNDARIES.
_POLY_COLUMN_BY_CLASS = {
    "subdivisions": "poly_id_subdivisions",
    "neighborhoods": "poly_id_subdivisions",
    "zipcodes": "poly_id_zipcodes",
    "highschools": "poly_id_highschools",
    "elementary": "poly_id_elementary",
    "middle": "poly_id_middle",
}
_poly_ready: bool | None = None


def poly_columns_ready() -> bool:
    """True once `assign_polygons.py` has created the five columns."""
    global _poly_ready
    if _poly_ready is None:
        try:
            rows = fd.sql_rows(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'properties' AND column_name LIKE 'poly_id_%'"
            )
            have = {r.get("column_name") for r in rows}
            _poly_ready = all(
                col in have for col in set(_POLY_COLUMN_BY_CLASS.values())
            )
        except Exception:  # noqa: BLE001
            _poly_ready = False
    return bool(_poly_ready)


def _group_col(boundary: str) -> str | None:
    """The shared tables' integer poly_id column for a boundary class
    (None for Custom Areas, which are assigned by point-in-polygon)."""
    return RS_BOUNDARIES.get(boundary, (None, None))[1]


# ── small in-process cache ───────────────────────────────────────────────────
# The same (metric, boundary, period, filters) is requested over and over while
# the user pans/clicks; a warm instance answers instantly.
_cache_lock = threading.Lock()
_agg_cache: dict[str, tuple[float, dict]] = {}
CACHE_TTL = 300.0


def _cache_key(*parts) -> str:
    return json.dumps(parts, sort_keys=True, default=str)


def _cache_get(key: str):
    ttl = md_data.cache_ttl(CACHE_TTL)   # may drop all caches if the data changed
    with _cache_lock:
        hit = _agg_cache.get(key)
        if hit and (time.time() - hit[0]) < ttl:
            return hit[1]
        return None


# ── current listings (Map Layers) ────────────────────────────────────────────
# Real_Stat's load_current_sale_points / load_current_rent_points: every active
# listing with coordinates, its original list price and address. Not filtered
# (owner, 2026-12-23). Cached until the data version changes.
LISTING_TABLES = {"sale": "current_sales", "rent": "current_rentals"}
_listings_cache: dict[str, tuple[float, dict]] = {}


def current_listings(kind: str) -> dict:
    """{"kind", "count", "points": [[lng, lat, list_price, address], ...]}."""
    table = LISTING_TABLES[kind]
    ttl = md_data.cache_ttl(CACHE_TTL)
    hit = _listings_cache.get(kind)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    rows = fd.sql_rows(
        f'SELECT "Longitude" AS x, "Latitude" AS y, "Original List Price" AS p, "Address" AS a '
        f'FROM {table} WHERE "Latitude" IS NOT NULL AND "Longitude" IS NOT NULL',
        use_cache=False,
    )
    points = [[round(float(r["x"]), 6), round(float(r["y"]), 6),
               int(r["p"]) if r["p"] is not None else 0, r["a"] or ""] for r in rows]
    payload = {"kind": kind, "count": len(points), "points": points}
    _listings_cache[kind] = (time.time(), payload)
    return payload


def _reset_data_caches():
    """New data version published by monthly_update.py: forget everything
    computed from the old tables (aggregates and the rolling-window anchor)."""
    with _cache_lock:
        _agg_cache.clear()
    _ref_date["at"] = 0.0
    _listings_cache.clear()
    _forecast_cache.clear()
    _comparison_cache.clear()


md_data.on_data_version_change(_reset_data_caches)


def _cache_put(key: str, value):
    with _cache_lock:
        if len(_agg_cache) > 64:
            _agg_cache.clear()
        _agg_cache[key] = (time.time(), value)


_key_locks: dict[str, threading.Lock] = {}
_key_locks_guard = threading.Lock()


def _inflight_lock(key: str) -> threading.Lock:
    with _key_locks_guard:
        lock = _key_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            if len(_key_locks) > 128:
                _key_locks.clear()
            _key_locks[key] = lock
        return lock


def aggregate_by_name(
    metric_key: str,
    boundary: str,
    filters: dict,
    period: str,
) -> dict[int, dict]:
    """Per-polygon aggregates keyed by poly_id (memoized + single-flight).

    Two requests for the same filters wait for ONE Postgres query instead of
    stacking identical heavy scans on the small instance.
    """
    metric = METRIC_BY_KEY.get(metric_key)
    if not metric:
        return {}
    key = _cache_key("by_name", metric_key, boundary, period, filters)
    with _inflight_lock(key):
        cached = _cache_get(key)
        if cached is not None:
            return cached
        out = _aggregate_impl(metric, boundary, filters, period)
        _cache_put(key, out)
        return out


def aggregate_by_poly(
    metric_key: str,
    boundary: str,
    filters: dict,
    period: str,
) -> dict[int, dict]:
    """Per-polygon aggregates keyed by poly_id (Real_Stat's map_summary shape)."""
    if boundary == "areas":
        stats = aggregate_by_geometry(metric_key, boundary, filters, period)
    else:
        stats = aggregate_by_name(metric_key, boundary, filters, period)
    valid = poly_index(boundary)["valid"]
    return {pid: {**st, "poly_id": pid} for pid, st in stats.items() if pid in valid}


def _aggregate_impl(metric: dict, boundary: str, filters: dict, period: str) -> dict[int, dict]:
    metric_key = metric["key"]
    # Rent-to-Sale is not a row-level value: it needs the rent median and the
    # sale median of the SAME polygon. The old app computed
    # (rent_median * 12) / sale_median — replicate it exactly.
    if metric_key == "Rent-to-Sale Ratio":
        return _rent_to_sale(boundary, filters, period)
    if metric["col"] in _DERIVED_METRICS:
        return _DERIVED_METRICS[metric["col"]](metric, boundary, filters, period)

    where, _ = _filter_sql(filters)
    kind = _kind_clause(metric)
    if kind:
        where += f" AND {kind}"
    per = _period_sql(period)
    if per:
        where += f" AND {per}"

    expr = _metric_expr(metric)
    col = _group_col(boundary)
    if col is None:
        return {}
    sql = (
        f"SELECT {col} AS pid, "
        # Sample count = every row in the polygon (same as the original
        # analytics app). Counting only non-null metric values made areas
        # show 218 rows where the reference shows 221.
        f"count(*)::int AS n, "
        f"percentile_cont(0.5) WITHIN GROUP (ORDER BY {expr}) AS med, "
        f"avg({expr}) AS avg_v, "
        f"min({expr}) AS min_v, max({expr}) AS max_v, "
        f"sum(coalesce(close_price,0)) AS total_volume "
        f"FROM {SOURCE} WHERE {where} "
        f"AND {col} IS NOT NULL "
        f"GROUP BY 1"
    )
    rows = fd.sql_rows(sql)
    out: dict[int, dict] = {}
    for r in rows:
        if r.get("pid") is None:
            continue
        pid = int(r["pid"])
        out[pid] = {
            "poly_id": pid,
            "count": int(r.get("n") or 0),
            "value": _num(r.get("med")),
            "avg": _num(r.get("avg_v")),
            "min": _num(r.get("min_v")),
            "max": _num(r.get("max_v")),
            "total_volume": _num(r.get("total_volume")),
        }
    return out


# ── derived metrics (Real_Stat's Appreciation Rate, Investor's Index, ETA) ──
# Not row-level values: each is built from other aggregates or tables.

def _stat(pid: int, value: float, count: int) -> dict:
    return {"poly_id": pid, "count": int(count), "value": value, "avg": value,
            "min": value, "max": value, "total_volume": 0.0}


def _appreciation(metric: dict, boundary: str, filters: dict, period: str) -> dict[int, dict]:
    """Real_Stat's Appreciation Rate: the median sale price of the 90 days
    ending at the period's END against the 90 days ending at its START, in %.
    "All data" has no start, so no value (as in Real_Stat)."""
    import pandas as pd

    col = _group_col(boundary)
    start, end = _rs_date_window(period)
    if col is None or start is None or end is None:
        return {}
    where, _ = _filter_sql(filters)
    where += " AND " + _kind_clause(metric)

    def ms(ts) -> int:
        return int(pd.Timestamp(ts).tz_localize("UTC").timestamp() * 1000)

    day = 86_400_000
    lb = pd.Timedelta(days=90)
    windows = {"a": (ms(start - lb), ms(start) + day - 1), "b": (ms(end - lb), ms(end) + day - 1)}
    med = {}
    for k, (lo, hi) in windows.items():
        rows = fd.sql_rows(
            f"SELECT {col} AS pid, median(close_price) AS m, count(*)::int AS n "
            f"FROM {SOURCE} WHERE {where} AND {col} IS NOT NULL AND close_price IS NOT NULL "
            f"AND close_date_ts BETWEEN {lo} AND {hi} GROUP BY 1"
        )
        med[k] = {int(r["pid"]): (_num(r["m"]), int(r["n"] or 0)) for r in rows if r.get("pid") is not None}
    out = {}
    for pid, (ma, na) in med["a"].items():
        b = med["b"].get(pid)
        if not b or not ma or b[0] is None:
            continue
        out[pid] = _stat(pid, (b[0] - ma) / ma * 100.0, min(na, b[1]))
    return out


def _inv_score(v, lo, hi, invert=False):
    if v is None:
        return None
    sc = max(0.0, min(1.0, (v - lo) / (hi - lo))) * 100.0
    return 100.0 - sc if invert else sc


# Real_Stat's weights and score ranges, component -> (metric, weight, lo, hi, invert).
_INVESTOR_PARTS = {
    "rts": ("Rent-to-Sale Ratio", 0.35, 0.03, 0.09, False),
    "app": ("Appreciation Rate", 0.25, -5.0, 15.0, False),
    "rdom": ("Rental Days On Market", 0.20, 5.0, 60.0, True),
    "tax": ("Last Year Tax Rate", 0.15, 1.5, 3.5, True),
    "sdom": ("Days on Market", 0.05, 10.0, 90.0, True),
}


def _investor_index(metric: dict, boundary: str, filters: dict, period: str) -> dict[int, dict]:
    """Real_Stat's Investor's Index: a 0-100 composite. A missing component's
    weight is redistributed; an area with under 30% of the weight is dropped."""
    parts = {k: aggregate_by_name(mk, boundary, filters, period)
             for k, (mk, *_rest) in _INVESTOR_PARTS.items()}
    pids = set().union(*[set(d) for d in parts.values()])
    out = {}
    for pid in pids:
        tw = ts = 0.0
        n = None
        for k, (_mk, w, lo, hi, inv) in _INVESTOR_PARTS.items():
            st = parts[k].get(pid)
            sc = _inv_score(st.get("value") if st else None, lo, hi, inv)
            if sc is None:
                continue
            tw += w
            ts += sc * w
            n = st["count"] if n is None else min(n, st["count"])
        if tw >= 0.30:
            out[pid] = _stat(pid, ts / tw, n or 1)
    return out


_ETA_LEVEL = {"__eta_elem": ("elementary", "Elementary"),
              "__eta_middle": ("middle", "Middle"),
              "__eta_high": ("highschools", "High")}
_eta_cache: dict[tuple, tuple] = {}


def _eta_score(metric: dict, boundary: str, filters: dict, period: str) -> dict[int, dict]:
    """Real_Stat's ETA Score: the school zone's TEA overall score. For a
    school boundary of the same level it is the zone's own score; for any
    other boundary, the median score of the zones that intersect the area.
    Independent of filters and period (school ratings are not time series)."""
    level_boundary, level = _ETA_LEVEL[metric["col"]]
    zones = boundary_features(level_boundary)
    areas = boundary_features(boundary)
    key = (metric["col"], boundary)
    hit = _eta_cache.get(key)
    if hit and hit[0] == (id(zones), id(areas)):
        return hit[1]

    rows = fd.sql_rows(
        "SELECT tea_campus_number AS c, overall_score AS s FROM tea_school_ratings "
        f"WHERE school_level = '{level}' AND overall_score IS NOT NULL"
    )
    score_by_campus = {}
    for r in rows:
        try:
            score_by_campus.setdefault(int(r["c"]), float(r["s"]))
        except (TypeError, ValueError):
            continue
    zone_score = {}
    for f in zones:
        props = f.get("properties") or {}
        try:
            sc = score_by_campus.get(int(str(props.get("campus")).strip()))
        except (TypeError, ValueError):
            sc = None
        if sc is not None:
            zone_score[int(props["poly_id"])] = sc

    out = {}
    if boundary == level_boundary:
        out = {pid: _stat(pid, sc, 1) for pid, sc in zone_score.items()}
    elif _group_col(boundary) is not None:
        import statistics
        tree, geoms, _n, fids, _b = _get_index(level_boundary)
        a_tree, a_geoms, _an, a_fids, _ab = _get_index(boundary)
        # Pairs (area index, zone index) that intersect.
        a_idx, z_idx = tree.query(a_geoms, predicate="intersects")
        scores = defaultdict(list)
        for ai, zi in zip(a_idx, z_idx):
            sc = zone_score.get(fids[zi])
            if sc is not None:
                scores[a_fids[ai]].append(sc)
        out = {pid: _stat(pid, statistics.median(v), len(v)) for pid, v in scores.items()}
    _eta_cache[key] = ((id(zones), id(areas)), out)
    return out


_DERIVED_METRICS = {
    "__appreciation": _appreciation,
    "__investor": _investor_index,
    "__eta_elem": _eta_score,
    "__eta_middle": _eta_score,
    "__eta_high": _eta_score,
}


def _rent_to_sale(boundary: str, filters: dict, period: str) -> dict[int, dict]:
    """(rent median * 12) / sale median per polygon — the old app's formula.

    Built from the two cached row-level aggregates instead of a second heavy
    CTE: the rent and sale medians are already computed (and memoized) for the
    map, so combining them is instant and never duplicates Postgres work.
    """
    rent = aggregate_by_name("Est. Rental Price", boundary, filters, period)
    sale = aggregate_by_name("Close Price", boundary, filters, period)
    out: dict[int, dict] = {}
    for pid, r in rent.items():
        s = sale.get(pid)
        if not s or not r.get("value") or not s.get("value"):
            continue
        value = (float(r["value"]) * 12.0) / float(s["value"])
        out[pid] = {
            "poly_id": pid,
            "count": min(int(r.get("count") or 0), int(s.get("count") or 0)),
            "value": value,
            "avg": value,
            "min": value,
            "max": value,
            "total_volume": 0.0,
        }
    return out


def _num(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def aggregate_by_geometry(
    metric_key: str,
    boundary: str,
    filters: dict,
    period: str,
) -> dict[int, dict]:
    """Per-polygon aggregates computed by point-in-polygon.

    Used for the `areas` (custom) boundary and as the geographic fallback.
    The rows come back from Postgres with their coordinates; shapely decides
    which polygon each row belongs to.
    """
    metric = METRIC_BY_KEY.get(metric_key)
    if not metric:
        return {}
    if metric_key == "Rent-to-Sale Ratio" or metric["col"] in _DERIVED_METRICS:
        # Requires a rent median joined to a sale median (or another derived
        # value); the geometry path would have to run the same join per area.
        return {}
    where, _ = _filter_sql(filters)
    kind = _kind_clause(metric)
    if kind:
        where += f" AND {kind}"
    per = _period_sql(period)
    if per:
        where += f" AND {per}"
    expr = _metric_expr(metric)

    sql = (
        f"SELECT lat, lng, {expr} AS v, close_price FROM {SOURCE} "
        f"WHERE {where} AND lat IS NOT NULL AND lng IS NOT NULL "
        f"AND lat <> 0 AND lng <> 0 AND {expr} IS NOT NULL"
    )
    rows = fd.sql_rows(sql)
    if not rows:
        return {}

    lats = [r.get("lat") for r in rows]
    lngs = [r.get("lng") for r in rows]
    pids = assign_points(boundary, lats, lngs)

    buckets: dict[int, list] = defaultdict(list)
    volumes: dict[int, float] = defaultdict(float)
    for r, pid in zip(rows, pids):
        if pid is None:  # poly_id 0 is a real polygon: test for None only
            continue
        v = _num(r.get("v"))
        if v is None:
            continue
        buckets[pid].append(v)
        volumes[pid] += float(r.get("close_price") or 0)

    def median(values: list) -> float:
        s = sorted(values)
        n = len(s)
        if n == 0:
            return None
        mid = n // 2
        return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0

    out: dict[int, dict] = {}
    for pid, values in buckets.items():
        out[pid] = {
            "poly_id": pid,
            "count": len(values),
            "value": median(values),
            "avg": sum(values) / len(values),
            "min": min(values),
            "max": max(values),
            "total_volume": volumes.get(pid, 0.0),
        }
    return out


def area_stats(
    filters: dict,
    period: str,
    selected_ids: list[int] | None = None,
    boundary: str = "subdivisions",
    days: int | None = None,
) -> dict:
    """The report's row-level stats for a selection (or everything).
    `days`: only the last N days up to the last close date, instead of `period`."""
    where, _ = _filter_sql(filters)
    per = _days_sql(days) if days else _period_sql(period)
    if per:
        where += f" AND {per}"
    col = _group_col(boundary)
    sel = _selection_sql(col, selected_ids)

    sql = (
        "SELECT "
        "count(*) FILTER (WHERE coalesce(listing_type,'sale') <> 'tax')::int AS n, "
        "avg(close_price) FILTER (WHERE coalesce(listing_type,'sale') NOT IN ('rent','tax') "
        "  AND close_date IS NOT NULL AND close_date <> '') AS avg_sale, "
        "avg(price_per_sqft) FILTER (WHERE coalesce(listing_type,'sale') NOT IN ('rent','tax') "
        "  AND close_date IS NOT NULL AND close_date <> '' AND price_per_sqft > 0) AS avg_psf, "
        "avg((coalesce(cdom,0) + coalesce(dom,0))) FILTER (WHERE coalesce(listing_type,'sale') NOT IN ('rent','tax') "
        "  AND close_date IS NOT NULL AND close_date <> '') AS avg_dom, "
        "sum(close_price) FILTER (WHERE coalesce(listing_type,'sale') NOT IN ('rent','tax') "
        "  AND close_date IS NOT NULL AND close_date <> '') AS total_volume, "
        "avg(tax_amount) FILTER (WHERE tax_amount IS NOT NULL AND tax_amount > 0) AS avg_tax, "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY tax_rate::numeric) "
        "FILTER (WHERE tax_rate IS NOT NULL AND tax_rate > 0 AND tax_rate < 15) AS avg_tax_rate, "
        "count(tax_amount) FILTER (WHERE tax_amount IS NOT NULL AND tax_amount > 0) AS tax_rows, "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY close_price::numeric) "
        "FILTER (WHERE listing_type = 'rent') AS median_rent, "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY price_per_sqft::numeric) "
        "FILTER (WHERE listing_type = 'rent' AND price_per_sqft > 0) AS median_rent_psf, "
        "count(*) FILTER (WHERE listing_type = 'rent') AS rent_rows "
        f"FROM {SOURCE} WHERE {where}{sel}"
    )
    rows = fd.sql_rows(sql)
    r = rows[0] if rows else {}
    count = int(r.get("n") or 0)
    tax_rows = int(r.get("tax_rows") or 0)
    return {
        "count": count,
        "avgSale": _num(r.get("avg_sale")),
        "avgSqft": _num(r.get("avg_psf")),
        "avgDom": _num(r.get("avg_dom")),
        "totalVolume": _num(r.get("total_volume")) or 0.0,
        "avgTaxAmount": _num(r.get("avg_tax")),
        "avgTaxRate": _num(r.get("avg_tax_rate")),
        "taxCoverage": min(1.0, (tax_rows / count)) if count else 0.0,
        "taxRows": tax_rows,
        "medianRent": _num(r.get("median_rent")),
        "medianRentPsf": _num(r.get("median_rent_psf")),
        "rentCount": int(r.get("rent_rows") or 0),
    }


def current_stats(filters: dict, boundary: str, selected_ids: list[int] | None = None) -> dict:
    """Sales · Tax · Rent card: the listings on the market right now
    (`current_sales` / `current_rentals`) for the selection.

    Same filters and area rule as Market Health's active-listing inputs: the
    property filters with the price range on the list price, and the selected
    areas' poly_id. The Time Period does not apply (these are today's listings).
    """
    key = _cache_key("current-stats", filters, boundary, selected_ids)
    hit = _cache_get(key)
    if hit is not None:
        return hit
    col = _group_col(boundary)
    if selected_ids is not None and (not selected_ids or not col):
        area = "FALSE"
    elif selected_ids is not None:
        area = f"{col} IN ({', '.join(str(int(p)) for p in selected_ids)})"
    else:
        area = "TRUE"

    def _row(sql):
        try:
            rows = fd.sql_rows(" ".join(sql.split()))
            return (rows[0] or {}) if rows else {}
        except Exception as exc:  # noqa: BLE001
            print(f"[engine] current listings stats failed: {exc}")
            return None

    lp = '"Original List Price"'   # active listings have no close price
    sale = _row(
        'SELECT count(*)::int AS n, avg("Original List Price") AS avg_price, '
        'avg("Price Sq Ft List") FILTER (WHERE "Price Sq Ft List" > 0) AS avg_psf, '
        'avg("CDOM") AS avg_dom, sum("Original List Price") AS volume '
        f'FROM current_sales WHERE {area} AND ({_rs_prop_sql(filters, False, lp)})'
    )
    rent = _row(
        'SELECT count(*)::int AS n, median("Original List Price") AS med_rent, '
        'median("Price Sq Ft List") FILTER (WHERE "Price Sq Ft List" > 0) AS med_psf '
        f'FROM current_rentals WHERE {area} AND ({_rs_prop_sql(filters, True, lp)})'
    )
    result = {
        "sale": None if sale is None else {
            "count": int(sale.get("n") or 0),
            "avgPrice": _num(sale.get("avg_price")),
            "avgSqft": _num(sale.get("avg_psf")),
            "avgDom": _num(sale.get("avg_dom")),
            "totalVolume": _num(sale.get("volume")) or 0.0,
        },
        "rent": None if rent is None else {
            "count": int(rent.get("n") or 0),
            "medianRent": _num(rent.get("med_rent")),
            "medianRentPsf": _num(rent.get("med_psf")),
        },
    }
    _cache_put(key, result)
    return result


# ── Investor cards: Rental Yield & Cash Flow, Deal Finder ───────────────────
# Both read the raw shared tables (closed `sales` / `rentals`, active
# `current_sales`) with Real_Stat's property filters, like Market Health.
BED_GROUPS = [("b2", "≤2 beds"), ("b3", "3 beds"), ("b4", "4 beds"), ("b5", "5+ beds")]
_BED_SQL = ('CASE WHEN "BR" IS NULL THEN NULL WHEN "BR" <= 2 THEN \'b2\' WHEN "BR" = 3 THEN \'b3\' '
            'WHEN "BR" = 4 THEN \'b4\' ELSE \'b5\' END')
# HOA fees come per year, month, quarter or half-year; this is the yearly amount.
_HOA_YEAR_SQL = ('coalesce("Maint Fee Amt", 0) * CASE "Maint Fee Pay Schedule" WHEN \'Monthly\' THEN 12 '
                 'WHEN \'Quarterly\' THEN 4 WHEN \'Bi-Annually\' THEN 2 ELSE 1 END')
DEAL_MIN_BENCH = 5          # sold homes an area needs before its $/sqft is a benchmark
DEAL_MAX_DISCOUNT = 0.6     # further below than this is almost always a data error (lot, shell, typo)


def _raw_area(boundary: str, selected_ids: list[int] | None) -> str:
    col = _group_col(boundary)
    if selected_ids is None:
        return "TRUE"
    if not selected_ids or not col:
        return "FALSE"
    return f"{col} IN ({', '.join(str(int(p)) for p in selected_ids)})"


def _raw_dates(period: str, days: int | None = None) -> str:
    """"Close Date" clause for the Time Period, or (days) the last N days up to the latest close."""
    s, e = window_dates(days, period) if days else _rs_date_window(period)
    return "TRUE" if s is None else f"\"Close Date\" >= '{s.date()}' AND \"Close Date\" <= '{e.date()}'"


def investor_yield(filters: dict, period: str, boundary: str,
                   selected_ids: list[int] | None = None, days: int | None = None) -> dict:
    """Rental Yield & Cash Flow card: median sale price, rent, tax and HOA per
    bedroom group (and for all homes) in the Time Period. The yields and the
    cash flow are computed in the browser from these and the user's inputs.
    """
    key = _cache_key("inv-yield", filters, period, boundary, selected_ids, days)
    hit = _cache_get(key)
    if hit is not None:
        return hit
    area, dates = _raw_area(boundary, selected_ids), _raw_dates(period, days)
    sale_rows = fd.sql_rows(" ".join(f"""
        SELECT GROUPING({_BED_SQL}) AS tot, {_BED_SQL} AS g, count(*)::int AS n,
          median("Close Price") AS price, median("SF") AS sf,
          median("Tax Amount") FILTER (WHERE "Tax Amount" > 0) AS tax,
          count(*) FILTER (WHERE "Tax Amount" > 0)::int AS tax_n,
          median("Tax Rate") FILTER (WHERE "Tax Rate" > 0 AND "Tax Rate" < 15) AS tax_rate,
          median({_HOA_YEAR_SQL}) AS hoa_year
        FROM sales WHERE {area} AND {dates} AND "Close Price" > 0 AND ({_rs_prop_sql(filters, False)})
        GROUP BY GROUPING SETS (({_BED_SQL}), ())""".split()))
    rent_rows = fd.sql_rows(" ".join(f"""
        SELECT GROUPING({_BED_SQL}) AS tot, {_BED_SQL} AS g, count(*)::int AS n,
          median("Close Price") AS rent, median("SF") AS sf
        FROM rentals WHERE {area} AND {dates} AND "Close Price" > 0 AND ({_rs_prop_sql(filters, True)})
        GROUP BY GROUPING SETS (({_BED_SQL}), ())""".split()))

    def _pick(rows, k):
        for r in rows:
            if (k == "all" and int(r.get("tot") or 0) == 1) or (k != "all" and int(r.get("tot") or 0) == 0 and r.get("g") == k):
                return r
        return {}

    groups = []
    for k, label in [("all", "All homes")] + BED_GROUPS:
        a, b = _pick(sale_rows, k), _pick(rent_rows, k)
        groups.append({
            "key": k, "label": label,
            "salesN": int(a.get("n") or 0), "rentN": int(b.get("n") or 0),
            "price": _num(a.get("price")), "rent": _num(b.get("rent")),
            "saleSqft": _num(a.get("sf")), "rentSqft": _num(b.get("sf")),
            "taxYear": _num(a.get("tax")), "taxN": int(a.get("tax_n") or 0),
            "taxRate": _num(a.get("tax_rate")),
            "hoaMonth": (_num(a.get("hoa_year")) or 0.0) / 12.0,
        })
    result = {"status": "ok" if groups[0]["salesN"] and groups[0]["rentN"] else "nodata",
              "groups": groups}
    _cache_put(key, result)
    return result


def deal_finder(filters: dict, period: str, boundary: str,
                selected_ids: list[int] | None = None, limit: int = 10, days: int | None = None) -> dict:
    """Deal Finder card: listings for sale now whose asking $/sqft is furthest
    below the median sold $/sqft of their own area (same boundary, same
    filters, sold in the Time Period)."""
    key = _cache_key("deals", filters, period, boundary, selected_ids, limit, days)
    hit = _cache_get(key)
    if hit is not None:
        return hit
    col = _group_col(boundary)
    if not col:
        return {"status": "nodata", "message": "Deal Finder is not available for this boundary."}
    area, dates = _raw_area(boundary, selected_ids), _raw_dates(period, days)
    lp = '"Original List Price"'
    bench = (f'SELECT {col} AS pid, median("Close Price" / "SF") AS psf, count(*)::int AS bn FROM sales '
             f'WHERE {col} IS NOT NULL AND {area} AND {dates} AND "Close Price" > 0 AND "SF" >= 400 '
             f'AND ({_rs_prop_sql(filters, False)}) GROUP BY 1 HAVING count(*) >= {DEAL_MIN_BENCH}')
    base = (f'FROM current_sales l JOIN ({bench}) b ON l.{col} = b.pid '
            f'WHERE {area.replace(col, "l." + col)} AND l.{lp} > 0 AND l."SF" >= 400 '
            f'AND ({_rs_prop_sql(filters, False, lp)})')
    disc = f'(1 - (l.{lp} / l."SF") / b.psf)'
    summary = fd.sql_rows(" ".join(
        f"SELECT count(*)::int AS n, count(*) FILTER (WHERE {disc} > 0)::int AS below, "
        f"(SELECT count(*)::int FROM current_sales l WHERE {area.replace(col, 'l.' + col)} "
        f"AND ({_rs_prop_sql(filters, False, lp)})) AS listed {base}".split()))
    rows = fd.sql_rows(" ".join(
        f'SELECT l."Address" AS address, l."City/Location" AS city, l."Zip" AS zip, l.{lp} AS price, '
        f'l."SF" AS sf, l."BR" AS br, l."FB" AS fb, l."HB" AS hb, l."YB" AS yb, l."CDOM" AS dom, '
        f'l."Latitude" AS lat, l."Longitude" AS lng, l."MLS Number" AS mls, b.pid AS pid, '
        f'b.psf AS bench, b.bn AS bn, {disc} AS disc '
        f'{base} AND {disc} > 0 AND {disc} <= {DEAL_MAX_DISCOUNT} ORDER BY disc DESC LIMIT {int(limit)}'.split()))
    labels = poly_index(boundary)["labels"]
    sm = summary[0] if summary else {}
    deals = []
    for r in rows:
        pid = int(r["pid"])
        deals.append({
            "address": r.get("address") or "", "city": r.get("city") or "", "zip": r.get("zip"),
            "price": _num(r.get("price")), "sqft": _num(r.get("sf")), "beds": _num(r.get("br")),
            "baths": (_num(r.get("fb")) or 0) + 0.5 * (_num(r.get("hb")) or 0),
            "yearBuilt": _num(r.get("yb")), "dom": _num(r.get("dom")),
            "lat": _num(r.get("lat")), "lng": _num(r.get("lng")), "mls": r.get("mls") or "",
            "area": labels[pid] if 0 <= pid < len(labels) else str(pid),
            "psf": (_num(r.get("price")) or 0) / (_num(r.get("sf")) or 1),
            "benchPsf": _num(r.get("bench")), "benchN": int(r.get("bn") or 0),
            "discount": _num(r.get("disc")),
        })
    result = {"status": "ok" if deals else "nodata",
              "message": "" if deals else "No listings below their area's median sold $/sqft in this selection.",
              "listed": int(sm.get("listed") or 0), "checked": int(sm.get("n") or 0),
              "below": int(sm.get("below") or 0), "deals": deals,
              "minBench": DEAL_MIN_BENCH, "maxDiscount": DEAL_MAX_DISCOUNT}
    _cache_put(key, result)
    return result


def home_stats() -> dict:
    """Home page: the size of the data behind the app (all home types)."""
    key = _cache_key("home-stats")
    hit = _cache_get(key)
    if hit is not None:
        return hit
    rows = fd.sql_rows(" ".join("""SELECT
        (SELECT count(*) FROM sales WHERE "Close Price" > 0)::int AS sold,
        (SELECT count(*) FROM rentals WHERE "Close Price" > 0)::int AS leased,
        (SELECT count(*) FROM current_sales)::int AS for_sale,
        (SELECT count(*) FROM current_rentals)::int AS for_rent,
        (SELECT min(year("Close Date")) FROM sales WHERE "Close Price" > 0) AS first_year,
        (SELECT max("Close Date") FROM sales WHERE "Close Price" > 0) AS last_date""".split()))
    r = rows[0] if rows else {}
    result = {"sold": int(r.get("sold") or 0), "leased": int(r.get("leased") or 0),
              "forSale": int(r.get("for_sale") or 0), "forRent": int(r.get("for_rent") or 0),
              "firstYear": int(r.get("first_year") or 0) or None,
              "lastDate": str(r.get("last_date") or "")[:10] or None}
    _cache_put(key, result)
    return result


def market_snapshot() -> dict:
    """Houston Market Overview card: all of Houston from our own MLS tables,
    no filters and no area selection — what is on the market now, and the
    last 90 days of closings against the same 90 days a year earlier."""
    from datetime import timedelta

    key = _cache_key("market-snapshot")
    hit = _cache_get(key)
    if hit is not None:
        return hit
    e = reference_date().replace(hour=0, minute=0, second=0, microsecond=0)
    s0 = e - timedelta(days=90)
    sp, ep = s0 - timedelta(days=365), e - timedelta(days=365)

    def win(a, b):
        return f"\"Close Date\" >= '{a.date()}' AND \"Close Date\" <= '{b.date()}'"

    def one(sql):
        try:
            rows = fd.sql_rows(" ".join(sql.split()))
            return (rows[0] or {}) if rows else {}
        except Exception as exc:  # noqa: BLE001
            print(f"[engine] market snapshot query failed: {exc}")
            return {}

    lp = '"Original List Price"'
    sale = one(f"""SELECT count(*)::int AS n, median({lp}) AS price,
        median({lp} / NULLIF("SF", 0)) FILTER (WHERE "SF" >= 400) AS psf, median("CDOM") AS dom,
        avg(CASE WHEN "CDOM" >= 90 THEN 1.0 ELSE 0.0 END) FILTER (WHERE "CDOM" IS NOT NULL) AS stale,
        count(*) FILTER (WHERE "CDOM" <= 30)::int AS fresh
        FROM current_sales WHERE {lp} > 0""")
    rent = one(f"""SELECT count(*)::int AS n, median({lp}) AS rent,
        median({lp} / NULLIF("SF", 0)) FILTER (WHERE "SF" >= 300) AS psf, median("CDOM") AS dom
        FROM current_rentals WHERE {lp} > 0""")
    sold = one(f"""SELECT count(*) FILTER (WHERE {win(s0, e)})::int AS n,
        count(*) FILTER (WHERE {win(sp, ep)})::int AS n_prev,
        median("Close Price") FILTER (WHERE {win(s0, e)}) AS price,
        median("Close Price") FILTER (WHERE {win(sp, ep)}) AS price_prev,
        median("Close Price" / NULLIF({lp}, 0) * 100) FILTER (WHERE {win(s0, e)} AND {lp} > 0) AS l2s,
        median("CDOM") FILTER (WHERE {win(s0, e)}) AS dom
        FROM sales WHERE "Close Price" > 0 AND ({win(s0, e)} OR {win(sp, ep)})""")
    leased = one(f"""SELECT count(*) FILTER (WHERE {win(s0, e)})::int AS n,
        count(*) FILTER (WHERE {win(sp, ep)})::int AS n_prev,
        median("Close Price") FILTER (WHERE {win(s0, e)}) AS rent,
        median("Close Price") FILTER (WHERE {win(sp, ep)}) AS rent_prev
        FROM rentals WHERE "Close Price" > 0 AND ({win(s0, e)} OR {win(sp, ep)})""")
    n90 = int(sold.get("n") or 0)
    active = int(sale.get("n") or 0)
    result = {
        "asOf": e.date().isoformat(), "windowStart": s0.date().isoformat(),
        "forSale": {"count": active, "medianPrice": _num(sale.get("price")), "medianPsf": _num(sale.get("psf")),
                    "medianDom": _num(sale.get("dom")), "staleShare": _num(sale.get("stale")),
                    "fresh30": int(sale.get("fresh") or 0)},
        "forRent": {"count": int(rent.get("n") or 0), "medianRent": _num(rent.get("rent")),
                    "medianPsf": _num(rent.get("psf")), "medianDom": _num(rent.get("dom"))},
        "sold90": {"count": n90, "countPrev": int(sold.get("n_prev") or 0),
                   "medianPrice": _num(sold.get("price")), "medianPricePrev": _num(sold.get("price_prev")),
                   "listToSale": _num(sold.get("l2s")), "medianDom": _num(sold.get("dom")),
                   "monthsOfInventory": (active / (n90 / 3.0)) if n90 else None},
        "leased90": {"count": int(leased.get("n") or 0), "countPrev": int(leased.get("n_prev") or 0),
                     "medianRent": _num(leased.get("rent")), "medianRentPrev": _num(leased.get("rent_prev"))},
    }
    _cache_put(key, result)
    return result


# ── Market Health (identical to Real_Stat.py get_market_health) ─────────────
# Real_Stat scores four inputs 0–100 and takes a weighted average:
#   Months of Inventory 30% · Days on Market 40% · List-to-Sale 20% · Volume 10%
# over the last N days (30/60/90/180, default 90) ending on the dataset's last
# close date, regardless of the report's own period. It reads the raw shared
# tables (closed `sales`/`rentals`, active `current_sales`/`current_rentals`)
# and switches to the rental model when a rental metric is on the map.
MARKET_HEALTH_DAYS = (30, 60, 90, 180)
DEFAULT_MARKET_HEALTH_DAYS = 90
# Real_Stat's RENTAL_METRICS ("Rental Price", "Median Rental Price per
# sq.ft.", "Rent Days On Market") under RESDOGS' metric keys.
RENTAL_HEALTH_METRICS = {"Est. Rental Price", "Rental Price per Sqft", "Rental Days On Market"}


def _rs_prop_sql(f: dict, rental: bool, price_col: str = '"Close Price"') -> str:
    """Real_Stat's _prop_sql on the raw table columns.

    Same rule as Real_Stat: a bound applies only when narrowed past its
    default, and it is a plain comparison (a row with NULL in that column is
    excluded). The price range is the sale range for sales and the rent range
    for rentals, applied to `price_col` ("Close Price" for closed rows,
    "Original List Price" for active listings, which have no close price).
    RESDOGS' extra list filters (property type, pool, city, district, school
    names, lot size) apply the same way.
    """
    d = DEFAULT_FILTERS
    f = f or {}

    def _v(key):
        try:
            return float(f.get(key)) if f.get(key) is not None else float(d[key])
        except (TypeError, ValueError):
            return float(d[key])

    cs = []

    def _rng(expr, lo_key, hi_key):
        if _v(lo_key) > d[lo_key]:
            cs.append(f"{expr} >= {_v(lo_key)}")
        if _v(hi_key) < d[hi_key]:
            cs.append(f"{expr} <= {_v(hi_key)}")

    _rng('"BR"', "bedsMin", "bedsMax")
    _rng('("FB" + "HB")', "bathsMin", "bathsMax")
    _rng('"SF"', "sqftMin", "sqftMax")
    if rental:
        _rng(price_col, "rentMin", "rentMax")
    else:
        _rng(price_col, "saleMin", "saleMax")
    if _v("yearMin") > d["yearMin"]:
        cs.append(f'"YB" >= {_v("yearMin")} AND "YB" IS NOT NULL')
    if _v("yearMax") < d["yearMax"]:
        cs.append(f'"YB" <= {_v("yearMax")} AND "YB" IS NOT NULL')
    _rng('"Lot Size"', "lotSizeMin", "lotSizeMax")

    def _in(col, key):
        vals = f.get(key) or []
        if vals:
            cs.append(f'"{col}" IN (' + ", ".join(_sql_escape(v) for v in vals) + ")")

    home = _home_type_sql(f.get("propertyTypes"), '"Property Type"', '"Property Sub Type"')
    if home:
        cs.append(home)
    _in("City/Location", "cities")
    _in("School District", "schoolDistricts")
    _in("School Elementary", "elementary")
    _in("School Middle", "middle")
    _in("School High", "highschools")
    pool = f.get("pool", "any")
    if pool == "yes":
        cs.append('"Pool Private" IS TRUE')
    elif pool == "no":
        cs.append('"Pool Private" IS NOT TRUE')
    return " AND ".join(f"({c})" for c in cs) if cs else "1=1"


def market_health(
    filters: dict,
    boundary: str,
    selected_ids: list[int] | None = None,
    metric: str | None = None,
    days: int = DEFAULT_MARKET_HEALTH_DAYS,
    period: str | None = None,
) -> dict | None:
    """Market Health exactly as Real_Stat.py computes it.

    `selected_ids` None = every area (the report with nothing selected;
    Real_Stat always has a selection). [] or nothing in range → None.
    `days` 0 with a `period`: the window is the report's whole Time Period.
    """
    if selected_ids is not None and not selected_ids:
        return None
    whole = not days and bool(period)
    if not whole:
        days = int(days) if int(days or 0) in MARKET_HEALTH_DAYS else DEFAULT_MARKET_HEALTH_DAYS
    rental = metric in RENTAL_HEALTH_METRICS
    tbl, active_tbl = ("rentals", "current_rentals") if rental else ("sales", "current_sales")

    col = _group_col(boundary)
    if col and selected_ids is not None:
        ids = ",".join(str(int(p)) for p in selected_ids)
        area = f"{col} IN ({ids})"
    elif selected_ids is not None:
        return None          # a boundary without poly_id columns
    else:
        area = "1=1"
    pf = _rs_prop_sql(filters, rental)
    # Active listings get the same filters, with the price range on the list
    # price (owner, 2026-12-23): Days on Market and the listing count in
    # Months of Inventory then describe the same homes as the closed-sale
    # inputs, so a filter no longer inflates Months of Inventory.
    active_pf = _rs_prop_sql(filters, rental, '"Original List Price"')

    s, e = window_dates(0 if whole else days, period or "")
    if whole:
        days = max(1, (e - s).days)
    s_prev, e_prev = s - timedelta(days=365), e - timedelta(days=365)

    def _dates(a, b):
        return f"\"Close Date\" >= '{a.date()}' AND \"Close Date\" <= '{b.date()}'"

    def _one(sql):
        try:
            rows = fd.sql_rows(" ".join(sql.split()))
            v = (rows[0] or {}).get("v") if rows else None
            return float(v) if v is not None else None
        except Exception as exc:  # noqa: BLE001 - Real_Stat treats a failed input as missing
            print(f"[engine] market health query failed: {exc}")
            return None

    # 1. Median CDOM of ACTIVE, unsold listings (Real_Stat: closed-sales DOM
    #    is survivorship-biased — it hides the stale unsold backlog).
    dom = _one(f'SELECT median("CDOM") AS v FROM {active_tbl} '
               f'WHERE {area} AND "CDOM" IS NOT NULL AND ({active_pf})')
    # 2. Median close / original list price (%).
    l2s = _one(f'SELECT median("Close Price" / NULLIF("Original List Price", 0) * 100) AS v '
               f'FROM {tbl} WHERE {area} AND "Close Price" IS NOT NULL '
               f'AND "Original List Price" > 0 AND ({_dates(s, e)}) AND ({pf})')
    # 3. Volume trend: closed count vs the same window a year earlier.
    cur_vol = _one(f'SELECT count(*) AS v FROM {tbl} WHERE {area} AND ({_dates(s, e)}) AND ({pf})')
    prev_vol = _one(f'SELECT count(*) AS v FROM {tbl} WHERE {area} AND ({_dates(s_prev, e_prev)}) AND ({pf})')
    vol_trend = None
    if cur_vol is not None and prev_vol is not None and prev_vol > 0:
        vol_trend = (cur_vol - prev_vol) / prev_vol * 100.0
    # 4. Months of inventory = active listings / average monthly closings.
    #    Both counts use the same filters (active: on list price).
    active = _one(f"SELECT count(*) AS v FROM {active_tbl} WHERE {area} AND ({active_pf})")
    months = max((e - s).days / 30.0, 1.0)
    moi = active / (cur_vol / months) if (active is not None and cur_vol) else None

    def _clamp(v, lo, hi):
        return max(0.0, min(100.0, (v - lo) / (hi - lo) * 100.0))

    ratio_key = "List-to-Lease Ratio" if rental else "List-to-Sale Ratio"
    scores, weights = {}, {}
    if moi is not None:
        scores["Months of Inventory"] = _clamp(3.0 - moi, 0.0, 2.5) if rental else _clamp(7.0 - moi, 0.0, 5.0)
        weights["Months of Inventory"] = 0.30
    if dom is not None:
        scores["Days on Market"] = _clamp(60.0 - dom, 0.0, 50.0) if rental else _clamp(90.0 - dom, 0.0, 70.0)
        weights["Days on Market"] = 0.40
    if l2s is not None:
        scores[ratio_key] = _clamp(l2s - 95.0, 0.0, 6.0) if rental else _clamp(l2s - 94.0, 0.0, 8.0)
        weights[ratio_key] = 0.20
    if vol_trend is not None:
        scores["Volume Trend"] = _clamp(vol_trend + 20.0, 0.0, 40.0)
        weights["Volume Trend"] = 0.10
    if not scores:
        return None

    total_w = sum(weights.values())
    score = sum(scores[k] * weights[k] / total_w for k in scores)
    if score >= 65:
        label, color = ("Landlord's Market" if rental else "Seller's Market"), "#ef4444"
    elif score >= 35:
        label, color = "Neutral Market", "#f59e0b"
    else:
        label, color = ("Renter's Market" if rental else "Buyer's Market"), "#3b82f6"

    return {
        "score": round(score, 1),
        "label": label,
        "color": color,
        "marketType": "rental" if rental else "sale",
        "days": days,
        "window": "period" if whole else days,
        "start": s.strftime("%Y-%m-%d"),
        "end": e.strftime("%Y-%m-%d"),
        "metrics": {k: round(v, 1) for k, v in scores.items()},
        "ratioKey": ratio_key,
        "moi": moi,
        "dom": dom,
        "l2s": l2s,
        "volumeTrend": vol_trend,
        "active": int(active) if active is not None else None,
        "closed": int(cur_vol) if cur_vol is not None else None,
    }


# ── Forecast (next 5 years) — Real_Stat's Prophet model ──────────────────────
# Port of Real_Stat.py get_ts() + build_forecast_with_slope(): the selected
# areas' median per period (week for windows of 90 days or less, else month)
# over the report's Time Period, with Real_Stat's filter rules, fitted with
# Prophet (linear growth, yearly seasonality with 2+ years of history) and
# projected 5 years ahead with an 80% interval.
#
# RESDOGS metric -> (table(s), value column, extra condition). Real_Stat's
# FMET: the metrics it forecasts; anything else is "not available".
FORECAST_METRICS = {
    "Close Price": ("sales", '"Close Price"', None),
    "Est. Rental Price": ("rentals", '"Close Price"', None),
    "Price per Sqft": ("sales", '"Price Sq Ft Sold"', '"Price Sq Ft Sold" > 0'),
    "Rental Price per Sqft": ("rentals", '"Price Sq Ft Sold"', '"Price Sq Ft Sold" > 0'),
    "Days on Market": ("sales", '"CDOM"', None),
    "Rental Days On Market": ("rentals", '"CDOM"', None),
    "Rent-to-Sale Ratio": ("ratio", None, None),
}
_forecast_cache: dict[str, tuple[float, dict]] = {}
SHORT_FORECAST_PERIODS = {"30d", "90d", "6m", "ytd"}
SHORT_FORECAST_MESSAGE = ("The forecast needs at least 1 year of history. "
                          "Select a Time Period of 1 year or longer to see it.")


def _rs_date_window(period: str):
    """Real_Stat's date_window() for RESDOGS' period keys: (start, end) or (None, None)."""
    import pandas as pd

    last = pd.Timestamp(reference_date()).normalize()
    if period == "all":
        return None, None
    if period == "ytd":
        return pd.Timestamp(year=last.year, month=1, day=1), last
    offs = {"30d": pd.Timedelta(days=30), "90d": pd.Timedelta(days=90),
            "6m": pd.DateOffset(months=6), "1y": pd.DateOffset(years=1),
            "3y": pd.DateOffset(years=3), "5y": pd.DateOffset(years=5)}
    off = offs.get(period)
    return (last - off, last) if off is not None else (None, None)


def _rs_series(metric: str, filters: dict, period: str, boundary: str,
               selected_ids: list[int] | None):
    """Real_Stat get_ts(): DataFrame(period, value, n)."""
    import numpy as np
    import pandas as pd

    empty = pd.DataFrame(columns=["period", "value", "n"])
    table, val, extra = FORECAST_METRICS[metric]
    s, e = _rs_date_window(period)
    trunc = "month" if s is None or e is None or (e - s).days > 90 else "week"
    date = "1=1" if s is None else f"\"Close Date\" >= '{s.date()}' AND \"Close Date\" <= '{e.date()}'"
    col = _group_col(boundary)
    if selected_ids is not None:
        if not selected_ids or not col:
            return empty
        area = f"{col} IN ({','.join(str(int(p)) for p in selected_ids)})"
        notnull = f"{col} IS NOT NULL"
    else:
        area, notnull = "1=1", "1=1"

    def _one(tbl, vcol, ex):
        rental = tbl == "rentals"
        where = " AND ".join(f"({w})" for w in (date, area, _rs_prop_sql(filters, rental), ex or "1=1"))
        rows = fd.sql_rows(
            f"SELECT date_trunc('{trunc}', \"Close Date\") AS period, median({vcol}) AS value, "
            f"count(*) AS n FROM {tbl} WHERE {notnull} AND {vcol} IS NOT NULL AND {where} "
            f"GROUP BY period ORDER BY period"
        )
        df = pd.DataFrame(rows, columns=["period", "value", "n"])
        if df.empty:
            return empty.copy()
        df["period"] = pd.to_datetime(df["period"])
        return df

    if table != "ratio":
        return _one(table, val, extra)
    # Median Rent-to-Sale Ratio: (monthly rent x 12) / sale price per period.
    tr = _one("rentals", '"Close Price"', None).rename(columns={"value": "rv", "n": "rn"})
    ts = _one("sales", '"Close Price"', None).rename(columns={"value": "sv", "n": "sn"})
    m = tr.merge(ts, on="period", how="inner")
    m = m[m["sv"] > 0]
    m["value"] = (m["rv"] * 12) / m["sv"]
    m["n"] = np.minimum(m["rn"], m["sn"]).astype(int)
    return m[["period", "value", "n"]].dropna(subset=["value"])


def _rs_build_forecast_with_slope(ts):
    """Real_Stat build_forecast_with_slope(), line for line."""
    import warnings

    import numpy as np
    import pandas as pd

    empty = pd.DataFrame(columns=["period", "yhat", "yhat_lo", "yhat_hi", "is_forecast"])
    if ts is None or ts.empty:
        return empty, None
    x = ts.dropna(subset=["period", "value"]).sort_values("period").copy()
    x["period"] = pd.to_datetime(x["period"])
    x["value"] = pd.to_numeric(x["value"], errors="coerce")
    if "n" in x.columns:
        x["n"] = pd.to_numeric(x["n"], errors="coerce").fillna(0).astype(int)
    else:
        x["n"] = 1
    x = x.dropna(subset=["period", "value"])
    x = x[np.isfinite(x["value"])]
    if x["period"].nunique() < 8 or len(x) < 8:
        return empty, None

    import logging
    logging.getLogger("cmdstanpy").setLevel(logging.WARNING)
    from prophet import Prophet

    scale = float(np.nanmedian(x["value"]))
    if not np.isfinite(scale) or scale == 0:
        scale = 1.0
    df_p = pd.DataFrame({"ds": x["period"], "y": x["value"] / scale})
    history_days = (x["period"].max() - x["period"].min()).days
    use_yearly = len(x) >= 24 and history_days >= 730
    model = Prophet(
        growth="linear",
        yearly_seasonality=use_yearly,
        weekly_seasonality=False,
        daily_seasonality=False,
        seasonality_mode="additive",
        changepoint_prior_scale=0.02,
        seasonality_prior_scale=3.0,
        interval_width=0.80,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(df_p)

    diffs = pd.Series(x["period"]).diff().dropna()
    step = diffs.median() if not diffs.empty else pd.Timedelta(days=30)
    if step <= pd.Timedelta(days=2):
        freq, periods = "D", 365 * 5
    elif step <= pd.Timedelta(days=10):
        freq, periods = "W", 52 * 5
    else:
        freq, periods = "MS", 12 * 5
    future = model.make_future_dataframe(periods=periods, freq=freq)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fc = model.predict(future)

    fc["yhat"] = fc["yhat"] * scale
    fc["yhat_lower"] = fc["yhat_lower"] * scale
    fc["yhat_upper"] = fc["yhat_upper"] * scale
    fc["trend"] = fc["trend"] * scale   # Prophet's trend component (no seasonality)
    last_hist = x["period"].max()
    out = fc[["ds", "yhat", "yhat_lower", "yhat_upper", "trend"]].rename(
        columns={"ds": "period", "yhat_lower": "yhat_lo", "yhat_upper": "yhat_hi"})
    out["is_forecast"] = out["period"] > last_hist
    for c in ["yhat", "yhat_lo", "yhat_hi", "trend"]:
        out[c] = out[c].clip(lower=0)

    hist_fc = fc[fc["ds"].isin(x["period"])].copy()
    if hist_fc.empty:
        baseline = float(x["value"].tail(min(6, len(x))).median())
    else:
        baseline = float(hist_fc["yhat"].iloc[-1])
    if not np.isfinite(baseline) or baseline == 0:
        baseline = float(x["value"].tail(min(6, len(x))).median())
    if not np.isfinite(baseline) or baseline == 0:
        return out.sort_values("period").reset_index(drop=True), None

    one_year_date = last_hist + pd.DateOffset(years=1)
    three_year_date = last_hist + pd.DateOffset(years=3)
    future_fc = fc[fc["ds"] > last_hist].copy()
    if future_fc.empty:
        one_yr_val = three_yr_val = baseline
    else:
        one_yr_val = float(future_fc.iloc[(future_fc["ds"] - one_year_date).abs().argsort().iloc[0]]["yhat"])
        three_yr_val = float(future_fc.iloc[(future_fc["ds"] - three_year_date).abs().argsort().iloc[0]]["yhat"])
    annual_delta = one_yr_val - baseline
    annual_pct = (annual_delta / baseline * 100.0) if baseline != 0 else 0.0

    pred_hist = fc[fc["ds"].isin(x["period"])][["ds", "yhat"]].copy()
    actual_hist = x[["period", "value"]].rename(columns={"period": "ds"})
    r2_df = actual_hist.merge(pred_hist, on="ds", how="inner")
    if len(r2_df) >= 3:
        y_true = r2_df["value"].to_numpy(dtype=float)
        y_pred = r2_df["yhat"].to_numpy(dtype=float)
        ss_res = float(np.sum((y_true - y_pred) ** 2))
        ss_tot = float(np.sum((y_true - y_true.mean()) ** 2))
        r2 = float(np.clip(1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0, 0.0, 1.0))
    else:
        r2 = 0.0
    slope = {
        "annual_delta": float(annual_delta), "annual_pct": float(annual_pct), "r2": float(r2),
        "baseline": float(baseline), "forecast_3yr": float(three_yr_val),
        "periods": int(len(x)), "samples": int(x["n"].sum()),
    }
    return out.sort_values("period").reset_index(drop=True), slope


def prophet_forecast(metric: str, filters: dict, period: str, boundary: str,
                     selected_ids: list[int] | None = None) -> dict:
    """The Forecast card: {"status": "ok", "history", "forecast", "summary"} or
    {"status": <reason>, "message"} (Real_Stat's messages)."""
    if metric not in FORECAST_METRICS:
        return {"status": "unavailable", "message": "Forecast not available for this metric."}
    # Owner, 2026-12-23: periods shorter than a year (30/90 days, 6 months,
    # Year-to-Date) give too little history for a 5-year projection — a
    # 90-day window has ~13 weekly points and its forecast can run to zero.
    if period in SHORT_FORECAST_PERIODS:
        return {"status": "short_period", "message": SHORT_FORECAST_MESSAGE}
    if selected_ids is not None and not selected_ids:
        return {"status": "nodata", "message": "No data for the selected areas."}
    key = _cache_key("prophet", metric, filters, period, boundary, sorted(selected_ids or []) if selected_ids is not None else None)
    ttl = md_data.cache_ttl(CACHE_TTL)
    hit = _forecast_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]

    ts = _rs_series(metric, filters, period, boundary, selected_ids)
    if ts.empty:
        result = {"status": "nodata", "message": "Not enough data."}
    else:
        try:
            fc, slope = _rs_build_forecast_with_slope(ts[["period", "value", "n"]].copy())
        except Exception as exc:  # noqa: BLE001 - surface why, do not break the report
            print(f"[engine] forecast failed: {exc}")
            return {"status": "error", "message": f"Forecast could not be computed ({type(exc).__name__})."}
        if fc.empty:
            result = {"status": "short", "message": "Need more historical data.",
                      "periods": int(ts["period"].nunique())}
        else:
            def _rows(df):
                return [{"period": p.strftime("%Y-%m-%d"), "yhat": round(float(a), 6),
                         "lo": round(float(b), 6), "hi": round(float(c), 6), "trend": round(float(t), 6)}
                        for p, a, b, c, t in zip(df["period"], df["yhat"], df["yhat_lo"], df["yhat_hi"], df["trend"])]
            result = {
                "status": "ok",
                "metric": metric,
                "actual": [{"period": p.strftime("%Y-%m-%d"), "value": float(v), "n": int(n)}
                           for p, v, n in zip(ts["period"], ts["value"], ts["n"])],
                "fitted": _rows(fc[~fc["is_forecast"]]),
                "forecast": _rows(fc[fc["is_forecast"]]),
                "summary": slope,
            }
    if len(_forecast_cache) > 64:
        _forecast_cache.clear()
    _forecast_cache[key] = (time.time(), result)
    return result


# ── Forecast Comparison — Real_Stat's per-area comparison table ──────────────
# Real_Stat reads each selected polygon's Prophet summary from forecast_cache
# (written by monthly_update.py --only-forecast-cache: full history, no
# filters) and fits Prophet on demand for polygons missing from it (over the
# report's Time Period, with the filters). Same here; names as in Real_Stat.
RS_BND_NAMES = {"subdivisions": "Subdivisions", "zipcodes": "Zip Codes", "neighborhoods": "Neighborhoods",
                "highschools": "High Schools", "elementary": "Elementary Schools", "middle": "Middle Schools"}
RS_FORECAST_METRIC_NAMES = {
    "Close Price": "Sales Price", "Est. Rental Price": "Rental Price",
    "Price per Sqft": "Median Sale Price per sq.ft.", "Rental Price per Sqft": "Median Rental Price per sq.ft.",
    "Days on Market": "Sale Days On Market", "Rental Days On Market": "Rent Days On Market",
    "Rent-to-Sale Ratio": "Median Rent-to-Sale Ratio",
}
COMPARISON_ON_DEMAND_MAX = 20     # fits per request for polygons missing from the cache
_comparison_cache: dict[str, tuple[float, dict]] = {}


def forecast_comparison(metric: str, filters: dict, period: str, boundary: str,
                        selected_ids: list[int] | None = None) -> dict:
    """{"status": "ok", "rows": [[poly_id, annual_pct, annual_delta, r2, baseline, forecast_3yr, source]], ...}.

    selected_ids None = every area of the boundary (cache only; Real_Stat
    always has a selection).
    """
    if metric not in RS_FORECAST_METRIC_NAMES or boundary not in RS_BND_NAMES:
        return {"status": "unavailable", "message": "Forecast comparison not available for this metric."}
    if selected_ids is not None and not selected_ids:
        return {"status": "nodata", "message": "No areas selected."}
    key = _cache_key("cmp", metric, filters, period, boundary,
                     sorted(selected_ids) if selected_ids is not None else None)
    ttl = md_data.cache_ttl(CACHE_TTL)
    hit = _comparison_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]

    where = (f"bnd = {_sql_escape(RS_BND_NAMES[boundary])} "
             f"AND metric = {_sql_escape(RS_FORECAST_METRIC_NAMES[metric])}")
    if selected_ids is not None:
        where += " AND poly_id IN (" + ",".join(str(int(p)) for p in selected_ids) + ")"
    try:
        cached = fd.sql_rows(
            "SELECT poly_id, annual_pct, annual_delta, r2, baseline, forecast_3yr, computed_at "
            f"FROM forecast_cache WHERE {where}"
        )
    except Exception as exc:  # noqa: BLE001 - table missing: everything on demand
        print(f"[engine] forecast_cache unavailable: {exc}")
        cached = []
    def _r(v):     # 6 significant digits: plenty for the table, much smaller payload
        return float(f"{float(v):.6g}")

    rows = [[int(r["poly_id"]), _r(r["annual_pct"]), _r(r["annual_delta"]), _r(r["r2"]),
             _r(r["baseline"]), _r(r["forecast_3yr"]), "cache"] for r in cached]
    computed_at = max((str(r.get("computed_at") or "")[:10] for r in cached), default="") or None

    skipped = 0
    if selected_ids is not None:
        have = {r[0] for r in rows}
        missing = [int(p) for p in selected_ids if int(p) not in have]
        # On-demand fits use the report's Time Period, which must be 1 year or
        # longer (the same rule as the Forecast card).
        todo = [] if period in SHORT_FORECAST_PERIODS else missing[:COMPARISON_ON_DEMAND_MAX]
        skipped = len(missing) - len(todo)
        for pid in todo:
            try:
                ts = _rs_series(metric, filters, period, boundary, [pid])
                if ts.empty:
                    continue
                _fc, slope = _rs_build_forecast_with_slope(ts[["period", "value", "n"]].copy())
            except Exception as exc:  # noqa: BLE001
                print(f"[engine] comparison fit for {pid} failed: {exc}")
                continue
            if slope is None:
                continue
            rows.append([pid, _r(slope["annual_pct"]), _r(slope["annual_delta"]), _r(slope["r2"]),
                         _r(slope["baseline"]), _r(slope["forecast_3yr"]), "live"])
    if not rows:
        result = {"status": "nodata",
                  "message": "Not enough historical data to build forecasts for the selected areas."}
    else:
        result = {"status": "ok", "metric": metric, "rows": rows, "computedAt": computed_at,
                  "skipped": skipped, "allAreas": selected_ids is None}
    if len(_comparison_cache) > 64:
        _comparison_cache.clear()
    _comparison_cache[key] = (time.time(), result)
    return result


# Rent-to-Sale Ratio has no row-level value (its row expression is always
# 12): over time it is (median rent x 12) / median sale price per period,
# the same formula the map uses per area (_rent_to_sale).
R2S_KEY = "Rent-to-Sale Ratio"


def _r2s_value(rent, sale):
    try:
        rent, sale = float(rent), float(sale)
    except (TypeError, ValueError):
        return None
    return (rent * 12.0) / sale if rent > 0 and sale > 0 else None


def _r2s_count(a, b):
    return min(int(a or 0), int(b or 0))


def time_series(metric_key: str, filters: dict, period: str, boundary: str,
                selected_ids: list[int] | None = None) -> list[dict]:
    """The metric per close year (feeds build_forecast)."""
    if metric_key == R2S_KEY:
        rent = {r["period"]: r for r in time_series("Est. Rental Price", filters, period, boundary, selected_ids)}
        out = []
        for r in time_series("Close Price", filters, period, boundary, selected_ids):
            q = rent.get(r["period"])
            v = _r2s_value(q and q["value"], r["value"])
            if v is not None:
                out.append({"period": r["period"], "value": v, "count": _r2s_count(q["count"], r["count"])})
        return out
    metric = METRIC_BY_KEY.get(metric_key)
    if not metric or metric["col"] in _DERIVED_METRICS:
        return []
    where, _ = _filter_sql(filters)
    kind = _kind_clause(metric)
    if kind:
        where += f" AND {kind}"
    col = _group_col(boundary)
    where += _selection_sql(col, selected_ids)
    expr = _metric_expr(metric)
    sql = (
        f"SELECT close_year AS yr, percentile_cont(0.5) WITHIN GROUP (ORDER BY {expr}) AS med, "
        f"count(*)::int AS n FROM {SOURCE} WHERE {where} "
        f"AND close_year IS NOT NULL AND close_year > 0 AND {expr} IS NOT NULL "
        f"GROUP BY 1 ORDER BY 1"
    )
    rows = fd.sql_rows(sql)
    return [
        {"period": str(r.get("yr")), "value": _num(r.get("med")), "count": int(r.get("n") or 0)}
        for r in rows
    ]


# Time Series card: the grains it offers for each Time Period, and the default.
TS_GRAINS = ("week", "month", "quarter", "year")
TS_YOY_STEPS = {"week": 52, "month": 12, "quarter": 4, "year": 1}


def ts_grains_for(period: str) -> tuple[list[str], str]:
    """(grains offered, default grain) for a Time Period."""
    if period in ("30d", "90d"):
        return ["week", "month"], "week"
    if period in ("6m", "ytd", "1y"):
        return ["week", "month", "quarter"], "month"
    return ["month", "quarter", "year"], "month"


def time_series_detail(metric_key: str, filters: dict, period: str, boundary: str,
                       selected_ids: list[int] | None = None, grain: str = "") -> dict:
    """Time Series card: the metric's median per week/month/quarter/year inside
    the report's Time Period, with the number of closings per bucket.

    With a selection, the same buckets are also computed for ALL of Houston
    (same filters and period, no area restriction) so the card can show how
    the selected areas compare with the whole market.
    """
    metric = METRIC_BY_KEY.get(metric_key)
    if not metric:
        return {"status": "nodata", "message": "Unknown metric."}
    if metric["col"] in _DERIVED_METRICS:
        return {"status": "nodata",
                "message": f"{metric['label']} has no time series. Pick a price, rent or days-on-market metric."}
    grains, default = ts_grains_for(period)
    grain = grain if grain in grains else default
    if metric_key == R2S_KEY:
        return _r2s_time_series_detail(filters, period, boundary, selected_ids, grain)

    key = _cache_key("ts-detail", metric_key, filters, period, boundary, selected_ids, grain)
    hit = _cache_get(key)
    if hit is not None:
        return hit

    where, _ = _filter_sql(filters)
    kind = _kind_clause(metric)
    if kind:
        where += f" AND {kind}"
    per = _period_sql(period)
    if per:
        where += f" AND {per}"
    expr = _metric_expr(metric)
    col = _group_col(boundary)
    # Close dates are stored as UTC midnight: bucket them in UTC, or a Jan 1
    # sale lands in December in a session running in Houston time.
    bucket = f"date_trunc('{grain}', timezone('UTC', to_timestamp(close_date_ts / 1000.0)))::DATE"
    base = f"FROM {SOURCE} WHERE {where} AND close_date_ts > 0 AND {expr} IS NOT NULL"
    compare = selected_ids is not None
    if compare:
        sel = _selection_sql(col, selected_ids)
        cond = sel[len(" AND "):] if sel else "TRUE"
        sql = (
            f"SELECT {bucket} AS b, "
            f"quantile_cont({expr}, 0.5) FILTER (WHERE {cond}) AS med, "
            f"count(*) FILTER (WHERE {cond})::int AS n, "
            f"quantile_cont({expr}, 0.5) AS city_med, count(*)::int AS city_n "
            f"{base} GROUP BY 1 ORDER BY 1"
        )
    else:
        sql = (f"SELECT {bucket} AS b, quantile_cont({expr}, 0.5) AS med, count(*)::int AS n "
               f"{base} GROUP BY 1 ORDER BY 1")
    rows = fd.sql_rows(sql)

    # A bucket cut by the window edge (a rolling window starting mid-month, or
    # the month still in progress) holds fewer days than the others.
    win = period_window(period, reference_date())
    ref = reference_date()
    start_day = (datetime.fromtimestamp(win["startTs"] / 1000, tz=timezone.utc).date()
                 if win["startTs"] is not None else None)
    end_day = ref.date() if hasattr(ref, "date") else None

    def next_bucket(d):
        if grain == "week":
            return d + timedelta(days=7)
        months = {"month": 1, "quarter": 3, "year": 12}[grain]
        m = d.month - 1 + months
        return d.replace(year=d.year + m // 12, month=m % 12 + 1, day=1)

    series = []
    for r in rows:
        b = r.get("b")
        if b is None:
            continue
        b = b if hasattr(b, "year") else datetime.strptime(str(b)[:10], "%Y-%m-%d").date()
        last_day = next_bucket(b) - timedelta(days=1)
        partial = bool((start_day and b < start_day) or (end_day and last_day > end_day))
        pt = {"period": b.isoformat(), "value": _num(r.get("med")),
              "count": int(r.get("n") or 0), "partial": partial}
        if compare:
            pt["city"] = _num(r.get("city_med"))
            pt["cityCount"] = int(r.get("city_n") or 0)
        series.append(pt)

    if not any(p["value"] is not None for p in series):
        result = {"status": "nodata", "grain": grain, "grains": grains,
                  "message": "No closings match this selection in the selected Time Period."}
    else:
        result = {
            "status": "ok", "metric": metric_key, "grain": grain, "grains": grains,
            "yoySteps": TS_YOY_STEPS[grain], "compare": compare, "series": series,
            "countLabel": "leases" if metric["kind"] == "rent" else "closings",
        }
    _cache_put(key, result)
    return result


def _r2s_time_series_detail(filters, period, boundary, selected_ids, grain) -> dict:
    """time_series_detail for Rent-to-Sale: rent and sale series, combined."""
    rent = time_series_detail("Est. Rental Price", filters, period, boundary, selected_ids, grain)
    sale = time_series_detail("Close Price", filters, period, boundary, selected_ids, grain)
    if rent.get("status") != "ok" or sale.get("status") != "ok":
        msg = "Rent-to-Sale needs both closed sales and leases in the selected Time Period."
        return {"status": "nodata", "grain": sale.get("grain") or rent.get("grain"),
                "grains": sale.get("grains") or rent.get("grains"), "message": msg}
    by_period = {p["period"]: p for p in rent["series"]}
    series = []
    for sp in sale["series"]:
        rp = by_period.get(sp["period"])
        if not rp:
            continue
        pt = {"period": sp["period"], "value": _r2s_value(rp["value"], sp["value"]),
              "count": _r2s_count(rp["count"], sp["count"]),
              "partial": bool(sp["partial"] or rp["partial"])}
        if sale.get("compare"):
            pt["city"] = _r2s_value(rp.get("city"), sp.get("city"))
            pt["cityCount"] = _r2s_count(rp.get("cityCount"), sp.get("cityCount"))
        series.append(pt)
    if not any(p["value"] is not None for p in series):
        return {"status": "nodata", "grain": sale["grain"], "grains": sale["grains"],
                "message": "Rent-to-Sale needs both closed sales and leases in the selected Time Period."}
    return {**sale, "metric": R2S_KEY, "series": series, "countLabel": "sales & leases"}


def monthly_by_year(metric_key: str, filters: dict, boundary: str,
                    selected_ids: list[int] | None = None) -> list[dict]:
    """Monthly counts + medians across ALL uploaded years (Month-to-Month
    Comparison card).

    Deliberately ignores the selected period: the card compares every month
    of every year, exactly like the original app's bar chart.
    """
    if metric_key == R2S_KEY:
        rent = {(r["year"], r["month"]): r for r in monthly_by_year("Est. Rental Price", filters, boundary, selected_ids)}
        out = []
        for r in monthly_by_year("Close Price", filters, boundary, selected_ids):
            q = rent.get((r["year"], r["month"]))
            if q:
                out.append({"year": r["year"], "month": r["month"],
                            "count": _r2s_count(q["count"], r["count"]),
                            "value": _r2s_value(q["value"], r["value"])})
        return out
    metric = METRIC_BY_KEY.get(metric_key)
    if not metric or metric["col"] in _DERIVED_METRICS:
        return []
    where, _ = _filter_sql(filters)
    kind = _kind_clause(metric)
    if kind:
        where += f" AND {kind}"
    col = _group_col(boundary)
    where += _selection_sql(col, selected_ids)
    expr = _metric_expr(metric)
    sql = (
        "SELECT extract(year from to_timestamp(close_date_ts / 1000.0))::int AS y, "
        "extract(month from to_timestamp(close_date_ts / 1000.0))::int AS m, "
        f"count(*)::int AS n, percentile_cont(0.5) WITHIN GROUP (ORDER BY {expr}) AS med "
        f"FROM {SOURCE} WHERE {where} AND close_date_ts > 0 AND {expr} IS NOT NULL "
        "GROUP BY 1, 2 ORDER BY 1, 2"
    )
    return [
        {"year": int(r.get("y") or 0), "month": int(r.get("m") or 0),
         "count": int(r.get("n") or 0), "value": _num(r.get("med"))}
        for r in fd.sql_rows(sql)
        if int(r.get("y") or 0) > 0
    ]


def build_forecast(series: list[dict]) -> dict | None:
    """Weighted least-squares trend over the uploaded periods.

    Port of the old app's buildForecast(): recency-weighted (0.9^age) and
    sample-weighted (sqrt(n)) regression. It only FITS the uploaded periods —
    no months/years are invented (owner decision 2026-09-24); the 3/5-year
    numbers are the trend evaluated 3 and 5 periods past the last real one.
    """
    pts = [p for p in (series or []) if p.get("value") is not None]
    if len(pts) < 2:
        return None
    import math

    x = list(range(len(pts)))
    y = [float(p["value"]) for p in pts]
    counts = [max(1, int(p.get("count") or 0)) for p in pts]
    last = x[-1]
    weights = [(0.9 ** (last - i)) * math.sqrt(counts[i]) for i in x]
    wsum = sum(weights)
    if wsum <= 0:
        return None
    mean_x = sum(weights[i] * x[i] for i in x) / wsum
    mean_y = sum(weights[i] * y[i] for i in x) / wsum
    sxx = sum(weights[i] * x[i] * x[i] for i in x) - wsum * mean_x * mean_x
    sxy = sum(weights[i] * x[i] * y[i] for i in x) - wsum * mean_x * mean_y
    slope = (sxy / sxx) if sxx else 0.0
    intercept = mean_y - slope * mean_x
    if not (math.isfinite(slope) and math.isfinite(intercept)):
        return None

    fitted = [slope * xi + intercept for xi in x]
    ss_res = sum(weights[i] * (y[i] - fitted[i]) ** 2 for i in x)
    ss_tot = sum(weights[i] * (y[i] - mean_y) ** 2 for i in x)
    r2 = (1 - ss_res / ss_tot) if ss_tot > 0 else 0.0
    sigma = math.sqrt(ss_res / wsum) if wsum > 0 else 0.0

    def half(xi: float) -> float:
        return 1.96 * sigma * math.sqrt(max(0.0, 1 + 1 / wsum + ((xi - mean_x) ** 2) / (sxx or 1)))

    lower = [max(0.0, fitted[i] - half(x[i])) for i in x]
    upper = [fitted[i] + half(x[i]) for i in x]
    baseline = slope * last + intercept
    pct = (slope / baseline * 100.0) if baseline else 0.0

    return {
        "periods": [str(p.get("period") or "") for p in pts],
        "actual": y,
        "counts": counts,
        "fitted": fitted,
        "lower": lower,
        "upper": upper,
        "slope": slope,
        "delta": slope,
        "pct": pct,
        "r2": r2,
        "baseline": baseline,
        "forecast3yr": baseline + slope * 3,
        "forecast5yr": baseline + slope * 5,
        "count": len(pts),
    }


YB_FIRST_DECADE = 1920      # older homes share one "Before 1920" bucket
YB_OLDEST = 1800            # earlier years are typos (2, 220, 1670 ...)


def year_built_histogram(filters: dict, period: str, boundary: str,
                         selected_ids: list[int] | None = None) -> list[dict]:
    """Year built by decade: "Before 1920", "1920–1929", ... "2020–2029".

    Years outside 1800 .. next year are data-entry typos (5550, 20182020)
    and are left out instead of landing in the first or last bucket."""
    import datetime as _dt

    last_ok = _dt.date.today().year + 1          # new construction can be listed for next year
    where, _ = _filter_sql(filters)
    where += " AND coalesce(listing_type, 'sale') NOT IN ('rent', 'tax')"
    per = _period_sql(period)
    if per:
        where += f" AND {per}"
    col = _group_col(boundary)
    where += _selection_sql(col, selected_ids)
    sql = (
        f"SELECT CASE WHEN year_built < {YB_FIRST_DECADE} THEN 0 "
        f"ELSE (year_built // 10) * 10 END AS decade, count(*)::int AS n "
        f"FROM {SOURCE} WHERE {where} AND year_built BETWEEN {YB_OLDEST} AND {last_ok} "
        "GROUP BY 1 ORDER BY 1"
    )
    counts = {int(r.get("decade") or 0): int(r.get("n") or 0) for r in fd.sql_rows(sql)}
    out = []
    if counts.get(0):
        out.append({"bucket": f"Before {YB_FIRST_DECADE}", "from": None, "to": YB_FIRST_DECADE - 1,
                    "count": counts[0]})
    decades = [d for d in counts if d]
    if decades:
        # every decade between the oldest and the newest, so gaps show as 0
        for d in range(min(decades), max(decades) + 1, 10):
            out.append({"bucket": f"{d}\u2013{d + 9}", "from": d, "to": d + 9, "count": counts.get(d, 0)})
    return out


def distinct_values(column: str, limit: int = 200) -> list[str]:
    """Distinct values for a filter dropdown (property types, cities, schools)."""
    sql = (
        f"SELECT {column} AS v, count(*)::int AS n FROM {SOURCE} "
        f"WHERE upload_session_id IS NULL AND {column} IS NOT NULL AND {column} <> '' "
        f"GROUP BY 1 ORDER BY n DESC LIMIT {int(limit)}"
    )
    return [str(r.get("v")) for r in fd.sql_rows(sql) if r.get("v")]


def dataset_status() -> dict:
    """Row counts by year + total — for the summary bar."""
    rows = fd.sql_rows(
        f"SELECT dataset_year AS yr, count(*)::int AS n FROM {SOURCE} "
        "WHERE upload_session_id IS NULL GROUP BY 1 ORDER BY 1"
    )
    by_year = {str(r.get("yr")): int(r.get("n") or 0) for r in rows}
    return {"byYear": by_year, "total": sum(by_year.values())}


def data_source_status() -> dict:
    """The shared data RESDOGS reads (for the admin's Data source panel)."""
    tables = []
    for table in ("sales", "rentals"):
        try:
            r = fd.sql_rows(
                f'SELECT count(*)::int AS n, max("Close Date") AS last_close, '
                f'count(poly_id_subdivisions)::int AS placed FROM {table}',
                use_cache=False,
            )[0]
            tables.append({"table": table, "rows": r["n"], "lastClose": str(r["last_close"] or "")[:10],
                           "withSubdivision": r["placed"]})
        except Exception as exc:  # noqa: BLE001
            tables.append({"table": table, "error": str(exc)[:160]})
    boundaries = []
    for key, (layer, col) in RS_BOUNDARIES.items():
        entry = {"boundary": key, "file": f"{layer}.gpkg", "column": col}
        try:
            entry["polygons"] = len(boundary_features(key))
            entry["version"] = r2_version(f"{layer}.gpkg")
            st = _r2_state.get(f"{layer}.gpkg") or {}
            entry["checkedAt"] = int(st.get("checked") or 0)
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)[:160]
        boundaries.append(entry)
    return {
        "pipeline": "houston-realestate/scripts/monthly_update.py",
        "tables": tables,
        "boundaries": boundaries,
        "referenceDate": reference_date().strftime("%Y-%m-%d"),
        "r2CheckEverySeconds": int(_R2_CHECK_EVERY),
        **md_data.version_status(),
    }
