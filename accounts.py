"""
accounts.py — System Users, company seats and the plan model.

Plans (owner model):
  free        not signed in — may open the map and look at it, but not filter
  basic       individual user
  premium     individual user with the full feature set
  enterprise  a company account: inherits to every colleague in `employees`
              and may add/remove colleagues

Firestore:
  users/{uid}      { name, email, role, subscription{plan,status}, createdAt }
  companies/{id}   { name, ownerEmail, employees[], subscription{plan,status}, createdAt }
"""

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime

from fastapi import HTTPException

import firebase_data as fd

PLANS = ["Basic", "Premium", "Enterprise"]
STATUSES = ["active", "trial", "expired"]


def _normalize_plan(plan) -> str:
    p = str(plan or "").strip().lower()
    if p in ("enterprise", "empresarial"):
        return "enterprise"
    if p in ("premium", "pro", "profesional"):
        return "premium"
    if p in ("basic", "básico", "basico"):
        return "basic"
    return "free"


# ── Firebase Auth (Identity Toolkit admin API) ──────────────────────────────

def _identity(path: str, payload: dict) -> dict:
    url = (
        f"https://identitytoolkit.googleapis.com/v1/projects/{fd.PROJECT}/"
        + path
    )
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {fd.token()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            msg = json.loads(raw).get("error", {}).get("message", raw)
        except Exception:  # noqa: BLE001
            msg = raw
        raise HTTPException(status_code=400, detail=msg[:300]) from None


def create_auth_user(email: str, password: str, name: str, verified: bool = True) -> str:
    out = _identity("accounts", {
        "email": email,
        "password": password,
        "displayName": name,
        "emailVerified": verified,
    })
    return out["localId"]


def delete_auth_user(uid: str) -> None:
    _identity("accounts:delete", {"localId": uid})


def auth_users() -> list[dict]:
    """Every Firebase Auth account (sign-in records): email, emailVerified,
    disabled, createdAt, lastLoginAt, lastRefreshAt (ms), providers."""
    out, page = [], ""
    while True:
        url = (f"https://identitytoolkit.googleapis.com/v1/projects/{fd.PROJECT}/accounts:batchGet"
               f"?maxResults=1000" + (f"&nextPageToken={urllib.parse.quote(page)}" if page else ""))
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {fd.token()}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode())
        for u in data.get("users", []):
            refresh = u.get("lastRefreshAt")
            try:
                refresh_ms = int(datetime.fromisoformat(refresh.replace("Z", "+00:00")).timestamp() * 1000) if refresh else None
            except ValueError:
                refresh_ms = None
            out.append({
                "uid": u.get("localId"), "email": (u.get("email") or "").lower(),
                "name": u.get("displayName") or "", "emailVerified": bool(u.get("emailVerified")),
                "disabled": bool(u.get("disabled")),
                "createdAt": int(u["createdAt"]) if u.get("createdAt") else None,
                "lastLoginAt": int(u["lastLoginAt"]) if u.get("lastLoginAt") else None,
                "lastRefreshAt": refresh_ms,
                "providers": [p.get("providerId") for p in u.get("providerUserInfo") or [] if p.get("providerId")] or ["password"],
            })
        page = data.get("nextPageToken") or ""
        if not page:
            return out


# ── suspending accounts (CMS → Accounts) ────────────────────────────────────
# Firebase stops a disabled account from signing in or refreshing its token,
# but an ID token already issued stays valid for up to an hour. So the server
# also keeps its own list (config/blocked: uid -> {disabled, since ms}) and
# refuses those accounts at once; "sign out everywhere" refuses only the
# tokens issued before `since`.

_BLOCKED = {"at": 0.0, "value": {}}
BLOCKED_TTL = 10.0


def _blocked() -> dict:
    now = time.time()
    if now - _BLOCKED["at"] < BLOCKED_TTL:
        return _BLOCKED["value"]
    try:
        doc = fd.fs_get("config", "blocked") or {}
        value = doc.get("uids") if isinstance(doc.get("uids"), dict) else {}
    except Exception:  # noqa: BLE001 - keep the last good list
        value = _BLOCKED["value"]
    _BLOCKED.update(at=now, value=value)
    return value


