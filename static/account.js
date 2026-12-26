/* account.js — who is visiting, shared by the map and the account page.
 *
 * Publishes the resolved account (GET /api/me) as window.RESDOGS_ACCOUNT and a
 * 'resdogs:account' event, and exposes window.RESDOGS_AUTH:
 *   token()              a fresh Firebase ID token (null for guests)
 *   signOut()
 *   resendVerification() send the "verify your email" message again
 *   recheck()            reload the user (after they clicked the email link)
 *
 * access: guest (not signed in) · unverified (email not verified yet) ·
 * member (verified) — guests and unverified accounts see Zip Codes only.
 */
import { initializeApp } from 'https://www.gstatic.com/firebasejs/10.12.2/firebase-app.js';
import {
  getAuth, onAuthStateChanged, signOut as fbSignOut, sendEmailVerification,
} from 'https://www.gstatic.com/firebasejs/10.12.2/firebase-auth.js';

const HINT_KEY = 'resdogs-member';
const GUEST = { signedIn: false, plan: 'free', email: null, access: 'guest' };
let auth = null;

function remember(account) {
  // Lets the map pick its first boundary before Firebase has answered.
  try {
    if (account.access === 'member') localStorage.setItem(HINT_KEY, '1');
    else localStorage.removeItem(HINT_KEY);
  } catch (err) { /* storage blocked */ }
}

function publish(account) {
  window.RESDOGS_ACCOUNT = account;
  remember(account);
  window.dispatchEvent(new CustomEvent('resdogs:account', { detail: account }));
}

async function token(force) {
  const user = auth && auth.currentUser;
  if (!user) return null;
  try { return await user.getIdToken(!!force); } catch (err) { return null; }
}

async function resolve(user, force) {
  try {
    const t = user ? await user.getIdToken(!!force) : null;
    const res = await fetch('/api/me', { headers: t ? { Authorization: `Bearer ${t}` } : {} });
    publish(await res.json());
  } catch (err) {
    console.warn('[account]', err);
    publish(GUEST);
  }
}

/** After the user clicks the link in the email: pick up emailVerified. */
async function recheck() {
  const user = auth && auth.currentUser;
  if (!user) return false;
  const was = user.emailVerified;
  try { await user.reload(); } catch (err) { return false; }
  if (user.emailVerified && !was) await resolve(user, true);   // a token that carries the new claim
  return user.emailVerified;
}

window.RESDOGS_AUTH = {
  token,
  recheck,
  refresh() { return resolve(auth && auth.currentUser, false); },
  async signOut() { if (auth) await fbSignOut(auth); },
  async resendVerification() {
    const user = auth && auth.currentUser;
    if (!user) throw new Error('Not signed in');
    await sendEmailVerification(user, { url: `${location.origin}/login?verified=1&next=${encodeURIComponent(location.pathname)}` });
  },
  get user() { return auth && auth.currentUser; },
};

try {
  const cfg = await (await fetch('/api/admin/config')).json();
  if (!cfg.apiKey || !cfg.projectId) {
    publish(GUEST);
  } else {
    const app = initializeApp({
      apiKey: cfg.apiKey, authDomain: cfg.authDomain, projectId: cfg.projectId, appId: cfg.appId,
    });
    auth = getAuth(app);
    onAuthStateChanged(auth, async (user) => {
      if (user && !user.emailVerified) {
        try { await user.reload(); } catch (err) { /* offline: keep the cached state */ }
      }
      // A token minted before the email was verified still says "unverified":
      // only then is a new one fetched.
      let stale = false;
      if (user && user.emailVerified) {
        try { stale = !(await user.getIdTokenResult()).claims.email_verified; } catch (err) { stale = true; }
      }
      await resolve(user, stale);
    });
    // Verified in another tab? Coming back here unlocks without a reload.
    window.addEventListener('focus', () => {
      const a = window.RESDOGS_ACCOUNT;
      if (a && a.access === 'unverified') recheck();
    });
  }
} catch (err) {
  console.warn('[account] init failed', err);
  publish(GUEST);
}
