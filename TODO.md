# To do

## Vercel environment variables (pending — Vercel access needed)

Until these are set the site works, with two gaps noted per item.
Set them in Vercel → Project → Settings → Environment Variables (Production),
then redeploy.

- [ ] **Contact Us email delivery** — until set, messages are only saved in
      CMS → Messages (the CMS shows a yellow "Email delivery is not configured" note).
  - `CONTACT_TO_EMAIL` = the admin's email address (not written here: the repo is public)
  - `SMTP_USER` = the sending Gmail address
  - `SMTP_PASSWORD` = a Gmail **App Password** (Google Account → Security →
    2-Step Verification → App passwords), not the normal password
  - optional: `SMTP_HOST` (default `smtp.gmail.com`), `SMTP_PORT` (default `587`), `SMTP_FROM`
- [ ] **Bot protection (Cloudflare Turnstile)** — until set, sign-up and Contact Us
      are protected only by the honeypot field and the 5-per-hour rate limit.
  - Cloudflare dashboard → Turnstile → Add widget; domains `resdogs.app`,
    `www.resdogs.app`, `kwizirealty.vercel.app`
  - `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY`
- [ ] *Optional:* **Address search via Google** — `GOOGLE_MAPS_API_KEY` (Geocoding API
      enabled). Not required: without it, address search uses the free U.S. Census
      Bureau geocoder; Google is a little better with partial or misspelled addresses.

## After the variables are set

- [ ] Send a Contact Us message and confirm it arrives (Reply-To = the sender).
- [ ] Create an account and confirm the Turnstile check appears on the sign-up form.

## Other open items

- [ ] Real sign-up on resdogs.app: verification email arrives and unlocks the map.
- [ ] Optional: Firebase console → Authentication → Templates — sender name and
      wording of the verification / password-reset emails.
- [ ] Legal review of `/terms` and `/privacy` by counsel (now Kwizi Rent LLC dba
      Kwizi Realty, LLC, version 2026-12-26).
- [ ] TREC: as a licensed brokerage, the site footer needs links to the
      "Information About Brokerage Services" (IABS, form IABS 1-1, filled in with
      the broker's details) and the TREC "Consumer Protection Notice".
- [ ] Check HAR's MLS data display / attribution rules for the sales data.
