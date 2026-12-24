"""
ads.py — Ad campaigns (Firestore `ads`; media in MotherDuck `ad_media`, or Storage).

Model:
  { title, mediaUrl, mediaType: image|video, targetUrl, beneficiaryName,
    placement: corner|top|bottom|right, status: active|inactive,
    endDate: YYYY-MM-DD or "" (last day shown), createdAt }
A campaign is on the map while it is active, has media and its end date
(Houston time) has not passed.
"""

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

PLACEMENTS = {
    "corner": "Left of the map (side column)",
    "top": "Above the map (thin banner)",
    "bottom": "Below the map (thin banner)",
    "right": "Right of the map (side column)",
}
PHONE_RE = re.compile(r"^[+]?[\d\s().-]{7,}$")
RECOMMENDED = {
    "corner": (160, 600),
    "top": (1024, 80),
    "bottom": (1024, 80),
    "right": (160, 600),
}


def _today() -> str:
    """Today's date in Houston, YYYY-MM-DD (campaign end dates are local)."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
    except Exception:  # noqa: BLE001 - no tz database: UTC-6
        return (datetime.now(timezone.utc) - timedelta(hours=6)).date().isoformat()


def normalize_url(value: str) -> str:
    """A link the browser can follow: phone numbers stay as they are (the map
    turns them into SMS links), bare domains get https://."""
    v = (value or "").strip()
    if not v or PHONE_RE.match(v) or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", v):
        return v
    return "https://" + v.lstrip("/")


def _end_date(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    try:
        return datetime.strptime(v, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="End date must be YYYY-MM-DD") from None


def _shape(doc: dict, today: str) -> dict:
    """The campaign as the CMS and the map see it: its id, a usable link and
    whether it is live right now."""
    ad = dict(doc)
    ad["id"] = ad.get("_id") or ad.get("id") or ""
    ad["targetUrl"] = normalize_url(ad.get("targetUrl") or "")
    ad["status"] = ad.get("status") or "active"
    ad["endDate"] = ad.get("endDate") or ""
    ad["broken"] = not ad.get("mediaUrl")             # e.g. a stray record without media
    ad["expired"] = bool(ad["endDate"]) and ad["endDate"] < today
    ad["live"] = ad["status"] == "active" and not ad["expired"] and not ad["broken"]
    return ad


def list_ads(active_only: bool = False) -> list[dict]:
    """All campaigns (CMS) or only the ones to show on the map now. The map
    list raises on a Firestore error so a failure is never cached as "no ads"."""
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


def _require(ad_id: str) -> None:
    if not ad_id or ad_id in ("undefined", "null"):
        raise HTTPException(status_code=400, detail="Missing campaign id")


def create_ad(title: str, target_url: str, placement: str, content: bytes,
              filename: str, content_type: str, beneficiary: str = "",
              end_date: str = "") -> dict:
    if not title.strip():
        raise HTTPException(status_code=400, detail="The campaign needs a title")
    if placement not in PLACEMENTS:
        raise HTTPException(status_code=400, detail="Unknown placement")
    if not content:
        raise HTTPException(status_code=400, detail="The campaign needs an image or video")
    end_date = _end_date(end_date)

    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "bin").lower()[:8]
    media_type = "video" if content_type.startswith("video/") else "image"
    ad_id = f"ad-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    object_path = ""
    media_url = ""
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
            [ad_id, content_type or "application/octet-stream", content],
        )
        media_url = f"/api/ad-media/{ad_id}"
    except Exception:  # noqa: BLE001 - fall back to Storage
        object_path = f"ads/{int(time.time())}-{uuid.uuid4().hex[:8]}.{ext}"
        _upload_object(object_path, content, content_type or "application/octet-stream")
        media_url = _set_download_token(object_path)

    record = {
        "title": title.strip(),
        "mediaUrl": media_url,
        "mediaPath": object_path,
        "mediaType": media_type,
        "targetUrl": normalize_url(target_url),
        "beneficiaryName": beneficiary.strip(),
        "placement": placement,
        "status": "active",
        "endDate": end_date,
        "createdAt": int(time.time() * 1000),
    }
    doc_id = fd.fs_write("ads", ad_id, record)
    return _shape({"_id": doc_id, **record}, _today())


def update_ad(ad_id: str, *, status: str | None = None, placement: str | None = None,
              end_date: str | None = None) -> None:
    """Change an existing campaign. A wrong id is an error (404), never a new record."""
    _require(ad_id)
    fields: dict = {}
    if status is not None:
        if status not in ("active", "inactive"):
            raise HTTPException(status_code=400, detail="status must be active or inactive")
        fields["status"] = status
    if placement is not None:
        if placement not in PLACEMENTS:
            raise HTTPException(status_code=400, detail="Unknown placement")
        fields["placement"] = placement
    if end_date is not None:
        fields["endDate"] = _end_date(end_date)
    if not fields:
        return
    try:
        fd.fs_write("ads", ad_id, fields, merge=True, must_exist=True)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 400):
            raise HTTPException(status_code=404, detail="Campaign not found (it may have been deleted)") from None
        raise


def set_status(ad_id: str, status: str) -> None:
    update_ad(ad_id, status=status)


def set_placement(ad_id: str, placement: str) -> None:
    update_ad(ad_id, placement=placement)


def delete_ad(ad_id: str) -> None:
    """Remove the campaign record (it leaves the map at once) and its media."""
    _require(ad_id)
    ad = next((a for a in list_ads() if a["id"] == ad_id), None)
    if ad is None:
        raise HTTPException(status_code=404, detail="Campaign not found (it may have been deleted)")
    fd.fs_delete("ads", ad_id)
    try:
        import md_data

        md_data._connection().execute("DELETE FROM ad_media WHERE ad_id = ?", [ad_id])
    except Exception:  # noqa: BLE001
        pass
    path = (ad or {}).get("mediaPath")
    if path:
        bucket = _storage_bucket()
        url = (
            "https://storage.googleapis.com/storage/v1/b/"
            + urllib.parse.quote(bucket, safe="")
            + "/o/"
            + urllib.parse.quote(path, safe="")
        )
        try:
            req = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {fd.token()}"}, method="DELETE"
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                r.read()
        except Exception:  # noqa: BLE001
            pass
