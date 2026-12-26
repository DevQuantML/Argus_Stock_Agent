'use strict';

/* api.js — every network call the app makes.
   Callers never see a raw Response; they get data or an ApiError.

   The agent key is NOT stored here. It used to sit in localStorage, readable
   by any script that ever ran on the page. It is now exchanged once for an
   HttpOnly session cookie the browser attaches automatically and JavaScript
   cannot read — see POST /api/session. `auth.authenticated` is a cached
   boolean, never a credential. */

/* Where app.js keeps an anonymous visitor's own research, in this browser. It is
   named here so signing out and deleting an account can remove it. */
export const HIST_KEY = 'argus.selfKeyHistory';

export function forgetLocalHistory() {
  try { localStorage.removeItem(HIST_KEY); } catch { /* private mode: nothing was kept */ }
}

export const auth = {
  authenticated: false,
  stale: false,        // true when the last refresh could not reach the server
  tier: null,          // 'owner' | 'guest' | 'hr' | 'user' | null — null means no session at all
  guest: null,         // {expires_at, dive_ticker, modules_total, modules_used, exhausted}
  hr: null,            // {runs_total, runs_used, runs_left, exhausted, slots} — the HR preview key
  user: null,          // {name, email} — someone signed in with Google
  google: false,       // whether "Continue with Google" is set up on this server
  leaving: false,      // a sign-out is in flight, so a refusal is expected
  page: null,          // the server's mark for the sign-in this page was drawn for, 'none' without one

  has()     { return auth.authenticated; },
  isOwner() { return auth.tier === 'owner'; },
  isGuest() { return auth.tier === 'guest'; },
  isHr()    { return auth.tier === 'hr'; },
  isUser()  { return auth.tier === 'user'; },

  /* 'visitor' is a frontend-only tier: someone browsing with no session at all.
     The server never issues it, so it is derived here rather than read. */
  effectiveTier() { return auth.tier || 'visitor'; },

  /* Stages left in a guest's single included dive. Deliberately a count: the
     allowance is five separately consumable stages, and a guest one stage in
     still has four. Reporting that as a spent/unspent boolean tells them their
     dive is gone while most of it remains. */
  divesLeft() {
    const g = auth.guest;
    if (!g) return 0;
    return Math.max(0, (g.modules_total || 0) - (g.modules_used || 0));
  },

  /* Whole research runs left on the HR preview key. Same "count, not a flag"
     reasoning as divesLeft() — the server already computes runs_left, this
     just guards against a null hr block (owner/guest/visitor). */
  runsLeft() {
    return auth.hr ? Math.max(0, auth.hr.runs_left || 0) : 0;
  },

  /* Hours until a guest key dies, from the SERVER's expires_at. Never assume
     the two clocks agree — this is display only, and the server re-checks.
     The HR key has no equivalent — see AuthCtx/CLAUDE.md: exhaustion (5
     runs), not a clock, is its wall, so there is no hoursLeftHr(). */
  hoursLeft() {
    if (!auth.guest?.expires_at) return null;
    const ms = Date.parse(auth.guest.expires_at) - Date.now();
    return Number.isFinite(ms) ? Math.max(0, ms / 3.6e6) : null;
  },

  _apply(d) {
    auth.authenticated = Boolean(d && d.authenticated);
    auth.tier  = (d && d.tier) || null;
    auth.guest = (d && d.guest) || null;
    auth.hr    = (d && d.hr) || null;
    auth.user  = (d && d.user) || null;
    // About the server, not the caller, so losing a session does not clear it.
    if (d && typeof d.google === 'boolean') auth.google = d.google;
    if (d && d.page && d.page !== auth.page) {
      auth.page = d.page;
      tabs?.postMessage(d.page);
    }
  },

  async refresh() {
    /* Only an ANSWER clears the cached identity.

       GET /api/session is ungated and returns 200 {authenticated:false} when
       there genuinely is no session — so a throw here means something else:
       a dropped network, a 5xx, or a 429. Treating those as "no session"
       downgraded a live keyholder to visitor: at boot the owner was shown the
       public landing asking them to request access to their own terminal, and
       mid-run a guest's chip flipped to FREE MODE with four stages still
       unspent. The cookie is HttpOnly and still there; only our cache was
       wrong. */
    try {
      auth._apply(await request('/api/session'));
      auth.stale = false;
    } catch (err) {
      if (err && err.status === 401) {
        auth._apply(null);        // authoritative: the session is gone
        auth.stale = false;
      } else {
        auth.stale = true;        // keep what we had; the server never answered
      }
    }
    return auth.authenticated;
  },

  /** Exchange AGENT_SECRET for a session cookie. Returns true on success. */
  // Returns { ok } on success, or { ok:false, status, message } on failure.
  // It used to return a bare boolean, which threw away the status — so the
  // unlock screen showed "Rejected." for a wrong key, a lockout, and a dead
  // server alike. Being locked out looks exactly like guessing wrong, so the
  // natural response is to try again, which extends the lockout. The caller
  // needs the status to say something true.
  async unlock(key) {
    try {
      const d = await request('/api/session', { method: 'POST', body: { key: String(key || '') } });
      // POST returns the same shape as GET, so the tier and allowance are known
      // immediately — no second round trip before painting the key chip.
      auth._apply({ authenticated: true, tier: d.tier, guest: d.guest, hr: d.hr, page: d.page });
      return { ok: true, tier: d.tier, guest: d.guest, hr: d.hr };
    } catch (err) {
      // A wrong key or a lockout ends nothing: ask who this browser still is.
      await auth.refresh();
      return {
        ok:      false,
        status:  (err && err.status) || 0,
        code:    (err && err.code) || '',
        message: (err && err.message) || '',
      };
    }
  },

  async signOut() {
    /* Returns whether the server actually confirmed it. The cookie is cleared
       by the DELETE's response, so if that never arrived the session is still
       live and a reload restores full access — which is the wrong thing to
       report as "signed out" on a machine someone else can reach, and a guest
       key exists precisely to be used on someone else's machine. */
    let confirmed = false;
    auth.leaving = true;
    try {
      await request('/api/session', { method: 'DELETE' });
      confirmed = true;
    } catch (err) {
      confirmed = Boolean(err && err.status === 401);   // already gone counts
    }
    auth._apply(confirmed ? { page: 'none' } : null);
    auth.leaving = false;
    if (confirmed) forgetLocalHistory();
    return confirmed;
  },
};

