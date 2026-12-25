"""
ads.py — Sponsored local professionals (Firestore `ads`; picture in MotherDuck
`ad_media`, or Storage as a fallback).

A campaign is a professional serving Houston areas — a lender, an insurance
agent, a real estate agent — shown in the "Local professionals" strip of an
area report when the selected areas include one of its ZIP codes (or anywhere
when it lists none). Several campaigns for the same area rotate.

Model:
  { title (business / professional name), category, headline, contactName,
    phone, email, website, zips: ["77005", ...] ([] = all of Houston),
    mediaUrl, mediaPath, mediaType, imageFit: cover (photo) | contain (logo),
    beneficiaryName (internal: billed to),
    showAlways: also shown above the map when no area is selected,
    theme: banner background colour (THEMES; "auto" = by category),
    status: active|inactive, endDate: YYYY-MM-DD or "" (last day shown), createdAt }
A campaign is live while it is active, has a picture and its end date
(Houston time) has not passed.
"""

import io
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

import firebase_data as fd
from admin import _set_download_token, _storage_bucket, _upload_object

CATEGORIES = {
    "lender": "Mortgage lender",
    "insurance": "Insurance",
    "agent": "Real estate agent",
    "other": "Home services",
}
CATEGORY_ORDER = list(CATEGORIES)
# Banner background colours ("auto" = by category); the palette lives in static/sponsor.css.
THEMES = ("auto", "blue", "emerald", "amber", "plum", "crimson", "teal", "slate")
PHONE_RE = re.compile(r"^[+]?[\d\s().-]{7,}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ZIP_RE = re.compile(r"\b\d{5}\b")
MAX_TITLE, MAX_HEADLINE = 80, 140
# Pictures are stored small: the card shows them at most ~96 px (x2 for sharp
# screens), so 640 px on the long side is plenty.
IMAGE_MAX_SIDE = 640
IMAGE_MAX_PIXELS = 60_000_000          # refuse decompression bombs
PUBLIC_FIELDS = ("id", "title", "category", "categoryLabel", "headline", "contactName", "phone",
                 "email", "website", "zips", "mediaUrl", "imageFit", "theme")


def _today() -> str:
    """Today's date in Houston, YYYY-MM-DD (campaign end dates are local)."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
    except Exception:  # noqa: BLE001 - no tz database: UTC-6
        return (datetime.now(timezone.utc) - timedelta(hours=6)).date().isoformat()


def normalize_url(value: str) -> str:
    """A link the browser can follow: bare domains get https://."""
    v = (value or "").strip()
    if not v or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", v):
        return v
    return "https://" + v.lstrip("/")


def _website(value: str) -> str:
    v = normalize_url(value)
    if v and not re.match(r"^https?://[^\s/]+\.[^\s]+$", v, re.I):
        raise HTTPException(status_code=400, detail="The website must be a web address, e.g. www.example.com")
    return v


def _end_date(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    try:
        return datetime.strptime(v, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="End date must be YYYY-MM-DD") from None


def known_zips() -> list[str]:
    """ZIP codes on the map (the zip boundary), for validation and the CMS picker."""
    try:
        import engine

        return sorted({k for k in engine.poly_index("zipcodes")["keys"] if ZIP_RE.fullmatch(k or "")})
    except Exception:  # noqa: BLE001 - boundary not loadable: accept any 5-digit ZIP
        return []


def parse_zips(value) -> list[str]:
    """ZIPs from a list or free text ("77005, 77025 77030"); unknown ones are an error."""
    raw = value if isinstance(value, list) else ZIP_RE.findall(str(value or ""))
    zips = sorted({str(z).strip() for z in raw if ZIP_RE.fullmatch(str(z).strip())})
    known = set(known_zips())
    unknown = [z for z in zips if known and z not in known]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Not a ZIP code on the map: {', '.join(unknown[:8])}")
    return zips


def _shape(doc: dict, today: str) -> dict:
    """The campaign as the CMS sees it: its id, usable links, whether it is live."""
    ad = dict(doc)
    ad["id"] = ad.get("_id") or ad.get("id") or ""
    ad["category"] = ad.get("category") if ad.get("category") in CATEGORIES else "other"
    ad["categoryLabel"] = CATEGORIES[ad["category"]]
    # Older campaigns kept their link in targetUrl (a phone or a web address).
    legacy = str(ad.get("targetUrl") or "").strip()
    if legacy and not ad.get("website") and not ad.get("phone"):
        if PHONE_RE.match(legacy):
            ad["phone"] = legacy
        else:
            ad["website"] = normalize_url(legacy)
    ad["website"] = normalize_url(ad.get("website") or "")
    for k in ("headline", "contactName", "phone", "email", "beneficiaryName"):
        ad[k] = str(ad.get(k) or "")
    ad["imageFit"] = "contain" if ad.get("imageFit") == "contain" else "cover"
    ad["showAlways"] = bool(ad.get("showAlways"))
    ad["theme"] = ad.get("theme") if ad.get("theme") in THEMES else "auto"
    ad["zips"] = sorted({str(z) for z in (ad.get("zips") or []) if ZIP_RE.fullmatch(str(z))})
    ad["status"] = ad.get("status") or "active"
    ad["endDate"] = ad.get("endDate") or ""
    ad["broken"] = not ad.get("mediaUrl") or ad.get("mediaType") == "video"
    ad["expired"] = bool(ad["endDate"]) and ad["endDate"] < today
    ad["live"] = ad["status"] == "active" and not ad["expired"] and not ad["broken"]
    return ad


def list_ads(active_only: bool = False) -> list[dict]:
    """All campaigns (CMS) or only live ones. The map list never raises."""
    try:
        docs = fd._fs_list("ads")
    except Exception:  # noqa: BLE001
        if active_only:
            return []
        raise
    today = _today()
    ads = [_shape(d, today) for d in docs]
    if active_only:
        ads = [a for a in ads if a["live"]]
    ads.sort(key=lambda a: -(float(a.get("createdAt") or 0)))
    return ads


def ads_for_zips(zips: list[str], selected: bool = True) -> list[dict]:
    """Live campaigns to show above the map.

    With a selection: the ones serving one of its ZIPs, then the Houston-wide
    ones (no ZIPs). Without a selection: only campaigns set to "show even when
    no area is selected". Only public fields leave the server."""
    want = set(zips or [])
    out = []
    for ad in list_ads(active_only=True):
        if not selected:
            if not ad["showAlways"]:
                continue
        elif ad["zips"] and not (want & set(ad["zips"])):
            continue
        pub = {k: ad.get(k) for k in PUBLIC_FIELDS}
        pub["match"] = "area" if ad["zips"] else "houston"
        pub["servesSelected"] = sorted(want & set(ad["zips"]))
        out.append(pub)
    out.sort(key=lambda a: (a["match"] != "area", CATEGORY_ORDER.index(a["category"])))   # area sponsors first
    return out


def _require(ad_id: str) -> None:
    if not ad_id or ad_id in ("undefined", "null"):
        raise HTTPException(status_code=400, detail="Missing campaign id")


# ── pictures ──────────────────────────────────────────────────────────────────

def process_image(content: bytes) -> tuple[bytes, str]:
    """Any picture Pillow reads (JPEG, PNG, TIFF, WebP, GIF, BMP, ...) → a small
    WebP: upright (EXIF), at most IMAGE_MAX_SIDE px on the long side."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    Image.MAX_IMAGE_PIXELS = IMAGE_MAX_PIXELS
    try:
        img = Image.open(io.BytesIO(content))
        img.seek(0)                                   # first frame of a GIF / multi-page TIFF
        img = ImageOps.exif_transpose(img)
        img.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError):
        raise HTTPException(
            status_code=400,
            detail="That file is not a picture this site can read. Use JPEG, PNG, TIFF, WebP, GIF or BMP.",
        ) from None
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() or img.mode == "P" else "RGB")
    img.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "WEBP", quality=84, method=5)
    return out.getvalue(), "image/webp"


def _store_media(content: bytes, key: str) -> dict:
    """Save the (already processed) picture under ``key``; returns the record's media fields.
    Each upload gets its own key, so a replaced picture is never served from a
    browser's cache of the old one."""
    object_path = ""
    ctype = "image/webp"
    # PRIMARY: the media lives in MotherDuck (Firebase Storage can be down/402).
    try:
        import md_data

        con = md_data._connection()
        con.execute(
            "CREATE TABLE IF NOT EXISTS ad_media ("
            "ad_id VARCHAR PRIMARY KEY, content_type VARCHAR, data BLOB, created_at TIMESTAMP)"
        )
        con.execute(
            "INSERT OR REPLACE INTO ad_media (ad_id, content_type, data, created_at) "
            "VALUES (?, ?, ?, now())",
            [key, ctype, content],
        )
        media_url = f"/api/ad-media/{key}"
    except Exception:  # noqa: BLE001 - fall back to Storage
        object_path = f"ads/{int(time.time())}-{uuid.uuid4().hex[:8]}.webp"
        _upload_object(object_path, content, ctype)
        media_url = _set_download_token(object_path)
    return {"mediaUrl": media_url, "mediaPath": object_path, "mediaType": "image"}


def _remove_media(ad: dict) -> None:
    """Best-effort removal of a campaign's stored picture (MotherDuck row and/or Storage object)."""
    url = str(ad.get("mediaUrl") or "")
    key = url.rsplit("/", 1)[-1] if url.startswith("/api/ad-media/") else ""
    if key:
        try:
            import md_data

            md_data._connection().execute("DELETE FROM ad_media WHERE ad_id = ?", [key])
        except Exception:  # noqa: BLE001
            pass
    path = ad.get("mediaPath")
    if path:
        bucket = _storage_bucket()
        obj = (
            "https://storage.googleapis.com/storage/v1/b/"
            + urllib.parse.quote(bucket, safe="")
            + "/o/"
            + urllib.parse.quote(path, safe="")
        )
        try:
            req = urllib.request.Request(
                obj, headers={"Authorization": f"Bearer {fd.token()}"}, method="DELETE"
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                r.read()
        except Exception:  # noqa: BLE001
            pass


# ── create / edit / status / delete ──────────────────────────────────────────

def _find(ad_id: str) -> dict:
    _require(ad_id)
    ad = next((a for a in list_ads() if a["id"] == ad_id), None)
    if ad is None:
        raise HTTPException(status_code=404, detail="Campaign not found (it may have been deleted)")
    return ad


def _patch(ad_id: str, fields: dict) -> None:
    try:
        fd.fs_write("ads", ad_id, fields, merge=True, must_exist=True)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 400):
            raise HTTPException(status_code=404, detail="Campaign not found (it may have been deleted)") from None
        raise


def _details(form: dict) -> dict:
    """Validated campaign details from the CMS form."""
    title = str(form.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Enter the business or professional's name")
    if len(title) > MAX_TITLE:
        raise HTTPException(status_code=400, detail=f"The name is longer than {MAX_TITLE} characters")
    category = str(form.get("category") or "")
    if category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Choose a category")
    headline = " ".join(str(form.get("headline") or "").split())
    if len(headline) > MAX_HEADLINE:
        raise HTTPException(status_code=400, detail=f"The headline is longer than {MAX_HEADLINE} characters")
    phone = str(form.get("phone") or "").strip()
    if phone and not PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="The phone number is not valid")
    email = str(form.get("email") or "").strip()
    if email and not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="The email address is not valid")
    website = _website(str(form.get("website") or ""))
    if not (phone or email or website):
        raise HTTPException(status_code=400, detail="Add at least one way to reach them: website, phone or email")
    return {
        "title": title,
        "category": category,
        "headline": headline,
        "contactName": str(form.get("contactName") or "").strip()[:80],
        "phone": phone,
        "email": email,
        "website": website,
        "targetUrl": "",
        "zips": parse_zips(form.get("zips")),
        "beneficiaryName": str(form.get("beneficiaryName") or "").strip()[:120],
        "imageFit": "contain" if form.get("imageFit") == "contain" else "cover",
        "showAlways": str(form.get("showAlways") or "").lower() in ("1", "true", "on", "yes"),
        "theme": str(form.get("theme") or "auto") if str(form.get("theme") or "auto") in THEMES else "auto",
        "endDate": _end_date(str(form.get("endDate") or "")),
    }


def create_ad(form: dict, content: bytes | None) -> dict:
    fields = _details(form)
    if not content:
        raise HTTPException(status_code=400, detail="Add a photo or logo")
    picture, _ = process_image(content)
    ad_id = f"ad-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    record = {
        **fields,
        **_store_media(picture, ad_id),
        "status": "active",
        "createdAt": int(time.time() * 1000),
    }
    doc_id = fd.fs_write("ads", ad_id, record)
    return _shape({"_id": doc_id, **record}, _today())


