"""
chat.py — Ressy, the ResDogs AI assistant.

Port of `new kwizi`'s /api/chat: Gemini with function calling. The tools map
to the SAME UI actions the old app had (select areas, change boundary, metric,
filters, period) plus a live stats lookup against our SQL data.

The model is called through the REST API so no extra SDK is needed.
"""

import json
import re
import urllib.error
import urllib.request

import engine
import geo
from metrics import DEFAULT_FILTERS, MAX_REPORT_AREAS, RATING_OPTIONS
import firebase_data as fd
from metrics import BOUNDARY_BY_KEY, METRIC_BY_KEY

MODEL = fd._env("GEMINI_MODEL") or "gemini-flash-latest"
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"

BOUNDARY_KEYS = ["subdivisions", "zipcodes", "highschools", "elementary", "middle", "neighborhoods", "areas"]
METRIC_KEYS = list(METRIC_BY_KEY.keys())
PERIOD_KEYS = ["r5y", "r3y", "r1y", "all", "30d", "90d", "6m", "ytd", "1y", "2y", "3y", "4y", "5y"]

TOOLS = [
    {
        "name": "find_area_by_address",
        "description": (
            "Which subdivision / ZIP code / school zone a street address is in, from the address's map "
            "location. ALWAYS use this (or the address field of select_map_areas / get_area_stats) for an "
            "address; never name the area from memory."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "address": {"type": "string", "description": "Street address, e.g. '2306 Millerton Ln, Katy 77450'."},
                "boundary": {"type": "string", "enum": BOUNDARY_KEYS,
                             "description": "Boundary to look in (default: the map's current boundary)."},
            },
            "required": ["address"],
        },
    },
    {
        "name": "select_map_areas",
        "description": (
            "Select areas on the map and optionally generate the report. By name (areas), by a street "
            "address, or EVERY area of the map's boundary that lies inside other areas (within + "
            "within_boundary), e.g. all subdivisions in ZIP 77494: set_map_boundary('subdivisions') first, "
            "then within=['77494'], within_boundary='zipcodes'. Never list names from memory for that."),
        "parameters": {
            "type": "object",
            "properties": {
                "address": {"type": "string", "description": (
                    "A street address instead of area names: the area that contains it on the map is used.")},
                "areas": {"type": "array", "items": {"type": "string"},
                          "description": "Area names as the user said them (e.g. ['Katy', 'Sugar Land'])."},
                "within": {"type": "array", "items": {"type": "string"}, "description": (
                    "Names of the containing areas, e.g. ['77494'] or ['Seven Lakes']: selects every area of "
                    "the current boundary that lies (mostly) inside them.")},
                "within_boundary": {"type": "string", "enum": [b for b in BOUNDARY_KEYS if b != "areas"],
                                    "description": "The boundary the `within` names belong to (default zipcodes)."},
                "generate_report": {"type": "boolean",
                                    "description": "True if the user also asked for a report/analysis."},
            },
        },
    },
    {
        "name": "set_map_boundary",
        "description": "Change the geographic boundary layer on the map.",
        "parameters": {
            "type": "object",
            "properties": {"boundary": {"type": "string", "enum": BOUNDARY_KEYS}},
            "required": ["boundary"],
        },
    },
    {
        "name": "set_map_metric",
        "description": "Change the active market metric displayed on the map.",
        "parameters": {
            "type": "object",
            "properties": {"metric": {"type": "string", "enum": METRIC_KEYS}},
            "required": ["metric"],
        },
    },
    {
        "name": "set_map_period",
        "description": "Change the close period (time window) of the map.",
        "parameters": {
            "type": "object",
            "properties": {"period": {"type": "string", "enum": PERIOD_KEYS}},
            "required": ["period"],
        },
    },
    {
        "name": "set_map_filters",
        "description": (
            "Apply property filters to the map and report. Only send the filters the user asked for; "
            "the others keep their current value. reset=true clears every filter first."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reset": {"type": "boolean", "description": "Clear all filters (back to the defaults) before applying the rest."},
                "filters": {
                    "type": "object",
                    "properties": {
                        "saleMin": {"type": "number"}, "saleMax": {"type": "number"},
                        "rentMin": {"type": "number"}, "rentMax": {"type": "number"},
                        "bedsMin": {"type": "number"}, "bedsMax": {"type": "number"},
                        "bathsMin": {"type": "number"}, "bathsMax": {"type": "number"},
                        "sqftMin": {"type": "number"}, "sqftMax": {"type": "number"},
                        "pricePerSqftMin": {"type": "number", "description": "Sale price per sq.ft., dollars."},
                        "pricePerSqftMax": {"type": "number"},
                        "lotSizeMin": {"type": "number", "description": "Lot size in square feet (1 acre = 43,560)."},
                        "lotSizeMax": {"type": "number"},
                        "yearMin": {"type": "number"}, "yearMax": {"type": "number"},
                        "domMin": {"type": "number", "description": "Days on market."}, "domMax": {"type": "number"},
                        "l2sMin": {"type": "number", "description": "Sold vs list price, % (100 = at asking)."},
                        "l2sMax": {"type": "number"},
                        "pool": {"type": "string", "enum": ["any", "yes", "no"]},
                        "propertyType": {"type": "string", "enum": ["single-family", "all", "other"],
                                         "description": "single-family homes (default), all types, or other types (townhouses, condos, multi-family...)."},
                        "cities": {"type": "array", "items": {"type": "string"}},
                        "schoolDistricts": {"type": "array", "items": {"type": "string"}, "description": "e.g. ['Katy ISD']"},
                        "elementary": {"type": "array", "items": {"type": "string"}},
                        "middle": {"type": "array", "items": {"type": "string"}},
                        "highschools": {"type": "array", "items": {"type": "string"}},
                        "elementaryRating": {"type": "array", "items": {"type": "string", "enum": RATING_OPTIONS}},
                        "middleRating": {"type": "array", "items": {"type": "string", "enum": RATING_OPTIONS}},
                        "highRating": {"type": "array", "items": {"type": "string", "enum": RATING_OPTIONS}},
                    },
                },
            },
        },
    },
    {
        "name": "report_matching_areas",
        "description": (
            "Generate the report on EVERY area the map shows after the other changes in this turn "
            "(boundary, metric, period, filters, color range with hide_outside, min_properties). Use it "
            "for requests like 'report for subdivisions with rent-to-sale above 0.1 and the highest "
            "confidence'. Set those first, then call this. It refuses when too many areas match."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "set_color_scale",
        "description": (
            "Control the map's color bar (Scale Range): a custom Min/Max in the units of the current metric, "
            "back to automatic, reverse the colors, or hide (filter out) areas outside the range."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "auto": {"type": "boolean", "description": "true = automatic range from the data (drops a custom Min/Max)."},
                "min": {"type": "number", "description": "Lower end of the range, in the metric's units."},
                "max": {"type": "number", "description": "Upper end of the range, in the metric's units."},
                "reverse": {"type": "boolean", "description": "Reverse the color order."},
                "hide_outside": {"type": "boolean", "description": "Hide and make unselectable the areas outside Min-Max."},
                "min_properties": {"type": "number", "description": (
                    "Confidence level: hide areas whose numbers rest on fewer properties than this. "
                    "Levels: 1 = Lowest (show all), 6 = Low, 15 = Higher, 50 = Highest; any number works.")},
            },
        },
    },
    {
        "name": "get_area_stats",
        "description": "Look up live statistics for one or more areas in the current metric and period.",
        "parameters": {
            "type": "object",
            "properties": {"areas": {"type": "array", "items": {"type": "string"}},
                           "address": {"type": "string", "description": (
                               "A street address instead of area names: the area that contains it is used.")}},
            "required": ["areas"],
        },
    },
    {
        "name": "ask_interactive_question",
        "description": "Ask a multiple-choice question; the UI renders buttons.",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}},
                "multi_select": {"type": "boolean"},
            },
            "required": ["question", "options"],
        },
    },
]