/* Every tab of a browser shares one sign-in. When it changes in one of them, the
   others still show the last person's page and may hold their AI key, so they
   start again too. The server refuses such a page as well: see _another_sign_in(). */
const tabs = 'BroadcastChannel' in window ? new BroadcastChannel('argus-sign-in') : null;
const changed = () => window.dispatchEvent(new CustomEvent('argus:changed'));
if (tabs) tabs.onmessage = (e) => { if (auth.page && e.data !== auth.page) changed(); };

/* A run stopped for want of a price arrives under the same code as a provider
   that is down, so only the server's wording tells them apart.
   verify_consistency.py holds this phrase to the server's. */
export const isNoPrice = (err) => /no price for this ticker/.test(err.message);

export class ApiError extends Error {
  constructor(message, { status = 0, kind = 'generic', code = '', detail = null } = {}) {
    super(message);
    this.name   = 'ApiError';
    this.status = status;
    // network | unauthorized | forbidden | budget | bound | stage | expired
    // | provider | ratelimit | notfound | server | config | aborted
    this.kind   = kind;
    this.code   = code;     // the server's machine-readable reason, when it sent one
    this.detail = detail;   // structured extras, e.g. {bound_ticker}
  }
}

/* Maps a failed request to a message a person can act on. The server's own
   error strings are preferred when present — they name the actual problem
   (bad ticker suffix, missing key) better than a generic status message. */