def _set_blocked(uid: str, entry: dict | None) -> None:
    current = dict(_blocked())
    if entry is None:
        current.pop(uid, None)
    else:
        current[uid] = entry
    fd.fs_write("config", "blocked", {"uids": current}, merge=True)
    _BLOCKED.update(at=time.time(), value=current)


def _refused(claims: dict) -> bool:
    entry = _blocked().get(claims.get("user_id") or claims.get("sub") or "")
    if not entry:
        return False
    if entry.get("disabled"):
        return True
    # Signed out everywhere: tokens issued before then are refused.
    return float(claims.get("iat") or 0) * 1000 < float(entry.get("since") or 0)


def account_action(uid: str, action: str, by: str) -> dict:
    """suspend / restore / signout one account (deleting has its own call)."""
    if not uid:
        raise HTTPException(status_code=400, detail="Which account?")
    target = next((u for u in auth_users() if u["uid"] == uid), None)
    if not target:
        raise HTTPException(status_code=404, detail="No such account")
    if action in ("suspend", "signout") and target["email"] and target["email"] in _admins():
        raise HTTPException(status_code=400, detail="This is an admin. Remove the admin rights first.")
    now = int(time.time() * 1000)
    if action == "suspend":
        _identity("accounts:update", {"localId": uid, "disableUser": True, "validSince": str(now // 1000)})
        _set_blocked(uid, {"disabled": True, "since": now, "by": by})
    elif action == "restore":
        _identity("accounts:update", {"localId": uid, "disableUser": False})
        _set_blocked(uid, None)
    elif action == "signout":
        _identity("accounts:update", {"localId": uid, "validSince": str(now // 1000)})
        _set_blocked(uid, {"disabled": False, "since": now, "by": by})
    else:
        raise HTTPException(status_code=400, detail="Unknown action")
    return {"ok": True, "uid": uid, "action": action}


# ── users ───────────────────────────────────────────────────────────────────

def list_users() -> list[dict]:
    users = fd._fs_list("users")
    users.sort(key=lambda u: -(float(u.get("createdAt") or 0)))
    return users


def find_user_by_email(email: str) -> dict | None:
    email = (email or "").lower()
    for u in list_users():
        if (u.get("email") or "").lower() == email:
            return u
    return None


def create_user(email: str, password: str, name: str, role: str = "user",
                plan: str = "Basic", status: str = "active") -> dict:
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="A valid email is required")
    if len(password or "") < 8:
        raise HTTPException(status_code=400, detail="The password needs at least 8 characters")
    if find_user_by_email(email):
        raise HTTPException(status_code=400, detail="That email already has a profile")

    uid = create_auth_user(email, password, name or email.split("@")[0])
    profile = {
        "name": name or "",
        "email": email,
        "role": "admin" if role == "admin" else "user",
        "subscription": {"plan": plan, "status": status},
        "createdAt": int(time.time() * 1000),
    }
    try:
        fd.fs_write("users", uid, profile)
    except Exception:
        delete_auth_user(uid)  # roll back the orphan account
        raise
    return {"id": uid, **profile}


def update_user(uid: str, patch: dict) -> dict:
    allowed = {}
    if "name" in patch:
        allowed["name"] = str(patch["name"])
    if "role" in patch:
        allowed["role"] = "admin" if patch["role"] == "admin" else "user"
    if "plan" in patch or "status" in patch:
        current = next((u for u in list_users() if u.get("_id") == uid), {})
        sub = dict(current.get("subscription") or {})
        if "plan" in patch:
            sub["plan"] = str(patch["plan"])
        if "status" in patch:
            sub["status"] = str(patch["status"])
        allowed["subscription"] = sub
    if not allowed:
        raise HTTPException(status_code=400, detail="Nothing to update")
    fd.fs_write("users", uid, allowed, merge=True)
    return {"ok": True, "id": uid}


def delete_user(uid: str) -> None:
    try:
        delete_auth_user(uid)
    except Exception:  # noqa: BLE001 - the profile may outlive a missing auth user
        pass
    profile = _profile_for(uid) or {}
    if profile.get("usernameLower"):
        try:
            fd.fs_delete("usernames", profile["usernameLower"])
        except Exception:  # noqa: BLE001
            pass
    try:
        for a in fd._fs_list(_areas_path(uid)):
            fd.fs_delete(_areas_path(uid), a["_id"])
    except Exception:  # noqa: BLE001
        pass
    _delete_activity(uid)
    try:
        _set_blocked(uid, None)
    except Exception:  # noqa: BLE001
        pass
    fd.fs_delete("users", uid)


# ── companies ───────────────────────────────────────────────────────────────

def list_companies() -> list[dict]:
    companies = fd._fs_list("companies")
    companies.sort(key=lambda c: -(float(c.get("createdAt") or 0)))
    return companies


def create_company(name: str, owner_email: str, plan: str = "Enterprise",
                   status: str = "active", employees: list[str] | None = None) -> dict:
    name = (name or "").strip()
    owner_email = (owner_email or "").strip().lower()
    if not name or "@" not in owner_email:
        raise HTTPException(status_code=400, detail="Company name and owner email are required")
    seats = {owner_email}
    for e in employees or []:
        e = str(e).strip().lower()
        if "@" in e:
            seats.add(e)
    record = {
        "name": name,
        "ownerEmail": owner_email,
        "employees": sorted(seats),
        "subscription": {"plan": plan or "Enterprise", "status": status or "active"},
        "createdAt": int(time.time() * 1000),
    }
    doc_id = fd.fs_write("companies", f"company-{int(time.time())}-{uuid.uuid4().hex[:6]}", record)
    return {"id": doc_id, **record}


def add_employee(company_id: str, email: str) -> dict:
    email = (email or "").strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="A valid email is required")
    company = next((c for c in list_companies() if c.get("_id") == company_id), None)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")
    seats = sorted(set((company.get("employees") or []) + [email]))
    fd.fs_write("companies", company_id, {"employees": seats}, merge=True)
    return {"ok": True, "employees": seats}


def remove_employee(company_id: str, email: str) -> dict:
    email = (email or "").strip().lower()
    company = next((c for c in list_companies() if c.get("_id") == company_id), None)
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")
    if email == (company.get("ownerEmail") or "").lower():
        raise HTTPException(status_code=400, detail="The owner cannot be removed")
    seats = [e for e in (company.get("employees") or []) if e.lower() != email]
    fd.fs_write("companies", company_id, {"employees": seats}, merge=True)
    return {"ok": True, "employees": seats}


def update_company_subscription(company_id: str, plan: str, status: str) -> dict:
    fd.fs_write(
        "companies", company_id,
        {"subscription": {"plan": plan, "status": status}},
        merge=True,
    )
    return {"ok": True}


def delete_company(company_id: str) -> None:
    fd.fs_delete("companies", company_id)


# ── plan resolution ─────────────────────────────────────────────────────────

# Admins = the owners in NEXT_PUBLIC_CMS_ALLOWED_EMAILS (Vercel; permanent, so
# the owner can never be locked out) + the ones added in the CMS, stored in
# Firestore cms_config/admins { emails: [...] }.

_EXTRA = {"at": 0.0, "value": None}
ADMINS_TTL = 5.0


def owner_admins() -> set[str]:
    raw = fd._env("NEXT_PUBLIC_CMS_ALLOWED_EMAILS") or ""
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _read_extra_admins() -> list[str]:
    docs = fd._fs_list("cms_config")
    doc = next((d for d in docs if d.get("_id") == "admins"), {}) or {}
    return sorted({str(e).strip().lower() for e in (doc.get("emails") or []) if str(e).strip()})


def extra_admins() -> set[str]:
    """CMS-added admins (cached a few seconds; an unreadable list grants nothing)."""
    now = time.time()
    if _EXTRA["value"] is not None and now - _EXTRA["at"] < ADMINS_TTL:
        return _EXTRA["value"]
    try:
        value = set(_read_extra_admins())
    except Exception:  # noqa: BLE001
        value = set()
    _EXTRA.update({"at": now, "value": value})
    return value


def _admins() -> set[str]:
    return owner_admins() | extra_admins()


def list_admins() -> list[dict]:
    owners = owner_admins()
    rows = [{"email": e, "permanent": True} for e in sorted(owners)]
    rows += [{"email": e, "permanent": False} for e in _read_extra_admins() if e not in owners]
    return rows


def _save_extra_admins(emails: list[str]) -> None:
    fd.fs_write("cms_config", "admins", {"emails": sorted(set(emails))}, merge=True)
    _EXTRA.update({"at": 0.0, "value": None})


def add_admin(email: str) -> list[dict]:
    email = (email or "").strip().lower()
    if "@" not in email or " " in email or len(email) > 254:
        raise HTTPException(status_code=400, detail="A valid email is required")
    if email not in owner_admins():
        _save_extra_admins(_read_extra_admins() + [email])
    return list_admins()


def remove_admin(email: str, by: str) -> list[dict]:
    email = (email or "").strip().lower()
    if email in owner_admins():
        raise HTTPException(status_code=400, detail="Owner admins are set in Vercel and cannot be removed here")
    if email == (by or "").strip().lower():
        raise HTTPException(status_code=400, detail="You cannot remove your own admin access")
    current = _read_extra_admins()
    if email not in current:
        raise HTTPException(status_code=404, detail="Not an admin")
    _save_extra_admins([e for e in current if e != email])
    return list_admins()


# ── the access-control switch (cms_config/auth) ─────────────────────────────

_GATE = {"at": 0.0, "value": None}
GATE_TTL = 5.0


def get_gate() -> dict:
    """The live switch the owner flips from the CMS.

    userManagementEnabled = False (MVP default) → the map is OPEN: everybody
    sees every filter/report for free. True → the plan model applies.
    """
    now = time.time()
    if _GATE["value"] is not None and now - _GATE["at"] < GATE_TTL:
        return _GATE["value"]
    doc = {}
    try:
        docs = fd._fs_list("cms_config")
        doc = next((d for d in docs if d.get("_id") == "auth"), {}) or {}
    except Exception:  # noqa: BLE001
        doc = {}
    value = {
        "userManagementEnabled": bool(doc.get("userManagementEnabled", False)),
        "adminLoginRequired": bool(doc.get("adminLoginRequired", True)),
    }
    _GATE.update({"at": now, "value": value})
    return value


def set_gate(enabled: bool) -> dict:
    fd.fs_write("cms_config", "auth", {"userManagementEnabled": bool(enabled)}, merge=True)
    _GATE.update({"at": 0.0, "value": None})
    return get_gate()


def resolve_account(email: str | None, verified: bool = False,
                    uid: str | None = None, provider: str | None = None) -> dict:
    """The effective account, after the owner's access-control switch.

    `access` is the registration level, independent of the paid plan:
      guest       not signed in — Zip Codes only
      unverified  signed in, email not verified yet — still Zip Codes only
      member      signed in with a verified email — every boundary, saved areas

    With user management OFF (the MVP default) every member gets the full
    map for free; with it ON the plan model decides.
    """
    account = _resolve_profile(email, verified)
    profile = _profile_for(uid) if uid and email else None
    if profile:
        if profile.get("name"):
            account["name"] = profile["name"]
        if not account.get("isAdmin") and not account.get("company"):
            sub = profile.get("subscription") or {}
            status = sub.get("status") or "active"
            plan = _normalize_plan(sub.get("plan") or "Free")
            account["plan"] = "free" if status == "expired" else plan
            account["subscriptionStatus"] = status
            account["role"] = profile.get("role") or "user"
    account.update({
        "uid": uid if email else None,
        "verified": bool(email and verified),
        "access": "guest" if not email else ("member" if verified else "unverified"),
        "username": (profile or {}).get("username"),
        "phone": (profile or {}).get("phone"),
        "profileComplete": bool(profile and profile.get("username") and profile.get("phone")),
        "termsAccepted": bool(profile and profile.get("termsVersion")),
        "provider": provider,
    })
    gate = get_gate()
    account["gateEnabled"] = gate["userManagementEnabled"]
    if not gate["userManagementEnabled"]:
        account["plan"] = "premium"
    return account


def _resolve_profile(email: str | None, verified: bool = False) -> dict:
    """The plan derived from the user / company records."""
    email = (email or "").strip().lower()
    if not email:
        return {"signedIn": False, "email": None, "plan": "free",
                "name": None, "role": "guest", "company": None,
                "subscriptionStatus": None, "isAdmin": False}

    if verified and email in _admins():          # admin only with a verified email
        return {"signedIn": True, "email": email, "plan": "enterprise",
                "name": email.split("@")[0], "role": "admin", "company": None,
                "subscriptionStatus": "active", "isAdmin": True}

    for company in list_companies():
        employees = [str(e).lower() for e in (company.get("employees") or [])]
        if email in employees:
            sub = company.get("subscription") or {}
            status = sub.get("status") or "active"
            plan = _normalize_plan(sub.get("plan") or "Enterprise")
            if status == "expired":
                plan = "free"
            return {"signedIn": True, "email": email, "plan": plan,
                    "name": email.split("@")[0], "role": "user",
                    "company": {"id": company.get("_id"), "name": company.get("name")},
                    "subscriptionStatus": status, "isAdmin": False}

    user = find_user_by_email(email)
    if user:
        sub = user.get("subscription") or {}
        status = sub.get("status") or "active"
        plan = _normalize_plan(sub.get("plan") or "Basic")
        if status == "expired":
            plan = "free"
        return {"signedIn": True, "email": email, "plan": plan,
                "name": user.get("name") or email.split("@")[0],
                "role": user.get("role") or "user", "company": None,
                "subscriptionStatus": status, "isAdmin": False}

    # A Google account with no profile yet: no paid access.
    return {"signedIn": True, "email": email, "plan": "free",
            "name": email.split("@")[0], "role": "user", "company": None,
            "subscriptionStatus": None, "isAdmin": False}


def account_for_token(authorization: str | None) -> dict:
    """The effective account behind a Firebase ID token (free if none/invalid)."""
    info = cached_claims(authorization) or {}
    return resolve_account(
        info.get("email"), bool(info.get("email_verified")),
        uid=info.get("user_id") or info.get("sub"),
        provider=(info.get("firebase") or {}).get("sign_in_provider"),
    )


# Verifying a token fetches Google's signing certs, so a page firing a dozen
# map requests with the same token would pay that a dozen times. The verdict
# is kept until the token expires (a bad token: one minute).
_TOKENS: dict[str, tuple[float, dict | None]] = {}
_TOKENS_LOCK = threading.Lock()


def cached_claims(authorization: str | None) -> dict | None:
    """The token's verified claims; None for no token, a bad one, or a
    suspended / signed-out-everywhere account (CMS → Accounts)."""
    claims = _verified_claims(authorization)
    if claims and _refused(claims):
        return None
    return claims


def _verified_claims(authorization: str | None) -> dict | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    key = authorization.split(" ", 1)[1].strip()
    now = time.time()
    hit = _TOKENS.get(key)
    if hit and hit[0] > now:
        return hit[1]
    with _TOKENS_LOCK:
        hit = _TOKENS.get(key)
        if hit and hit[0] > now:
            return hit[1]
        claims = verify_id_token(authorization)
        until = float(claims.get("exp") or now + 300) if claims else now + 60
        if len(_TOKENS) > 5000:
            for k in [k for k, v in _TOKENS.items() if v[0] <= now] or list(_TOKENS)[:1000]:
                _TOKENS.pop(k, None)
        _TOKENS[key] = (until, claims)
        return claims


def member_claims(authorization: str | None) -> dict | None:
    """The token's claims when it belongs to a registered member (a signed-in
    user with a verified email); None for guests and unverified accounts."""
    claims = cached_claims(authorization)
    if claims and claims.get("email") and claims.get("email_verified"):
        return claims
    return None


def require_member(authorization: str | None) -> dict:
    claims = member_claims(authorization)
    if not claims:
        raise HTTPException(status_code=401, detail="Sign in with a verified account to use this feature")
    return claims


def require_signed_in(authorization: str | None) -> dict:
    claims = cached_claims(authorization)
    if not claims or not claims.get("email"):
        raise HTTPException(status_code=401, detail="Sign in first")
    return claims


# ── self-service profiles (sign-up, profile page) ──────────────────────────

USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.]{1,22})[A-Za-z0-9]$")
RESERVED_USERNAMES = {
    "admin", "administrator", "root", "support", "help", "resdogs", "kwizi",
    "system", "staff", "moderator", "owner", "null", "undefined", "me", "account",
}


def _profile_for(uid: str) -> dict | None:
    try:
        return fd.fs_get("users", uid)
    except Exception:  # noqa: BLE001 - an unreadable profile is treated as missing
        return None


def clean_username(raw) -> str:
    name = str(raw or "").strip()
    if not USERNAME_RE.match(name) or ".." in name:
        raise HTTPException(
            status_code=400,
            detail="Usernames are 3-24 characters: letters, numbers, '.' and '_' "
                   "(not at the start or end)",
        )
    if name.lower() in RESERVED_USERNAMES:
        raise HTTPException(status_code=400, detail="That username is reserved")
    return name


def clean_phone(raw) -> str:
    """A US-style or international number, stored as +<digits> (E.164)."""
    text = str(raw or "").strip()
    digits = re.sub(r"\D", "", text)
    if text.startswith("+"):
        if not 8 <= len(digits) <= 15:
            raise HTTPException(status_code=400, detail="Enter a valid phone number")
        return "+" + digits
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise HTTPException(status_code=400, detail="Enter a 10-digit phone number (or +country code)")
    return "+1" + digits


# The Terms and Conditions / Privacy Policy version a user accepted (templates/terms.html).
TERMS_VERSION = "2026-12-27"
PRIVACY_VERSION = "2026-12-31"   # Google Analytics and account activity added
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


def check_password(pw) -> str:
    pw = str(pw or "")
    if len(pw) < 8 or not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        raise HTTPException(status_code=400, detail="The password needs at least 8 characters, with a letter and a number")
    if len(pw) > 128:
        raise HTTPException(status_code=400, detail="The password is too long")
    return pw


def register(data: dict) -> dict:
    """Self sign-up, done on the server so the bot check cannot be skipped.

    Creates the Firebase login (email NOT verified), reserves the username and
    writes the profile. The browser then signs in and sends the verification
    email. Any failure after the login exists removes it again.
    """
    if data.get("acceptTerms") is not True:
        raise HTTPException(status_code=400, detail="Please accept the Terms and Conditions and Privacy Policy")
    name = " ".join(str(data.get("name") or "").split())
    if not 1 <= len(name) <= 80:
        raise HTTPException(status_code=400, detail="Enter your name")
    username = clean_username(data.get("username"))
    phone = clean_phone(data.get("phone"))
    email = str(data.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 254:
        raise HTTPException(status_code=400, detail="Enter a valid email address")
    password = check_password(data.get("password"))
    if not username_available(username):
        raise HTTPException(status_code=409, detail="That username is taken")

    try:
        uid = create_auth_user(email, password, name, verified=False)
    except HTTPException as exc:
        if "EMAIL_EXISTS" in str(exc.detail):
            raise HTTPException(status_code=409, detail="An account with this email already exists. Sign in instead, or reset your password.") from None
        if "WEAK_PASSWORD" in str(exc.detail):
            raise HTTPException(status_code=400, detail="Choose a stronger password") from None
        raise
    try:
        if not fd.fs_create("usernames", username.lower(), {"uid": uid, "createdAt": int(time.time() * 1000)}):
            raise HTTPException(status_code=409, detail="That username is taken")
        now = int(time.time() * 1000)
        fd.fs_write("users", uid, {
            "name": name, "username": username, "usernameLower": username.lower(),
            "phone": phone, "email": email, "role": "user",
            "subscription": {"plan": "Free", "status": "active"},
            "createdAt": now, "source": "signup",
            "termsVersion": TERMS_VERSION, "termsAcceptedAt": now,
        })
    except Exception:
        try:
            delete_auth_user(uid)
        except Exception:  # noqa: BLE001
            pass
        raise
    return {"ok": True, "uid": uid}


def username_available(raw, uid: str | None = None) -> bool:
    name = clean_username(raw)
    doc = fd.fs_get("usernames", name.lower())
    return doc is None or (uid is not None and doc.get("uid") == uid)


def save_profile(claims: dict, data: dict) -> dict:
    """Create or update the signed-in user's own profile.

    Only name, username and phone are editable here; role and plan are never
    taken from the request. A username is reserved in usernames/{lowercase}
    with a create-only write, so two people can never end up with the same one.
    """
    uid = claims.get("user_id") or claims.get("sub")
    email = (claims.get("email") or "").strip().lower()
    if not uid or not email:
        raise HTTPException(status_code=401, detail="Sign in first")
    name = " ".join(str(data.get("name") or "").split())
    if not 1 <= len(name) <= 80:
        raise HTTPException(status_code=400, detail="Enter your name")
    username = clean_username(data.get("username"))
    phone = clean_phone(data.get("phone"))

    current = _profile_for(uid) or {}
    old_lower = (current.get("usernameLower") or "").lower()
    new_lower = username.lower()
    if new_lower != old_lower:
        if not fd.fs_create("usernames", new_lower, {"uid": uid, "createdAt": int(time.time() * 1000)}):
            holder = fd.fs_get("usernames", new_lower) or {}
            if holder.get("uid") != uid:
                raise HTTPException(status_code=409, detail="That username is taken")
    fields = {
        "name": name, "username": username, "usernameLower": new_lower,
        "phone": phone, "email": email,
    }
    if not current:
        fields.update({
            "role": "user",
            "subscription": {"plan": "Free", "status": "active"},
            "createdAt": int(time.time() * 1000),
            "source": "signup",
        })
    if data.get("acceptTerms") is True and current.get("termsVersion") != TERMS_VERSION:
        fields.update({"termsVersion": TERMS_VERSION, "termsAcceptedAt": int(time.time() * 1000)})
    fd.fs_write("users", uid, fields, merge=True)
    if old_lower and old_lower != new_lower:
        try:
            fd.fs_delete("usernames", old_lower)
        except Exception:  # noqa: BLE001 - a stale reservation only blocks that name
            pass
    return {"ok": True, "name": name, "username": username, "phone": phone}


# ── saved areas (users/{uid}/areas) ─────────────────────────────────────────

MAX_SAVED_AREAS = 50
MAX_AREA_POLYGONS = 3000


def _areas_path(uid: str) -> str:
    return f"users/{uid}/areas"


def list_saved_areas(uid: str) -> list[dict]:
    rows = fd._fs_list(_areas_path(uid))
    out = []
    for r in rows:
        try:
            filters = json.loads(r.get("filters") or "{}")
        except Exception:  # noqa: BLE001
            filters = {}
        out.append({
            "id": r.get("_id"), "name": r.get("name") or "Untitled",
            "boundary": r.get("boundary"), "ids": [int(i) for i in r.get("ids") or []],
            "labels": [str(x) for x in r.get("labels") or []],
            "metric": r.get("metric"), "period": r.get("period"),
            "filters": filters, "createdAt": r.get("createdAt") or 0,
        })
    out.sort(key=lambda a: -float(a["createdAt"] or 0))
    return out


def save_area(uid: str, data: dict, boundaries: set[str]) -> dict:
    name = " ".join(str(data.get("name") or "").split())[:60]
    if not name:
        raise HTTPException(status_code=400, detail="Give the saved area a name")
    boundary = str(data.get("boundary") or "")
    if boundary not in boundaries:
        raise HTTPException(status_code=400, detail="Unknown boundary")
    try:
        ids = [int(i) for i in data.get("ids") or []]
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Bad area ids") from None
    if not ids:
        raise HTTPException(status_code=400, detail="Select at least one area first")
    if len(ids) > MAX_AREA_POLYGONS:
        raise HTTPException(status_code=400, detail=f"At most {MAX_AREA_POLYGONS} areas per saved selection")
    labels = [str(x)[:120] for x in (data.get("labels") or [])][:len(ids)]
    filters = json.dumps(data.get("filters") or {}, separators=(",", ":"))
    if len(filters) > 8000:
        filters = "{}"
    existing = list_saved_areas(uid)
    if len(existing) >= MAX_SAVED_AREAS:
        raise HTTPException(status_code=400, detail=f"You can keep up to {MAX_SAVED_AREAS} saved areas — delete one first")
    record = {
        "name": name, "boundary": boundary, "ids": ids, "labels": labels,
        "metric": str(data.get("metric") or "")[:80], "period": str(data.get("period") or "")[:40],
        "filters": filters, "createdAt": int(time.time() * 1000),
    }
    doc_id = fd.fs_write(_areas_path(uid), f"a{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}", record)
    return {"id": doc_id, **{**record, "filters": data.get("filters") or {}}}


def delete_saved_area(uid: str, area_id: str) -> None:
    if not re.match(r"^[A-Za-z0-9_-]{1,80}$", area_id or ""):
        raise HTTPException(status_code=400, detail="Bad area id")
    fd.fs_delete(_areas_path(uid), area_id)


def delete_own_account(claims: dict) -> None:
    """Remove the signed-in user's areas, username, profile and login.
    Requires a fresh sign-in (the page re-asks for the password first)."""
    uid = claims.get("user_id") or claims.get("sub")
    if not uid:
        raise HTTPException(status_code=401, detail="Sign in first")
    if time.time() - float(claims.get("auth_time") or 0) > 600:
        raise HTTPException(status_code=401, detail="Please sign in again to delete your account")
    email = (claims.get("email") or "").lower()
    if email in _admins():
        raise HTTPException(status_code=400, detail="Admin accounts are removed from the CMS, not here")
    for a in fd._fs_list(_areas_path(uid)):
        fd.fs_delete(_areas_path(uid), a["_id"])
    profile = _profile_for(uid) or {}
    if profile.get("usernameLower"):
        try:
            fd.fs_delete("usernames", profile["usernameLower"])
        except Exception:  # noqa: BLE001
            pass
    try:
        fd.fs_delete("users", uid)
    except Exception:  # noqa: BLE001 - there may be no profile yet
        pass
    _delete_activity(uid)
    delete_auth_user(uid)


def _delete_activity(uid: str) -> None:
    """The account's usage record (CMS → Accounts) goes with the account."""
    try:
        fd.fs_delete("activity", uid)
    except Exception:  # noqa: BLE001 - there may be none
        pass


def verify_id_token(authorization: str | None) -> dict | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    try:
        from google.oauth2 import id_token

        return id_token.verify_firebase_token(
            token, fd._UrllibTransport(), audience=fd.PROJECT,
            clock_skew_in_seconds=120,
        )
    except Exception:  # noqa: BLE001
        return None


# ── Contact Us ──────────────────────────────────────────────────────────────

CONTACT_TOPICS = {
    "general": "General question",
    "account": "Account help",
    "data": "Data issue or correction",
    "advertising": "Advertising / sponsorship",
    "privacy": "Privacy request",
    "other": "Other",
}


def clean_contact(data: dict) -> dict:
    name = " ".join(str(data.get("name") or "").split())[:80]
    email = str(data.get("email") or "").strip().lower()
    phone = str(data.get("phone") or "").strip()[:40]
    topic = str(data.get("topic") or "general")
    message = str(data.get("message") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Enter your name")
    if not EMAIL_RE.match(email) or len(email) > 254:
        raise HTTPException(status_code=400, detail="Enter a valid email address so we can reply")
    if topic not in CONTACT_TOPICS:
        topic = "other"
    if len(message) < 10:
        raise HTTPException(status_code=400, detail="Please write a little more (at least 10 characters)")
    if len(message) > 5000:
        raise HTTPException(status_code=400, detail="The message is too long (5,000 characters at most)")
    return {"name": name, "email": email, "phone": phone, "topic": topic, "message": message}