def _scale_text(sc: dict) -> str:
    if not sc:
        return "n/a"
    rng = "automatic" if sc.get("auto") else f"custom {sc.get('min')} to {sc.get('max')}"
    extra = [x for x, on in (("reversed", sc.get("reverse")), ("hiding areas outside", sc.get("hideOutside"))) if on]
    if (sc.get("minProperties") or 1) > 1:
        extra.append(f"only areas with at least {sc.get('minProperties')} properties")
    return f"{rng} (data range {sc.get('dataMin')} to {sc.get('dataMax')})" + (f", {', '.join(extra)}" if extra else "")


def _filters_text(f: dict) -> str:
    out = []
    for key, (lo, hi) in _NUM_FILTERS.items():
        if key.endswith("Min"):
            base = key[:-3]
            a, b = f.get(key, lo), f.get(base + "Max", hi)
            if (a is not None and a > lo) or (b is not None and b < hi):
                out.append(f"{base} {a}-{b}")
    for key in ("propertyTypes", "pool", *_LIST_FILTERS, "elementaryRating", "middleRating", "highRating"):
        v = f.get(key)
        if v and v != DEFAULT_FILTERS.get(key):
            out.append(f"{key}={v}")
    return ", ".join(out) or "none (defaults)"


def _system_prompt(context: dict) -> str:
    ctx = context or {}
    stats = ctx.get("stats") or {}
    health = ctx.get("health") or {}
    return f"""
You are Ressy, the friendly Houston real-estate assistant of ResDogs.
You answer ONLY with the internal data of this platform.

### Current UI context
- Boundary: {ctx.get('boundary') or 'subdivisions'}
- Metric: {ctx.get('metricLabel') or ctx.get('metric') or 'Sales Price'}
- Period: {ctx.get('periodLabel') or ctx.get('period') or 'Last 5 years'}
- Selected areas: {", ".join(ctx.get('selectedNames') or []) or 'none'}
- Rows in the selection: {stats.get('count') or 0}
- Average sale price: {stats.get('avgSale') or 'n/a'}
- Median rent: {stats.get('medianRent') or 'n/a'}
- Market health: {health.get('label') or 'n/a'} ({health.get('score') or 'n/a'})
- Color bar: {_scale_text(ctx.get('scale') or {})}
- Active filters: {_filters_text(ctx.get('filters') or {})}

### Rules
1. Use ONLY the data above and the tool results. Never invent numbers.
2. If the data is not available, say so plainly.
3. Reply in the same language the user writes in (Spanish or English).
4. When the user asks to see/filter properties, call set_map_filters with only the filters
   they named: price, rent, beds, baths, sqft, price per sqft, lot size (sq ft; 1 acre =
   43,560), year built, days on market, sold-vs-list %, pool, property type (single-family,
   all, other = townhouses/condos/multi-family), cities, school districts, schools and
   school ratings. A bare price like "under 500" means $500,000 for sales; rents are monthly
   (no x1000). "Clear the filters" = reset=true. If a name is reported not_found, say so.
4b. When the user asks to color only a range, change the scale, reverse the colors or hide
   areas outside a range, call set_color_scale. Min/Max are in the current metric's units
   (dollars, days, %, or a ratio like 0.06); "back to normal/automatic" = auto=true.
   If they also change the metric, call set_map_metric first.
4c. "Areas with enough data / at least N sales / high confidence" = set_color_scale
   min_properties (Low = 6, Higher = 15, Highest = 50, or the user's number).
4d. "Report for <areas> with <metric> above/below X ..." = set the boundary and metric, then
   set_color_scale (min/max, hide_outside=true, min_properties if asked), then
   report_matching_areas. If it answers too many areas, give the number and the limit and
   ask the user to narrow it down; never claim a report was generated when it was refused.
4e. A street address: NEVER name its subdivision / ZIP / school from memory. Pass it as
   `address` to select_map_areas or get_area_stats (after set_map_boundary if they want a
   different boundary), or call find_area_by_address. Say the area was found from the
   address's location on the map; if located_by says approximate, say so; if the lookup
   fails, say so and ask for the area name.
4f. When a figure rests on few properties (confidence Lowest or Low), say so, e.g. "only 2
   sales in the last 90 days (Lowest confidence)", and suggest a longer period.
5. When the user asks to highlight/find areas or asks for a report, call
   select_map_areas with generate_report=true if they asked for a report.
5b. "All <subdivisions / schools / ...> in <ZIP / school zone / ...>": set_map_boundary to the kind
   of area to select, then select_map_areas with within=[the containing area] and within_boundary
   (zipcodes for a ZIP). Report the selected_count; never list or guess the names yourself.
6. Keep answers short (2-4 sentences) and concrete.
7. After a tool call, confirm in one sentence what you changed.
{_PHONE_RULES if ctx.get('device') == 'phone' else ''}
""".strip()


