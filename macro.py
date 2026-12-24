"""Public market data for the Houston Market Overview card.

Every series comes from FRED (Federal Reserve Bank of St. Louis), which
republishes them as plain CSV without an API key:

  * Freddie Mac weekly mortgage rates (30- and 15-year fixed)
  * Realtor.com monthly listing data for the Houston metro (CBSA 26420)
  * FHFA house price index for the Houston metro (quarterly)
  * BLS unemployment rate and Census building permits for the Houston metro
  * University of Michigan consumer sentiment (national, monthly)

Read-only (HTTP GET). Results are kept in memory for a few hours; a failed
series is reported as missing instead of failing the card.
"""

from __future__ import annotations

import csv
import io
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={id}"
TTL = 6 * 3600.0           # the fastest series is weekly
THURSDAY_TTL = 3600.0      # Freddie Mac publishes the weekly rates on Thursdays
RETRY = 300.0              # after a failure, try again in 5 minutes


def _ttl(now: float) -> float:
    """How long a fetch stays fresh: hourly on Thursdays (US Eastern), when
    the new weekly mortgage rates come out, every 6 hours otherwise."""
    from datetime import datetime, timedelta, timezone
    try:
        from zoneinfo import ZoneInfo
        eastern = datetime.fromtimestamp(now, ZoneInfo("America/New_York"))
    except Exception:  # noqa: BLE001 - no tz database: Eastern standard time is close enough
        eastern = datetime.fromtimestamp(now, timezone(timedelta(hours=-5)))
    return THURSDAY_TTL if eastern.weekday() == 3 else TTL

SERIES = {
    "rate30": ("MORTGAGE30US", "30-year fixed mortgage rate", "Freddie Mac PMMS"),
    "rate15": ("MORTGAGE15US", "15-year fixed mortgage rate", "Freddie Mac PMMS"),
    "active": ("ACTLISCOU26420", "Active listings, Houston metro", "Realtor.com"),
    "newListings": ("NEWLISCOU26420", "New listings, Houston metro", "Realtor.com"),
    "priceCuts": ("PRIREDCOU26420", "Listings with a price cut, Houston metro", "Realtor.com"),
    "listPrice": ("MEDLISPRI26420", "Median listing price, Houston metro", "Realtor.com"),
    "dom": ("MEDDAYONMAR26420", "Median days on market, Houston metro", "Realtor.com"),
    "hpi": ("ATNHPIUS26420Q", "House price index, Houston metro", "FHFA"),
    "unemployment": ("HOUS448URN", "Unemployment rate, Houston metro", "BLS"),
    "permits": ("HOUS448BP1FH", "Single-family building permits, Houston metro", "Census"),
    "sentiment": ("UMCSENT", "Consumer sentiment (U.S.)", "University of Michigan"),
}

_cache: dict = {"at": 0.0, "data": None}
_lock = threading.Lock()


def _fetch(series_id: str) -> list[tuple[str, float]]:
    # FRED's CDN stalls on some custom/browser User-Agent strings but answers
    # urllib's default one, so no header is set. One quick retry on a stall.
    url = FRED_CSV.format(id=series_id)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                text = resp.read().decode("utf-8", "replace")
            break
        except TimeoutError:
            if attempt:
                raise
    out = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 2 or row[0].startswith("observation") or row[0] == "DATE":
            continue
        try:
            out.append((row[0], float(row[1])))
        except ValueError:      # "." marks a missing value
            continue
    return out


def _summary(key: str, obs: list[tuple[str, float]]) -> dict:
    sid, label, source = SERIES[key]
    if not obs:
        return {"key": key, "id": sid, "label": label, "source": source, "status": "missing"}
    date, value = obs[-1]
    step = 7 if key in ("rate30", "rate15") else 90 if key == "hpi" else 30

    from datetime import date as _date, timedelta

    def back(days: int):
        """The latest observation at least `days` before the newest one (by
        date, so a missing month in the series cannot shift the comparison)."""
        limit = _date.fromisoformat(date) - timedelta(days=days - 3)
        for d, v in reversed(obs[:-1]):
            if _date.fromisoformat(d) <= limit:
                return d, v
        return None

    yr, mo = back(365), back(28 if step == 7 else 28 if step == 30 else 85)
    hist_n = 53 if step == 7 else 5 if step == 90 else 25
    return {
        "key": key, "id": sid, "label": label, "source": source, "status": "ok",
        "date": date, "value": value,
        "yearAgo": yr[1] if yr else None, "yearAgoDate": yr[0] if yr else None,
        "prev": mo[1] if mo else None, "prevDate": mo[0] if mo else None,
        "history": [[d, v] for d, v in obs[-hist_n:]],
        "longRunAvg": (sum(v for _, v in obs) / len(obs)) if key == "sentiment" else None,
        "url": f"https://fred.stlouisfed.org/series/{sid}",
    }


def overview() -> dict:
    """{"series": {key: summary}, "fetchedAt": epoch seconds}."""
    now = time.time()
    with _lock:
        if _cache["data"] is not None and now - _cache["at"] < _ttl(now):
            return _cache["data"]
    results: dict[str, dict] = {}

    def one(key):
        try:
            return key, _summary(key, _fetch(SERIES[key][0]))
        except Exception as exc:  # noqa: BLE001 - one series failing must not fail the card
            print(f"[macro] {SERIES[key][0]} failed: {exc}")
            return key, _summary(key, [])

    with ThreadPoolExecutor(max_workers=len(SERIES)) as pool:
        for key, summ in pool.map(one, SERIES):
            results[key] = summ
    data = {"series": results, "fetchedAt": now}
    ok = all(s["status"] == "ok" for s in results.values())
    with _lock:
        prev = _cache["data"]
        if ok or prev is None:
            _cache.update(at=now if ok else now - _ttl(now) + RETRY, data=data)
        else:
            # Keep the last complete answer; fill in what still came back.
            merged = {k: (v if v["status"] == "ok" else prev["series"].get(k, v)) for k, v in results.items()}
            data = {"series": merged, "fetchedAt": now}
            _cache.update(at=now - _ttl(now) + RETRY, data=data)
    return data