function describe(status, body) {
  const d = body && typeof body === 'object' ? body.detail : null;
  const server = (body && body.error) || (d && d.error) || null;

  // FastAPI nests HTTPException payloads under `detail`, while our own
  // JSONResponse bodies are flat. Look in both, or half the codes go missing.
  const code   = (body && body.code) || (d && d.code) || '';
  const extra  = body && body.detail && !d?.error ? body.detail : null;

  // Status alone is not enough to act on. The staged research loop treats a
  // generic failure as a per-module warning and CARRIES ON to the next stage —
  // correct for a flaky upstream, badly wrong for "your allowance is spent",
  // which would fire four more doomed paid requests and print four red toasts.
  // These kinds exist so the caller can stop.
  if (status === 402) {
    // 'stage' is recoverable and 'budget' is terminal. Collapsing them halted
    // the whole run over a single already-claimed stage, stranding the rest of
    // the guest's (or the HR key's) allowance. hr_stage_used/hr_budget_exhausted
    // are the HR-key twins of guest_stage_used/guest_budget_exhausted — same
    // two-way split, same reason.
    const stage = code === 'guest_stage_used' || code === 'hr_stage_used';
    return new ApiError(server || 'Your included deep dive is already used.',
                        { status, kind: stage ? 'stage' : 'budget',
                          code, detail: extra });
  }
  if (status === 409 && code === 'guest_ticker_bound') {
    const t = extra && extra.bound_ticker;
    return new ApiError(
      t ? `Your guest key is committed to ${t} and cannot be moved to another ticker.`
        : (server || 'Your guest key is committed to a different ticker.'),
      { status, kind: 'bound', code, detail: extra });
  }
  if (status === 403) {
    return new ApiError(server || 'That action belongs to the terminal\'s owner.',
                        { status, kind: 'forbidden', code });
  }
  if (status === 401) {
    // A guest (or HR) whose key died must NOT be sent to the unlock screen to
    // enter an operator secret they were never given. hr_spent is POST
    // /api/session's own refusal for a key that has already burned all 5
    // runs — same 'expired' kind as guest_expired: the browser must show the
    // farewell/explain-why state, never the unlock dialog.
    if (code === 'guest_expired' || code === 'session_expired' || code === 'session_changed'
        || code === 'hr_expired' || code === 'hr_spent') {
      return new ApiError(server || 'Your session has expired.',
                          { status, kind: 'expired', code, detail: extra });
    }
    return new ApiError('Not authorised — unlock with your key.', { status, kind: 'unauthorized', code });
  }
  if (status === 502 && code === 'provider_unavailable') {
    // Terminal for the run. Every remaining stage calls the same provider, so
    // carrying on means four more failures and four more toasts. Nothing was
    // charged for the ones that were refused before billing.
    return new ApiError(server || 'The research provider is unavailable right now.',
                        { status, kind: 'provider', code });
  }
  if (status === 429) return new ApiError(server || 'Rate limit reached. Wait a moment.', { status, kind: 'ratelimit', code });
  if (status === 400) return new ApiError(server || 'Ticker not found. Try adding .NS for NSE or .BO for BSE.', { status, kind: 'notfound', code });
  if (status === 503) return new ApiError(server || 'Upstream data feed unavailable.', { status, kind: 'server', code });
  return new ApiError(server || `Request failed (${status}).`, { status, kind: 'server', code });
}

/* The database behind ARGUS sleeps when nobody has used it for a while (see
   db_power.py). The first request after a sleep gets 503 + X-Argus-DB: waking
   while Cloud SQL starts — about two minutes. Everything except the paid
   research routes is simply retried until it lands, with a notice shown once.
   Paid routes are never replayed behind the user's back: a replay is a second
   charge. In practice the page's own load (session check) wakes the database
   long before a paid run can start. */
const DB_WAKE_RETRY_MS  = 10000;
const DB_WAKE_GIVE_UP_MS = 12 * 60 * 1000;

function isPaidRoute(path, method) {
  const bare = path.split('?')[0];
  // Reading the saved outlook is free; making one is the paid call.
  if (bare === '/api/portfolio/outlook') return method === 'POST';
  if (bare.startsWith('/api/byok/') || bare.startsWith('/api/model-court/')) return true;
  return bare.startsWith('/api/research/') && !bare.endsWith('/history');
}

function sleepAbortable(ms, signal) {
  return new Promise((resolve, reject) => {
    const t = setTimeout(resolve, ms);
    if (signal) {
      signal.addEventListener('abort', () => { clearTimeout(t); reject(new Error('aborted')); },
                              { once: true });
    }
  });
}