# The user is on a phone, where the map is hard to work with: Ressy does the work.
_PHONE_RULES = """
8. The user is on a PHONE and can barely use the map. Never ask them to click, tap, drag,
   draw a box or lasso, or open the filters; do it for them with the tools. When they ask
   about an area, give its key numbers in the chat (get_area_stats); when they ask for a
   report or a comparison, generate it (select_map_areas with generate_report=true, or
   report_matching_areas). Keep replies to 1-3 short sentences.
""".rstrip()


def _gemini(contents: list, context: dict, tools: bool = True) -> dict:
    key = fd._env("GOOGLE_GENERATIVE_AI_API_KEY") or fd._env("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GOOGLE_GENERATIVE_AI_API_KEY is not configured")
    body = {
        "systemInstruction": {"parts": [{"text": _system_prompt(context)}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 900},
    }
    if tools:
        body["tools"] = [{"functionDeclarations": TOOLS}]
    req = urllib.request.Request(
        API_URL.format(model=MODEL, key=key),
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"Gemini HTTP {exc.code}: {raw[:300]}") from None



def _match_areas(boundary: str, terms: list[str], per_term: int = 8, limit: int = 300) -> list[int]:
    """poly_ids whose key or label matches one of the model's area terms:
    every exact match, and up to `per_term` fuzzy ones for each term."""
    try:
        pidx = engine.poly_index(boundary)
    except Exception:  # noqa: BLE001
        return []
    candidates = [
        (pid, key, label.upper())
        for pid, (key, label) in enumerate(zip(pidx["keys"], pidx["labels"]))
        if key
    ]
    out: list[int] = []
    for term in terms:
        t = fd.clean_boundary_name(term)
        t_plain = " ".join(str(term or "").upper().split())
        if not t:
            continue
        # An exact name wins outright; fuzzy containment is the fallback
        # (otherwise "Woodlands Creekside Park W" also picks "Woodland").
        exact = [pid for pid, key, label in candidates if t == key or t_plain == label]
        if exact:
            for pid in exact:
                if pid not in out:
                    out.append(pid)
        else:
            fuzzy = 0
            for pid, key, label in candidates:
                if t in key or key in t or (t_plain and (t_plain in label or label in t_plain)):
                    if pid not in out:
                        out.append(pid)
                        fuzzy += 1
                    if fuzzy >= per_term:
                        break
        if len(out) >= limit:
            return out[:limit]
    return out


def _area_rows(boundary: str, metric: str, filters: dict, period: str,
               poly_ids: list[int]) -> list[dict]:
    values = engine.aggregate_by_poly(metric, boundary, filters, period)
    labels = engine.poly_index(boundary)["labels"]
    rows = []
    for pid in poly_ids:
        n = int((values.get(pid) or {}).get("count", 0) or 0)
        rows.append({"poly_id": pid, "label": labels[pid], "value": (values.get(pid) or {}).get("value"),
                     "count": n, "confidence": _confidence(n)})
    return rows


_WITHIN_LIST_MAX = 25   # names and rows sent back to the model; the map gets every area


def _select_within(boundary: str, metric: str, filters: dict, period: str, args: dict) -> tuple[dict, dict | None]:
    """Every area of the map's boundary inside the named outer areas (e.g. subdivisions in ZIP 77494)."""
    outer_b = args.get("within_boundary") if args.get("within_boundary") in BOUNDARY_BY_KEY else "zipcodes"
    if outer_b == "areas":
        outer_b = "zipcodes"
    if outer_b == boundary:
        return {"ok": False, "error": (f"the map already shows {BOUNDARY_BY_KEY[boundary]['name']}; call "
                                       "set_map_boundary for the areas to select (e.g. subdivisions) first")}, None
    outer_ids = _match_areas(outer_b, args.get("within") or [])
    if not outer_ids:
        return {"ok": False, "error": f"no {BOUNDARY_BY_KEY[outer_b]['name']} named {args.get('within')}"}, None
    matched = engine.areas_within(boundary, outer_b, outer_ids)
    outer_labels = [engine.poly_index(outer_b)["labels"][p] for p in outer_ids]
    if not matched:
        return {"ok": False, "within": outer_labels,
                "error": f"no {BOUNDARY_BY_KEY[boundary]['name']} lie inside {', '.join(outer_labels)}"}, None
    stats = engine.area_stats(filters, period, matched, boundary)
    per = _area_rows(boundary, metric, filters, period, matched)
    per.sort(key=lambda a: -a["count"])
    result = {"ok": True, "within": outer_labels, "selected_count": len(matched),
              "stats": stats, "areas_with_most_sales": per[:_WITHIN_LIST_MAX],
              "note": (f"All {len(matched)} {BOUNDARY_BY_KEY[boundary]['name']} inside are selected on the map; "
                       "only the busiest are listed here. Give the total.")}
    return result, {"type": "select_areas", "poly_ids": matched, "report": bool(args.get("generate_report"))}


def _confidence(n: int) -> str:
    """The map's Confidence level for a sample size (see CONF_LEVELS in map.js)."""
    return "Lowest" if n <= 5 else "Low" if n <= 14 else "Higher" if n <= 49 else "Highest"


# Numeric filters: key -> (lowest, highest) allowed, from the sidebar's bounds.
_NUM_FILTERS = {k: (DEFAULT_FILTERS[k.replace("Max", "Min")], DEFAULT_FILTERS[k.replace("Min", "Max")])
                for k in DEFAULT_FILTERS if k.endswith(("Min", "Max")) and isinstance(DEFAULT_FILTERS[k], (int, float))}
# List filters: filter key -> column of the distinct values the sidebar offers.
_LIST_FILTERS = {"cities": "city", "schoolDistricts": "school_district", "elementary": "elementary",
                 "middle": "middle", "highschools": "highschools"}
_NAME_NOISE = re.compile(
    r"\b(INDEPENDENT SCHOOL DISTRICT|ISD|SCHOOL DISTRICT|SCHOOL|ELEMENTARY|ELEM|"
    r"JUNIOR HIGH|MIDDLE|HIGH|INTERMEDIATE|ACADEMY)\b")


# Common short names of Houston-area districts -> the name in the data.
_ALIASES = {
    "CY FAIR": "CYPRESS FAIRBANKS", "CYFAIR": "CYPRESS FAIRBANKS", "CFISD": "CYPRESS FAIRBANKS",
    "HISD": "HOUSTON", "FBISD": "FORT BEND", "KISD": "KATY", "SBISD": "SPRING BRANCH",
    "LAMAR CISD": "LAMAR CONSOLIDATED", "CCISD": "CLEAR CREEK", "PISD": "PEARLAND",
}


def _norm_name(v: str) -> str:
    v = str(v or "").upper()
    v = re.sub(r"^\s*\d+\s*-\s*", "", v)                          # "30 - Katy" -> "KATY"
    v = re.sub(r"\(.*?\)", " ", v)                                  # "(HOUSTON)"
    v = " ".join(re.sub(r"[^A-Z0-9 ]", " ", v).split())
    for short, full in _ALIASES.items():
        if v == short or v.startswith(short + " "):
            v = full + v[len(short):]
            break
    return " ".join(_NAME_NOISE.sub(" ", v).split())


def _match_values(column: str, names: list) -> tuple[list[str], list[str]]:
    """The sidebar's exact values for the names the user said, and the names not found."""
    values = engine.distinct_values(column, limit=3000)
    norm = [(v, _norm_name(v)) for v in values]
    found, missing = [], []
    for name in names or []:
        t = _norm_name(name)
        if not t:
            continue
        exact = [v for v, n in norm if n == t]
        hits = exact or [v for v, n in norm if t in n.split() or (len(t) >= 4 and t in n)]
        if hits:
            for v in hits[:6]:
                if v not in found:
                    found.append(v)
        else:
            missing.append(str(name))
    return found, missing


def _filters_tool(args: dict) -> tuple[dict, dict | None]:
    patch = args.get("filters") or {}
    clean: dict = {}
    for key, (lo, hi) in _NUM_FILTERS.items():
        v = patch.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            clean[key] = max(lo, min(hi, v))
    if patch.get("pool") in ("any", "yes", "no"):
        clean["pool"] = patch["pool"]
    if patch.get("propertyType") in ("single-family", "all", "other"):
        clean["propertyTypes"] = [patch["propertyType"]]
    not_found = {}
    for key, column in _LIST_FILTERS.items():
        if isinstance(patch.get(key), list):
            found, missing = _match_values(column, patch[key])
            clean[key] = found
            if missing:
                not_found[key] = missing
    for key in ("elementaryRating", "middleRating", "highRating"):
        if isinstance(patch.get(key), list):
            clean[key] = [g for g in patch[key] if g in RATING_OPTIONS]
    reset = bool(args.get("reset"))
    result = {"ok": True, "reset": reset, "applied": clean}
    if not_found:
        result["not_found"] = not_found
    if not clean and not reset:
        return {"ok": False, "error": "no valid filter given", **({"not_found": not_found} if not_found else {})}, None
    return result, {"type": "set_filters", "filters": clean, "reset": reset}


def _scale_tool(args: dict, context: dict) -> tuple[dict, dict | None]:
    action: dict = {"type": "set_scale"}
    if args.get("auto") is True:
        action["auto"] = True
    lo, hi = args.get("min"), args.get("max")
    if isinstance(lo, (int, float)) and not isinstance(lo, bool):
        action["min"] = float(lo)
    if isinstance(hi, (int, float)) and not isinstance(hi, bool):
        action["max"] = float(hi)
    if "min" in action and "max" in action and action["min"] > action["max"]:
        action["min"], action["max"] = action["max"], action["min"]
    mp = args.get("min_properties")
    if isinstance(mp, (int, float)) and not isinstance(mp, bool):
        action["minCount"] = max(1, min(5000, int(round(mp))))
    for key, out in (("reverse", "reverse"), ("hide_outside", "hide")):
        if isinstance(args.get(key), bool):
            action[out] = args[key]
    if len(action) == 1:
        return {"ok": False, "error": "nothing to change"}, None
    scale = (context or {}).get("scale") or {}
    return {"ok": True, "applied": {k: v for k, v in action.items() if k != "type"},
            "dataRange": [scale.get("dataMin"), scale.get("dataMax")]}, action


def _address_area(address, boundary: str, also: bool = False) -> dict:
    """The area of `boundary` that contains a street address (never a guess)."""
    address = str(address or "").strip()
    if not geo.looks_like_address(address):
        return {"ok": False, "error": "not a street address (needs a house number and a street)"}
    hit = geo.geocode(address)
    if not hit:
        return {"ok": False, "error": "address not found by the geocoder; ask the user to check it"}
    lat, lng, matched = hit
    area = geo.area_at(boundary, lat, lng)
    if not area:
        return {"ok": False, "address": matched,
                "error": f"the address is outside the mapped {BOUNDARY_BY_KEY[boundary]['name']}"}
    out = {"ok": True, "address": matched, "boundary": boundary, "poly_id": area["poly_id"], "area": area["label"],
           "located_by": "inside the polygon on the map" if area["inside"]
           else f"not inside any polygon; nearest one, {area['distanceM']} m away (say it is approximate)"}
    if also:
        others = {}
        for b in ("subdivisions", "zipcodes", "highschools", "middle", "elementary"):
            if b == boundary:
                continue
            try:
                a = geo.area_at(b, lat, lng, max_km=0.5)
                if a and a["inside"]:
                    others[BOUNDARY_BY_KEY[b]["name"]] = a["label"]
            except Exception:  # noqa: BLE001
                pass
        out["also_in"] = others
    return out


def _matching_count(context: dict) -> int:
    """How many areas the map would show for this context (value, range, confidence)."""
    ctx = context or {}
    boundary = ctx.get("boundary") if ctx.get("boundary") in BOUNDARY_BY_KEY else "subdivisions"
    metric = ctx.get("metric") if ctx.get("metric") in METRIC_BY_KEY else "Close Price"
    filters = ctx.get("filters") if isinstance(ctx.get("filters"), dict) else {}
    values = engine.aggregate_by_poly(metric, boundary, {**DEFAULT_FILTERS, **filters}, ctx.get("period") or "r5y")
    sc = ctx.get("scale") or {}
    hide = bool(sc.get("hideOutside")) and not sc.get("auto")
    lo = sc.get("min") if hide and sc.get("minCut") else None
    hi = sc.get("max") if hide and sc.get("maxCut") else None
    min_n = int(sc.get("minProperties") or 1)
    return sum(
        1 for v in values.values()
        if v.get("value") is not None and int(v.get("count") or 0) >= min_n
        and (lo is None or v["value"] >= lo) and (hi is None or v["value"] <= hi)
    )


def _report_matching(context: dict) -> tuple[dict, dict | None]:
    try:
        n = _matching_count(context)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"could not count the areas: {str(exc)[:120]}"}, None
    if n == 0:
        return {"ok": False, "matching_areas": 0, "error": "no area matches these settings"}, None
    if n > MAX_REPORT_AREAS:
        return {"ok": False, "matching_areas": n, "limit": MAX_REPORT_AREAS,
                "error": "too many areas for one report: ask the user to narrow it down "
                         "(higher confidence level, a tighter range, filters, or fewer areas)"}, None
    return {"ok": True, "matching_areas": n}, {"type": "report_visible"}


