"""mailer.py — outgoing email (Contact Us messages to the site owner).

Plain SMTP, so any provider works. Vercel env vars:
  CONTACT_TO_EMAIL   where messages go (kept out of the public repo)
  SMTP_HOST          default smtp.gmail.com
  SMTP_PORT          default 587 (STARTTLS); 465 = SSL
  SMTP_USER          the sending account, e.g. a Gmail address
  SMTP_PASSWORD      for Gmail: an App Password (Google Account → Security →
                     2-Step Verification → App passwords), not the normal one
  SMTP_FROM          optional; defaults to SMTP_USER
"""

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

import firebase_data as fd
import readonly


def contact_to() -> str:
    return (fd._env("CONTACT_TO_EMAIL") or "").strip()


def configured() -> bool:
    return bool(contact_to() and fd._env("SMTP_USER") and fd._env("SMTP_PASSWORD"))


def send(subject: str, text: str, reply_to: str | None = None, reply_name: str | None = None) -> None:
    """Send to CONTACT_TO_EMAIL. Raises when mail is not configured or fails."""
    to = contact_to()
    user = (fd._env("SMTP_USER") or "").strip()
    password = fd._env("SMTP_PASSWORD") or ""
    if not (to and user and password):
        raise RuntimeError("email is not configured (CONTACT_TO_EMAIL / SMTP_USER / SMTP_PASSWORD)")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("RESDOGS website", (fd._env("SMTP_FROM") or user).strip()))
    msg["To"] = to
    if reply_to:
        msg["Reply-To"] = formataddr((reply_name or "", reply_to))
    msg.set_content(text)
    if readonly.ENABLED:
        print(f"[mailer] READ_ONLY: not sending '{subject}'", flush=True)
        return
    host = (fd._env("SMTP_HOST") or "smtp.gmail.com").strip()
    port = int(fd._env("SMTP_PORT") or 587)
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls(context=ctx)
            s.login(user, password)
            s.send_message(msg)