async function request(path, { method = 'GET', body = null, signal = null, headers: extra = null } = {}) {
  const headers = { ...(extra || {}) };
  const page = auth.page;
  if (page) headers['X-Argus-Page'] = page;

  // credentials:'same-origin' sends the HttpOnly session cookie. There is no
  // key to attach by hand any more — that is the point of the change. `extra`
  // is the one deliberate exception: the BYOK route below attaches a
  // visitor's OWN key per-request, the same way X-Agent-Key already works,
  // never as a stored credential this function manages on the caller's behalf.
  const opts = { method, headers, signal, credentials: 'same-origin' };
  if (body !== null) {
    headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }

  let res;
  const startedAt = Date.now();
  let wakeAttempt = 0;
  for (;;) {
    try {
      res = await fetch(path, opts);
    } catch (err) {
      // An aborted fetch rejects here too — without this it would surface as
      // "cannot reach the server", which is a lie when the user hit Stop.
      if (err && err.name === 'AbortError') {
        throw new ApiError('Cancelled.', { kind: 'aborted' });
      }
      throw new ApiError('Cannot reach the server. Check your connection and try again.', { kind: 'network' });
    }
    const waking = res.status === 503 && res.headers.get('X-Argus-DB') === 'waking';
    if (!waking || isPaidRoute(path, method) || Date.now() - startedAt > DB_WAKE_GIVE_UP_MS) break;
    wakeAttempt += 1;
    window.dispatchEvent(new CustomEvent('argus:db-waking', { detail: { attempt: wakeAttempt } }));
    try {
      await sleepAbortable(DB_WAKE_RETRY_MS, signal);
    } catch {
      throw new ApiError('Cancelled.', { kind: 'aborted' });
    }
  }

  let data = null;
  try { data = await res.json(); } catch { /* non-JSON or empty */ }

  /* app.js ends the session, whichever call found out. A browser drops a cookie
     once its time is up, and the server then answers as it would a stranger, so
     while this page believes it is signed in any refusal ends the session.
     Unlocking and signing out answer for themselves. */
  const signedIn = auth.authenticated && !auth.leaving;
  const unlocking = path === '/api/session' && method !== 'GET';
  const expired = () => window.dispatchEvent(new CustomEvent('argus:expired'));

  if (!res.ok) {
    const failed = describe(res.status, data);
    // Not when this very tab has unlocked since it asked.
    if (failed.code === 'session_changed') { if (page === auth.page) changed(); }
    else if (!unlocking && !auth.leaving && (failed.kind === 'expired' || (signedIn && res.status === 401))) {
      expired();
    }
    throw failed;
  }
  if (!data)   throw new ApiError('Server returned an empty response.', { status: res.status });
  if (path === '/api/session' && method === 'GET' && !auth.leaving) {
    if (signedIn && data.authenticated === false) expired();
    else if (page && page === auth.page && data.page !== page) changed();
  }

  return data;
}

export const getInfo      = ()                 => request('/api/info');
export const getBrent     = ()                 => request('/api/brent');
export const getHealth    = ()                 => request('/health');
export const getPortfolio = ()                 => request('/api/portfolio');
export const getQuant     = (ticker)           => request(`/api/demo/${encodeURIComponent(ticker)}`);
export const getHistory   = (ticker, period)   =>
  request(`/api/history/${encodeURIComponent(ticker)}?period=${encodeURIComponent(period)}`);

/* Every research route answers 200 with an {error} field when the server has
   no provider key configured, so a 200 is not proof of success. */
function throwIfErrorField(data) {
  if (!data.error) return data;
  const missingKey = /API_KEY|not configured|No AI provider/i.test(data.error);
  throw new ApiError(
    missingKey
      ? 'AI research unavailable — the owner needs to connect a key via ◈ CONFIG.'
      : data.error,
    { status: 200, kind: missingKey ? 'config' : 'server' },
  );
}