def _execute(name: str, args: dict, context: dict) -> tuple[dict, dict | None]:
    # The context comes from the browser: keep only known keys.
    boundary = context.get("boundary")
    boundary = boundary if boundary in BOUNDARY_BY_KEY else "subdivisions"
    metric = context.get("metric")
    metric = metric if metric in METRIC_BY_KEY else "Close Price"
    period = context.get("period") or "r5y"
    filters = context.get("filters") or {}
    if not isinstance(filters, dict):
        filters = {}

    if name == "find_area_by_address":
        b = args.get("boundary") if args.get("boundary") in BOUNDARY_BY_KEY else boundary
        return _address_area(args.get("address"), b, also=True), None

    if args.get("address") and name in ("select_map_areas", "get_area_stats"):
        found = _address_area(args.get("address"), boundary)
        if not found.get("ok"):
            return found, None
        matched = [found["poly_id"]]
        stats = engine.area_stats(filters, period, matched, boundary)
        per = _area_rows(boundary, metric, filters, period, matched)
        result = {"address": found["address"], "area": found["area"], "located_by": found["located_by"],
                  "matched": [a["label"] for a in per], "stats": stats, "areas": per}
        if name == "get_area_stats":
            return result, None
        return result, {"type": "select_areas", "poly_ids": matched, "report": bool(args.get("generate_report"))}

    if name == "select_map_areas" and args.get("within"):
        return _select_within(boundary, metric, filters, period, args)

    if name == "select_map_areas":
        matched = _match_areas(boundary, args.get("areas") or [])
        stats = engine.area_stats(filters, period, matched, boundary) if matched else {}
        per = _area_rows(boundary, metric, filters, period, matched) if matched else []
        result = {"matched": [a["label"] for a in per], "stats": stats, "areas": per}
        action = {"type": "select_areas", "poly_ids": matched,
                  "report": bool(args.get("generate_report"))}
        return result, action

    if name == "set_map_boundary":
        b = str(args.get("boundary") or "")
        if b in BOUNDARY_KEYS:
            return {"ok": True, "boundary": b}, {"type": "set_boundary", "boundary": b}
        return {"ok": False, "error": "unknown boundary"}, None

    if name == "set_map_metric":
        m = str(args.get("metric") or "")
        if m in METRIC_BY_KEY:
            return {"ok": True, "metric": m}, {"type": "set_metric", "metric": m}
        return {"ok": False, "error": "unknown metric"}, None

    if name == "set_map_period":
        p = str(args.get("period") or "")
        if p in PERIOD_KEYS:
            return {"ok": True, "period": p}, {"type": "set_period", "period": p}
        return {"ok": False, "error": "unknown period"}, None

    if name == "set_map_filters":
        return _filters_tool(args)

    if name == "set_color_scale":
        return _scale_tool(args, context)

    if name == "report_matching_areas":
        return _report_matching(context)

    if name == "get_area_stats":
        matched = _match_areas(boundary, args.get("areas") or [])
        if not matched:
            # Never hand the model city-wide numbers as if they were the area's.
            return {"matched": [], "error": "no area matches those names"}, None
        per = _area_rows(boundary, metric, filters, period, matched)
        return {
            "matched": [a["label"] for a in per],
            "stats": engine.area_stats(filters, period, matched, boundary),
            "areas": per,
        }, None

    if name == "ask_interactive_question":
        return {"ok": True}, {
            "type": "ask",
            "question": args.get("question") or "",
            "options": args.get("options") or [],
            "multi": bool(args.get("multi_select")),
        }

    return {"ok": False, "error": "unknown tool"}, None


