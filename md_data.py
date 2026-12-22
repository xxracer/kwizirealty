"""md_data.py — MotherDuck data layer (replaces Firebase Data Connect SQL).

Drop-in for the pieces of `firebase_data` the app uses for SQL:
    sql_literal(value) -> str
    sql_rows(sql, use_cache=True) -> list[dict]
    sql_exec(sql) -> int

Firestore / Storage stay in `firebase_data` (CMS files + GeoJSON). Only the
analytical table `properties` lives in MotherDuck.
"""
import datetime as _dt
import decimal
import os
import re
import tempfile
import threading
import time

# Vercel has no HOME. DuckDB reads HOME when the module / MotherDuck extension
# loads, so it MUST be set BEFORE `import duckdb`.
_HOME = (
    os.environ.get("HOME")
    or os.environ.get("USERPROFILE")
    or tempfile.gettempdir()
    or "/tmp"
)
if not os.path.isdir(_HOME):
    _HOME = "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()
os.environ["HOME"] = _HOME

import duckdb

_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env.local")
_env_cache: dict[str, str] = {}
_local = threading.local()
_conn_lock = threading.Lock()

_CACHE: dict[str, tuple[float, list]] = {}
_CACHE_TTL = 120.0
_CACHE_MAX = 48

# ── data version marker ──────────────────────────────────────────────────────
# monthly_update.py writes a one-row `data_version` table as the last step of
# every run. Reading that row is nearly free, so we check it at most once per
# VERSION_CHECK_EVERY seconds (only while requests arrive) and, when it
# changes, drop every cached result at once. While the marker is readable,
# caches can live for LONG_TTL; without it we fall back to the short TTLs.
VERSION_CHECK_EVERY = 60.0
LONG_TTL = 12 * 3600.0          # safety cap even when the marker is present
_version = {"value": None, "checked": 0.0, "ok": False}
_version_lock = threading.Lock()
_on_change: list = []


def on_data_version_change(callback) -> None:
    """Register a function to call (no args) when the data version changes."""
    _on_change.append(callback)


def data_version() -> str | None:
    """The shared data's current version (None if the marker isn't readable)."""
    now = time.time()
    if now - _version["checked"] < VERSION_CHECK_EVERY:
        return _version["value"]
    # One thread checks; the others keep using the last known version.
    if not _version_lock.acquire(blocking=False):
        return _version["value"]
    try:
        if now - _version["checked"] < VERSION_CHECK_EVERY:
            return _version["value"]
        try:
            row = _connection().execute(
                "SELECT version FROM data_version ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            new = str(row[0]) if row and row[0] else None
            # An empty table means a write is in progress: keep the old value.
            if new is None and _version["ok"]:
                new = _version["value"]
            ok = new is not None
        except Exception:  # noqa: BLE001 - table missing / DB unreachable
            new, ok = _version["value"], False
        old = _version["value"]
        _version.update(value=new, checked=now, ok=ok)
        if new is not None and old is not None and new != old:
            print(f"[md_data] data version {old} -> {new}: dropping caches")
            _CACHE.clear()
            for cb in list(_on_change):
                try:
                    cb()
                except Exception as exc:  # noqa: BLE001
                    print(f"[md_data] cache reset callback failed: {exc}")
        return new
    finally:
        _version_lock.release()


def cache_ttl(short: float) -> float:
    """LONG_TTL while the version marker is readable, otherwise `short`."""
    data_version()
    return LONG_TTL if _version["ok"] else short


def version_status() -> dict:
    return {
        "dataVersion": _version["value"],
        "markerReadable": _version["ok"],
        "checkedAt": int(_version["checked"]),
        "checkEverySeconds": int(VERSION_CHECK_EVERY),
    }


def _env(name: str, default: str | None = None) -> str:
    if name in _env_cache:
        return _env_cache[name]
    value = os.environ.get(name)
    if value is None and os.path.exists(_ENV_FILE):
        try:
            with open(_ENV_FILE, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip().startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() == name:
                        value = v.strip().strip('"').strip("'")
                        break
        except OSError:
            pass
    _env_cache[name] = value if value is not None else (default or "")
    return _env_cache[name]


def _connection():
    """One DuckDB connection PER THREAD (DuckDB connections are not thread-safe;
    the report runs its six queries in a thread pool)."""
    con = getattr(_local, "con", None)
    if con is not None:
        return con
    with _conn_lock:
        token = _env("MOTHERDUCK_TOKEN")
        db = _env("MOTHERDUCK_DATABASE") or "real_stat"
        if not token:
            raise RuntimeError(
                "MotherDuck is not configured: set MOTHERDUCK_TOKEN and MOTHERDUCK_DATABASE."
            )
        # Vercel (and some containers) have no HOME. DuckDB reads the HOME
        # environment variable directly when it loads the MotherDuck extension,
        # so set it BEFORE connecting (the connect(config=...) is not enough).
        import tempfile

        home = (
            os.environ.get("HOME")
            or os.environ.get("USERPROFILE")
            or tempfile.gettempdir()
            or "/tmp"
        )
        if not os.path.isdir(home):
            home = "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()
        os.environ["HOME"] = home
        os.environ.setdefault("XDG_CACHE_HOME", os.path.join(home, ".cache"))
        ext_dir = os.path.join(home, ".duckdb", "extensions")
        try:
            os.makedirs(ext_dir, exist_ok=True)
        except OSError:
            home = tempfile.gettempdir() or "/tmp"
            os.environ["HOME"] = home
            ext_dir = os.path.join(home, ".duckdb", "extensions")
            os.makedirs(ext_dir, exist_ok=True)
        cfg = {
            "home_directory": home,
            "extension_directory": ext_dir,
            "temp_directory": tempfile.gettempdir() or "/tmp",
        }
        conn_str = f"md:{db}?motherduck_token={token}"
        try:
            con = duckdb.connect(conn_str, config=cfg)
        except Exception as exc:  # noqa: BLE001 - retry once with HOME fixed
            if "home directory" in str(exc).lower():
                os.environ["HOME"] = home
                con = duckdb.connect(conn_str, config=cfg)
            else:
                raise
        import readonly

        con = readonly.wrap_connection(con)
        _local.con = con
    return con


def sql_literal(value) -> str:
    """A value rendered as a SQL literal (safe for the embedded statement)."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def _norm(value):
    """JSON-friendly scalar (DuckDB returns Decimal/date/datetime objects)."""
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return value.total_seconds()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return value


def sql_rows(sql: str, use_cache: bool = True) -> list[dict]:
    sql = " ".join(sql.split())
    now = time.time()
    if use_cache:
        ttl = cache_ttl(_CACHE_TTL)
        hit = _CACHE.get(sql)
        if hit and (now - hit[0]) < ttl:
            return hit[1]
    con = _connection()
    cur = con.execute(sql)
    cols = [d[0] for d in (cur.description or [])]
    rows = [dict(zip(cols, (_norm(v) for v in r))) for r in cur.fetchall()]
    if use_cache:
        if len(_CACHE) > _CACHE_MAX:
            _CACHE.clear()
        _CACHE[sql] = (now, rows)
    return rows


def sql_exec(sql: str) -> int:
    """Run a non-SELECT statement. DuckDB exposes rowcount for writes."""
    con = _connection()
    cur = con.execute(" ".join(sql.split()))
    try:
        count = cur.rowcount
    except Exception:  # noqa: BLE001
        count = 0
    try:
        _CACHE.clear()
    except Exception:
        pass
    return int(count) if isinstance(count, int) and count > 0 else 0


def invalidate() -> None:
    _CACHE.clear()
