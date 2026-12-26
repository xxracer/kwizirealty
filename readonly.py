"""readonly.py — a hard read-only switch for local / sandbox runs.

Set READ_ONLY=1 in the environment (NOT in .env.local) and every write path
in the app is refused at two choke points, so an accidental click in /admin
cannot touch production data:

  1. DuckDB / MotherDuck — the connection is wrapped; any statement that is
     not a plain read (SELECT, WITH … SELECT, DESCRIBE, SHOW, …) raises.
  2. HTTP — `urllib.request.urlopen` is wrapped; any POST / PUT / PATCH /
     DELETE raises, except to the hosts that only *read* (OAuth token
     refresh, Gemini chat).

This covers Firestore writes, Storage uploads/deletes, Firebase Auth user
admin, CSV imports, polygon assignment and ads — they all go through one
of those two paths.

Import this module before anything else that does I/O (server.py does).
"""

import os
import re
import urllib.parse
import urllib.request

ENABLED = os.environ.get("READ_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


class ReadOnlyError(RuntimeError):
    pass


# ── HTTP ──────────────────────────────────────────────────────────────────────

# POST is a read for these hosts: they mint tokens or answer a prompt.
_WRITE_ALLOWED_HOSTS = (
    "oauth2.googleapis.com",            # service-account token refresh
    "generativelanguage.googleapis.com",  # Gemini chat (no data written)
    "challenges.cloudflare.com",        # Turnstile bot check (a verdict, nothing written)
)
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

_original_urlopen = urllib.request.urlopen


def _guarded_urlopen(url, data=None, *args, **kwargs):
    if isinstance(url, urllib.request.Request):
        method = url.get_method().upper()
        full = url.full_url
    else:
        method = "POST" if data is not None else "GET"
        full = str(url)
    if method in _WRITE_METHODS:
        host = urllib.parse.urlsplit(full).hostname or ""
        if host not in _WRITE_ALLOWED_HOSTS:
            raise ReadOnlyError(f"READ_ONLY: blocked {method} {host}")
    return _original_urlopen(url, data, *args, **kwargs)


# ── DuckDB ────────────────────────────────────────────────────────────────────

_READ_FIRST = {"SELECT", "WITH", "DESCRIBE", "SHOW", "PRAGMA", "EXPLAIN",
               "SUMMARIZE", "FROM", "VALUES", "TABLE"}
_WRITE_WORD = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|COPY|ATTACH|DETACH|"
    r"MERGE|REPLACE|INSTALL|LOAD|SET|RESET|CHECKPOINT|VACUUM|EXPORT|IMPORT|USE)\b",
    re.I,
)
_STRING_OR_COMMENT = re.compile(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", re.S)


def check_sql(sql: str) -> None:
    """Raise unless the statement is a pure read."""
    body = _STRING_OR_COMMENT.sub(" ", str(sql)).strip().lstrip("(").strip()
    first = (body.split(None, 1) or [""])[0].upper()
    if first not in _READ_FIRST or _WRITE_WORD.search(body):
        raise ReadOnlyError(f"READ_ONLY: blocked SQL: {' '.join(str(sql).split())[:120]}")


class _ReadOnlyConnection:
    """Delegates to a DuckDB connection, refusing anything but reads."""

    def __init__(self, con):
        self._con = con

    def execute(self, sql, *args, **kwargs):
        check_sql(sql)
        return self._con.execute(sql, *args, **kwargs)

    def sql(self, sql, *args, **kwargs):
        check_sql(sql)
        return self._con.sql(sql, *args, **kwargs)

    def executemany(self, *args, **kwargs):
        raise ReadOnlyError("READ_ONLY: blocked executemany")

    def __getattr__(self, name):
        return getattr(self._con, name)


def wrap_connection(con):
    return _ReadOnlyConnection(con) if ENABLED else con


# ── install ───────────────────────────────────────────────────────────────────

if ENABLED:
    urllib.request.urlopen = _guarded_urlopen
    print("[readonly] READ_ONLY=1 — all database and HTTP writes are blocked")