def _follow(context: dict, action: dict) -> None:
    """Apply a map-changing action to the context used by later tool calls."""
    kind = action.get("type")
    if kind == "set_boundary":
        context["boundary"] = action.get("boundary")
    elif kind == "set_metric":
        context["metric"] = action.get("metric")
        # a new metric drops a custom range (the map does the same)
        sc = dict(context.get("scale") or {})
        sc.update({"auto": True, "minCut": False, "maxCut": False})
        context["scale"] = sc
    elif kind == "set_period":
        context["period"] = action.get("period")
    elif kind == "set_filters":
        base = context.get("filters") if isinstance(context.get("filters"), dict) else {}
        if action.get("reset"):
            base = dict(DEFAULT_FILTERS)
        context["filters"] = {**base, **(action.get("filters") or {})}
    elif kind == "set_scale":
        sc = dict(context.get("scale") or {})
        if action.get("auto"):
            sc.update({"auto": True, "minCut": False, "maxCut": False})
        if "min" in action:
            sc.update({"auto": False, "min": action["min"], "minCut": True})
        if "max" in action:
            sc.update({"auto": False, "max": action["max"], "maxCut": True})
        if "hide" in action:
            sc["hideOutside"] = action["hide"]
        if "minCount" in action:
            sc["minProperties"] = action["minCount"]
        context["scale"] = sc