/* Legacy single-shot research — kept for curl and backward compatibility. */
export async function getResearch(ticker, question) {
  const q = question ? `?question=${encodeURIComponent(question)}` : '';
  return throwIfErrorField(
    await request(`/api/research/${encodeURIComponent(ticker)}${q}`, {}),
  );
}

/* Saved research runs for a ticker — owner or guest only (session cookie
   travels automatically, same as every other authed call). Anonymous and
   self-key research is never on the server; app.js falls back to its own
   localStorage cache for those tiers instead of calling this. */
export async function getResearchHistory(ticker) {
  return throwIfErrorField(
    await request(`/api/research/${encodeURIComponent(ticker)}/history`, {}),
  );
}

/* Anonymous, self-funded research — a visitor's OWN key, sent per-request as
   a header exactly like X-Agent-Key already works, never stored by this
   module. No session, no cookie needed for this one. May 403 if the
   instance hasn't enabled ALLOW_BYOK_VISITORS — surfaces as a normal
   ApiError via throwIfErrorField/describe, same as any other failure. */
export async function getByokResearch(ticker, provider, key, { question, signal } = {}) {
  const q = question ? `?question=${encodeURIComponent(question)}` : '';
  return throwIfErrorField(
    await request(`/api/byok/${encodeURIComponent(ticker)}${q}`, {
      signal,
      headers: { 'X-Provider': provider, 'X-Provider-Key': key },
    }),
  );
}

/* Staged BYOK pipeline — mirrors getResearchModule/postSynthesis exactly,
   headers instead of a session cookie. One call per module so each renders
   as it lands and the run can be stopped part-way, same as the owner/guest
   loop this pairs with in app.js. */
export async function getByokResearchModule(ticker, provider, key, module, { question, signal } = {}) {
  const q = module === 'report' && question ? `?question=${encodeURIComponent(question)}` : '';
  return throwIfErrorField(
    await request(`/api/byok/${encodeURIComponent(ticker)}/${module}${q}`, {
      signal,
      headers: { 'X-Provider': provider, 'X-Provider-Key': key },
    }),
  );
}

export async function postByokSynthesis(ticker, provider, key, payload, { signal } = {}) {
  return throwIfErrorField(
    await request(`/api/byok/${encodeURIComponent(ticker)}/synthesis`, {
      method: 'POST', body: payload, signal,
      headers: { 'X-Provider': provider, 'X-Provider-Key': key },
    }),
  );
}

/* Model Court — session-gated (owner or guest; the server enforces this
   with require_session, not this header set), two of the visitor's own
   keys travel per-request exactly like BYOK's headers do. No body — the
   route takes nothing but the two keys and an optional question.

   Deliberately NOT wrapped in throwIfErrorField. That helper exists for
   routes where a 200-with-{error} means the whole call was worthless (no
   provider configured — nothing else in the body is usable). Model Court's
   own "both providers failed" shape is a 200 that DOES carry a top-level
   `error`, but the response is still exactly what the caller needs:
   `perplexity`/`gemini` sub-objects naming which provider failed and why.
   Throwing here would discard that detail behind one generic toast — the
   opposite of run_model_court()'s whole point, which is to degrade
   gracefully and say what happened rather than showing nothing. A genuine
   request-level failure (bad key format, no session, disabled instance,
   internal error) is still a non-2xx status and still throws — that check
   lives in request() above, unconditionally, before this line is reached. */
export async function runModelCourt(ticker, perplexityKey, geminiKey,
                                     { question, providerMode = 'both', signal } = {}) {
  const params = new URLSearchParams();
  if (question) params.set('question', question);
  if (providerMode !== 'both') params.set('provider_mode', providerMode);
  const q = params.toString() ? `?${params.toString()}` : '';
  return request(`/api/model-court/${encodeURIComponent(ticker)}${q}`, {
    method: 'POST', signal,
    headers: { 'X-Perplexity-Key': perplexityKey || '', 'X-Gemini-Key': geminiKey || '' },
  });
}

/* Staged pipeline: one module per call so each renders as it lands and the
   run can be stopped part-way. */
export async function getResearchModule(ticker, module, { question, signal } = {}) {
  const q = module === 'report' && question ? `?question=${encodeURIComponent(question)}` : '';
  return throwIfErrorField(
    await request(`/api/research/${encodeURIComponent(ticker)}/${module}${q}`, { signal }),
  );
}

