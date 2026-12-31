"""usage.py — what the site is used for, to watch accounts and estimate costs.

Two kinds of records, both in Firestore:

  activity/{uid}   per account: lastActiveAt, counts{event: n} (all time) and
                   months{YYYY-MM: {event: n}} — what an admin sees in
                   CMS → Accounts.
  usage/{YYYY-MM}  the whole site per month: requests, serverSeconds,
                   dbQueries, dbSeconds, chats, geminiCalls, geminiIn/Out
                   (tokens), reports, pdfs, savedAreas — the measured side of
                   CMS → Costs.

Per-account events are written when they happen (a chat, a report, a PDF:
a few writes per user per day). Site totals are added up in memory and sent
every FLUSH_SECONDS, so a busy map does not cost a Firestore write per
request. Serverless instances may stop before a flush: the totals are
approximate, by design.

Writes go through Firestore's commit API with `increment` transforms, so
concurrent instances add up instead of overwriting each other. In the
READ_ONLY sandbox the writes are refused and silently skipped.
"""

import json
import threading
import time
import urllib.request
from datetime import datetime, timezone

import firebase_data as fd

FLUSH_SECONDS = 60.0
EVENTS = ("chat", "report", "pdf", "savedArea")

_lock = threading.Lock()
_pending: dict[str, float] = {}
_last_flush = time.time()


def month_key(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), tz=timezone.utc).strftime("%Y-%m")


def _doc_name(path: str) -> str:
    return f"projects/{fd.PROJECT}/databases/(default)/documents/{path}"


def _commit(writes: list[dict]) -> None:
    url = f"https://firestore.googleapis.com/v1/projects/{fd.PROJECT}/databases/(default)/documents:commit"
    req = urllib.request.Request(
        url, data=json.dumps({"writes": writes}).encode(), method="POST",
        headers={"Authorization": f"Bearer {fd.token()}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        r.read()


def _increments(path: str, counts: dict[str, float], set_fields: dict | None = None) -> dict:
    """One commit write: add `counts` to the doc's fields, set `set_fields`; creates the doc if needed."""
    fields = {k: fd._fs_value(v) for k, v in (set_fields or {}).items()}
    transforms = []
    for field, n in counts.items():
        if not n:
            continue
        value = {"integerValue": str(int(n))} if float(n).is_integer() else {"doubleValue": float(n)}
        transforms.append({"fieldPath": field, "increment": value})
    return {
        "update": {"name": _doc_name(path), "fields": fields},
        "updateMask": {"fieldPaths": list(fields)},
        "updateTransforms": transforms,
    }


def _quiet(fn, *args) -> None:
    """Usage records never break or slow a request: run in the background, swallow errors."""
    def run():
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001 - READ_ONLY, network, quota: skip this record
            if "read-only" not in str(exc).lower() and "readonly" not in type(exc).__name__.lower():
                print(f"[usage] record skipped: {str(exc)[:160]}")
    threading.Thread(target=run, daemon=True).start()


# ── site totals (CMS → Costs, measured) ──────────────────────────────────────

def add(**counts: float) -> None:
    """Add to this month's site totals (sent every FLUSH_SECONDS)."""
    global _last_flush
    with _lock:
        for k, v in counts.items():
            if v:
                _pending[k] = _pending.get(k, 0.0) + float(v)
        due = time.time() - _last_flush >= FLUSH_SECONDS and _pending
        if not due:
            return
        batch = {k: (round(v, 3) if k.endswith("Seconds") else round(v)) for k, v in _pending.items()}
        _pending.clear()
        _last_flush = time.time()
    _quiet(_flush, month_key(), batch)


def _flush(month: str, batch: dict) -> None:
    _commit([_increments(f"usage/{month}", batch, {"month": month, "updatedAt": int(time.time() * 1000)})])


def flush_now() -> None:
    """Send what is pending (tests, shutdown)."""
    global _last_flush
    with _lock:
        batch = dict(_pending)
        _pending.clear()
        _last_flush = time.time()
    if batch:
        _flush(month_key(), batch)


# ── per account (CMS → Accounts) ─────────────────────────────────────────────

def record(uid: str | None, event: str, n: int = 1, **site: float) -> None:
    """One account event (chat / report / pdf / savedArea), plus the site totals for it."""
    add(**{(event + "s" if not event.endswith("s") else event): n}, **site)
    if not uid or event not in EVENTS:
        return
    month = month_key()
    now = int(time.time() * 1000)
    _quiet(_commit, [_increments(f"activity/{uid}", {f"counts.{event}": n, f"months.`{month}`.{event}": n},
                                 {"lastActiveAt": now, "uid": uid})])


def active_seen(uid: str | None) -> None:
    """A signed-in member opened the map (at most one write per account per hour per instance)."""
    if not uid:
        return
    now = time.time()
    with _lock:
        if now - _seen.get(uid, 0) < 3600:
            return
        _seen[uid] = now
        if len(_seen) > 20000:
            _seen.clear()
    month = month_key()
    _quiet(_commit, [_increments(f"activity/{uid}", {f"months.`{month}`.visits": 1, "counts.visits": 1},
                                 {"lastActiveAt": int(now * 1000), "uid": uid})])


_seen: dict[str, float] = {}


# ── reading (CMS) ────────────────────────────────────────────────────────────

def _list_all(path: str) -> list[dict]:
    """Every document of a collection (follows Firestore's pages)."""
    out, token = [], ""
    while True:
        url = fd.FIRESTORE_API.format(p=fd.PROJECT, path=path) + "?pageSize=300" + (f"&pageToken={token}" if token else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {fd.token()}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            page = json.loads(r.read().decode("utf-8"))
        for d in page.get("documents", []):
            doc = {k: fd._fs_decode(v) for k, v in (d.get("fields") or {}).items()}
            doc["_id"] = (d.get("name") or "").rsplit("/", 1)[-1]
            out.append(doc)
        token = page.get("nextPageToken") or ""
        if not token:
            return out


def activity_by_uid() -> dict[str, dict]:
    try:
        return {d["_id"]: d for d in _list_all("activity")}
    except Exception as exc:  # noqa: BLE001 - no activity yet
        print(f"[usage] activity list failed: {str(exc)[:160]}")
        return {}


def months(last: int = 6) -> list[dict]:
    """The site totals of the last `last` months, oldest first."""
    try:
        docs = {d["_id"]: d for d in _list_all("usage")}
    except Exception as exc:  # noqa: BLE001
        print(f"[usage] usage list failed: {str(exc)[:160]}")
        docs = {}
    now = datetime.now(timezone.utc)
    keys = []
    y, m = now.year, now.month
    for _ in range(last):
        keys.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return [{"month": k, **{f: v for f, v in docs.get(k, {}).items() if f != "_id"}} for k in reversed(keys)]