def edit_ad(ad_id: str, form: dict, content: bytes | None = None) -> dict:
    """Edit a campaign; with ``content`` its picture is replaced (the new one is
    saved first, the old one removed only after the record points to it).
    Status and creation date are kept."""
    ad = _find(ad_id)
    fields = _details(form)
    if content:
        picture, _ = process_image(content)
        fields.update(_store_media(picture, f"{ad_id}-{int(time.time())}"))
    elif ad.get("mediaType") == "video" or not ad.get("mediaUrl"):
        raise HTTPException(status_code=400, detail="Add a photo or logo")
    _patch(ad_id, fields)
    if content:
        _remove_media(ad)
    return _shape({**ad, **fields, "_id": ad_id}, _today())


def update_ad(ad_id: str, *, status: str | None = None, end_date: str | None = None) -> None:
    """Quick changes from a campaign card. A wrong id is an error (404), never a new record."""
    _require(ad_id)
    fields: dict = {}
    if status is not None:
        if status not in ("active", "inactive"):
            raise HTTPException(status_code=400, detail="status must be active or inactive")
        fields["status"] = status
    if end_date is not None:
        fields["endDate"] = _end_date(end_date)
    if fields:
        _patch(ad_id, fields)


def delete_ad(ad_id: str) -> None:
    """Remove the campaign record (it leaves the site at once) and its picture."""
    ad = _find(ad_id)
    fd.fs_delete("ads", ad_id)
    _remove_media(ad)