export async function postSynthesis(ticker, payload, { signal } = {}) {
  return throwIfErrorField(
    await request(`/api/research/${encodeURIComponent(ticker)}/synthesis`, {
      method: 'POST', body: payload, signal,
    }),
  );
}

/* ── Store-backed resources ──────────────────────────────────────────────
   All same-origin, all cookie-authenticated where the server requires it. */

export const getProfile   = ()      => request('/api/profile');
export const saveProfile  = (p)     => request('/api/profile', { method: 'POST', body: p });

export const getPositions = ()      => request('/api/positions');
export const savePosition = (p)     => request('/api/positions', { method: 'POST', body: p });
export const delPosition  = (t)     => request(`/api/positions/${encodeURIComponent(t)}`, { method: 'DELETE' });

export const getWatchlist = ()      => request('/api/watchlist');
export const addWatch     = (t, n)  => request('/api/watchlist', { method: 'POST', body: { ticker: t, note: n || '' } });
export const delWatch     = (t)     => request(`/api/watchlist/${encodeURIComponent(t)}`, { method: 'DELETE' });

/* Erases the signed-in customer's account and everything in it. */
export async function deleteAccount() {
  const done = await request('/api/account', { method: 'DELETE' });
  forgetLocalHistory();
  return done;
}

export const getAnalytics = ()      => request('/api/portfolio/analytics');
export const getOutlook   = ()      => request('/api/portfolio/outlook');

/* Owner-only. An empty key clears that provider rather than erroring — the
   server treats it as a deliberate "disconnect" action. The raw key never
   comes back in the response; only {ok, provider, configured}. */
export const setProviderKey = (provider, key) =>
  request('/api/settings/provider-key', { method: 'POST', body: { provider, key: key || '' } });

/* ── Public: no session needed ───────────────────────────────────────────── */

/* Framework + disclosures for a keyless visitor. Deliberately NOT /api/info,
   which also carries the book and stays gated. */
export const getMeta     = ()   => request('/api/meta');
export const getNews     = (t)  => request(`/api/news/${encodeURIComponent(t)}`);
export const getEarnings = (t)  => request(`/api/earnings/${encodeURIComponent(t)}`);

/* Ask the operator for a key. The reply is deliberately identical whether the
   address is new, pending, approved or previously denied — do not try to
   distinguish them here, there is nothing to distinguish. */
export const requestAccess = (email, note) =>
  request('/api/access-request', { method: 'POST', body: { email, note: note || '' } });

/* ── Owner-only administration ───────────────────────────────────────────── */

export const adminRequests = ()    => request('/api/admin/requests');
export const adminApprove  = (id)  => request(`/api/admin/requests/${id}/approve`, { method: 'POST' });
export const adminDeny     = (id)  => request(`/api/admin/requests/${id}/deny`,    { method: 'POST' });
export const adminReopen   = (id)  => request(`/api/admin/requests/${id}/reopen`,  { method: 'POST' });
export const adminDeleteRequest = (id) => request(`/api/admin/access-requests/${id}`, { method: 'DELETE' });
export const adminGuestKeys= ()    => request('/api/admin/guest-keys');
export const adminRevoke   = (id)  => request(`/api/admin/guest-keys/${id}/revoke`, { method: 'POST' });
export const adminRevokeAll= ()    => request('/api/admin/sessions/revoke-all', { method: 'POST' });
export const adminHrKey    = ()    => request('/api/admin/hr-key');
export const adminHrKeyReset = ()  => request('/api/admin/hr-key/reset', { method: 'POST' });
export const adminAccounts = ()    => request('/api/admin/accounts');
export const adminAccount  = (id, action) =>          // 'suspend' | 'restore'
  request(`/api/admin/accounts/${encodeURIComponent(id)}/${action}`, { method: 'POST' });
export const runOutlook   = ({ signal } = {}) =>
  request('/api/portfolio/outlook', { method: 'POST', signal }).then(d => {
    if (d && d.error) throwIfErrorField(d);
    return d;
  });
