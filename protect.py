"""protect.py — bot protection for the public forms (sign-up, Contact Us).

Three layers, cheapest first:
  1. a honeypot field humans never see (bots fill every input),
  2. a per-IP rate limit (best effort: per server instance),
  3. Cloudflare Turnstile, verified server-side.

Turnstile is on when TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY are set (Vercel
env vars; keys from Cloudflare dashboard → Turnstile). Without them only
layers 1 and 2 apply, and the server says so in its log.
"""

import json
import threading
import time
import urllib.parse
import urllib.request

from fastapi import HTTPException, Request

import firebase_data as fd

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def site_key() -> str:
    return (fd._env("TURNSTILE_SITE_KEY") or "").strip()


def _secret() -> str:
    return (fd._env("TURNSTILE_SECRET_KEY") or "").strip()


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for") or ""
    if fwd:
        return fwd.split(",")[0].strip()
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "") or "unknown"


# ── rate limit ───────────────────────────────────────────────────────────────
_HITS: dict[str, list[float]] = {}
_HITS_LOCK = threading.Lock()


def rate_limit(bucket: str, ip: str, limit: int, window_s: int) -> None:
    key = f"{bucket}:{ip}"
    now = time.time()
    with _HITS_LOCK:
        hits = [t for t in _HITS.get(key, []) if now - t < window_s]
        if len(hits) >= limit:
            raise HTTPException(status_code=429, detail="Too many attempts. Please wait a while and try again.")
        hits.append(now)
        _HITS[key] = hits
        if len(_HITS) > 20000:
            for k in [k for k, v in _HITS.items() if not v or now - v[-1] > 3600]:
                _HITS.pop(k, None)


# ── Turnstile ────────────────────────────────────────────────────────────────
_warned = {"done": False}


def verify_human(token: str | None, ip: str) -> None:
    secret = _secret()
    if not secret:
        if not _warned["done"]:
            _warned["done"] = True
            print("[protect] TURNSTILE_SECRET_KEY not set: bot check is honeypot + rate limit only", flush=True)
        return
    if not token:
        raise HTTPException(status_code=400, detail="Please complete the 'I am human' check.")
    data = urllib.parse.urlencode({"secret": secret, "response": token, "remoteip": ip}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(VERIFY_URL, data=data, method="POST"), timeout=15) as r:
            out = json.loads(r.read().decode())
    except Exception as exc:  # noqa: BLE001 - Cloudflare unreachable: fail closed
        print(f"[protect] Turnstile verify failed: {exc}", flush=True)
        raise HTTPException(status_code=503, detail="The 'I am human' check is unavailable. Try again in a minute.") from None
    if not out.get("success"):
        raise HTTPException(status_code=400, detail="The 'I am human' check failed. Please try again.")


def check_form(request: Request, body: dict, bucket: str, limit: int, window_s: int) -> str:
    """Honeypot → rate limit → Turnstile. Returns the client IP."""
    ip = client_ip(request)
    if str(body.get("website") or "").strip():          # the honeypot
        raise HTTPException(status_code=400, detail="Could not submit the form.")
    rate_limit(bucket, ip, limit, window_s)
    verify_human(body.get("turnstile"), ip)
    return ip