def reply(messages: list[dict], context: dict) -> dict:
    """Run the chat turn: model -> tools -> model -> {reply, actions}."""
    contents = []
    for m in messages or []:
        role = "model" if m.get("role") == "assistant" else "user"
        text = m.get("content") or ""
        if not text:
            continue
        contents.append({"role": role, "parts": [{"text": text}]})
    if not contents:
        return {"reply": "Tell me which area or what you would like to analyse.", "actions": []}

    actions = []
    # Tokens used by this turn (CMS → Costs measures Gemini spend from them).
    used = {"calls": 0, "in": 0, "out": 0}

    def ask():
        out = _gemini(contents, context)
        meta = out.get("usageMetadata") or {}
        used["calls"] += 1
        used["in"] += int(meta.get("promptTokenCount") or 0)
        used["out"] += int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0)
        return out

    # The map as the user will see it: a tool that switches the boundary,
    # metric, period or filters changes what the NEXT tool call in this turn
    # works on (e.g. "set ZIP codes" then "stats for 77494").
    context = dict(context or {})
    data = ask()
    for _ in range(3):
        cand = (data.get("candidates") or [{}])[0]
        parts = ((cand.get("content") or {}).get("parts")) or []
        calls = [p["functionCall"] for p in parts if "functionCall" in p]
        texts = [p.get("text", "") for p in parts if p.get("text")]

        if not calls:
            return {"reply": ("\n".join(t for t in texts if t).strip()
                              or "I could not find an answer for that."), "actions": actions, "usage": used}

        contents.append({"role": "model", "parts": parts})
        responses = []
        for call in calls:
            name = call.get("name") or ""
            args = call.get("args") or {}
            try:
                result, action = _execute(name, args, context)
            except Exception as exc:  # noqa: BLE001
                result, action = {"ok": False, "error": str(exc)[:200]}, None
            if action:
                actions.append(action)
                _follow(context, action)
            responses.append({"functionResponse": {"name": name, "response": result}})
        contents.append({"role": "user", "parts": responses})
        data = ask()

    cand = (data.get("candidates") or [{}])[0]
    parts = ((cand.get("content") or {}).get("parts")) or []
    text = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
    return {"reply": text or "Done.", "actions": actions, "usage": used}
