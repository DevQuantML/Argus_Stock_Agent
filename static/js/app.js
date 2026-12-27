'use strict';

/* app.js — ARGUS://TERMINAL boot, state, command parser, staged pipeline.

   Version query on each import so a redeploy can never pair a fresh app.js
   with a stale cached sub-module. Bump together with the ?v= in index.html. */

import * as api from './api.js?v=48';
import { drawChart, makeResponsive } from './chart.js?v=48';
import { renderMarkdown, escapeHtml } from './md.js?v=48';
import * as prefs from './theme.js?v=48';
import * as ui from './ui.js?v=48';
import * as views from './views.js?v=48';
import * as tour from './tour.js?v=48';
import { DISCLAIMER, FRESHNESS_NOTE, guestAllowanceLine, hrAllowanceLine,
         hrRunToast } from './copy.js?v=48';

const $  = ui.$;
const $$ = ui.$$;

const el = ui.el;

const state = {
  info: null,          // /api/info — portfolio, watchlist, brent levels, geo map
  health: null,
  brent: null,
  portfolio: [],       // live positions from /api/portfolio
  rows: [],            // merged watchlist rows
  marketRows: [],      // broad-market reference tickers (SPY/QQQ/DIA) — tape
                        // display only, deliberately never merged into
                        // `rows`: that array drives the watchlist panel's
                        // HELD/WATCHING counts and P&L total.
  provider: 'perplexity',

  ticker: null,
  period: '1y',

  tabs: [],            // [{sym, page, chart}] — each draws in a page of its own
  active: null,
  busy: null,          // the tab a run is writing in
  run: null,           // {controller, cancelled}
  cancelType: null,    // aborts an in-flight typewriter
  profile: null,       // onboarding answers — drives the tailored defaults
  view: 'research',    // research | portfolio | profile

  // A visitor's OWN Groq/Perplexity key, from the landing gate's BRING YOUR
  // OWN KEY pane. Deliberately a plain module-scope field, never
  // localStorage/sessionStorage — AGENT_SECRET was moved OFF exactly that
  // kind of storage once its XSS-readability was recognised as a real risk,
  // and a visitor's own paid key gets at least the same caution. Lost on
  // refresh, on purpose: {provider, key} | null.
  selfKey: null,
};

/* The tier is DERIVED, never stored.

   It used to be a `state.tier` field kept in step with api.auth by a syncTier()
   call after every refresh — and one call site forgot. Unlocking through the
   config modal refreshed the auth layer but left the mirror reading 'visitor',
   so the chip said FREE MODE next to a toast reading "AI research armed", and
   the real owner's `add`/`rm` were refused as if they were a stranger's until
   the next reload.

   A getter cannot drift from the thing it reads. Every gate in this file keys
   off tier() rather than a bare auth.has(), because "has a session" no longer
   answers the question a gate is asking. */
const tier      = () => api.auth.effectiveTier();
const isOwner   = () => tier() === 'owner';
const isVisitor = () => tier() === 'visitor';
const isUser    = () => tier() === 'user';
// The book on screen is theirs to edit: the owner's own, or a customer's own.
const canEdit   = () => isOwner() || isUser();

const FOLD_KEY  = 'argus.folded';
const FOCUS_KEY = 'argus.focus';
// Newest N per ticker — matches store.RESEARCH_HISTORY_LIMIT's intent
// (bounded growth), kept independently since this cache lives in the
// browser, not the server.
const HIST_LIMIT = 20;

/* Client-side research history for the ONE tier that has no session to save
   against server-side: a self-key (BYOK) visitor. Owner and guest history is
   server-side (store.research_runs) and fetched via api.getResearchHistory —
   this is deliberately NOT used for them, so there is exactly one source of
   truth per tier rather than two caches that can drift apart. localStorage
   is per-browser, so this never survives a device change or a private
   window, unlike the server-side path — an accepted, stated trade-off for a
   tier that by definition has no account to attach permanent history to. */
function loadLocalHistory(sym) {
  try {
    const all = JSON.parse(localStorage.getItem(api.HIST_KEY) || '{}');
    return Array.isArray(all[sym]) ? all[sym] : [];
  } catch { return []; }
}
function saveLocalHistory(sym, mode, payload) {
  try {
    const all = JSON.parse(localStorage.getItem(api.HIST_KEY) || '{}');
    const list = Array.isArray(all[sym]) ? all[sym] : [];
    list.unshift({ mode, payload, created_at: new Date().toISOString() });
    all[sym] = list.slice(0, HIST_LIMIT);
    localStorage.setItem(api.HIST_KEY, JSON.stringify(all));
  } catch { /* private mode, or storage full — history is a convenience, not core */ }
}

/* The watchlist used to live in localStorage. It is server-side now, so an
   add or remove survives a browser wipe and reaches the research prompts. */

/* ── Boot ────────────────────────────────────────────────────────────── */

async function bootSequence() {
  const lines = [{ t: '> ESTABLISHING SESSION…', c: 'txt' }];
  const visitor = isVisitor();

  // Everything the boot log claims is actually fetched here first. A visitor
  // skips the two session-gated calls rather than firing them to be refused —
  // a guaranteed 401 is not a data point, it is noise in the server log.
  // info's failure is captured rather than swallowed to null — an /api/info
  // 500 used to render identically to "you haven't mapped any geo events
  // yet", which is a real backend failure reading as a normal empty state.
  const [infoResult, meta, health, brent, portfolio] = await Promise.all([
    visitor
      ? Promise.resolve({ ok: true, value: null })
      : api.getInfo().then((v) => ({ ok: true, value: v })).catch((err) => ({ ok: false, error: err })),
    api.getMeta().catch(() => null),
    api.getHealth().catch(() => null),
    api.getBrent().catch(() => null),
    visitor ? Promise.resolve(null) : api.getPortfolio().catch(() => null),
  ]);

  const info = infoResult.ok ? infoResult.value : null;
  state.info = info;
  state.meta = meta;
  state.health = health;
  state.brent = brent && !brent.error ? brent : null;
  state.portfolio = portfolio?.positions || [];
  state.totals = portfolio?.totals || null;
  state.provider = health?.checks?.perplexity_key ? 'perplexity' : 'groq';

  // A visitor still gets the Brent ladder: /api/meta carries BRENT_LEVELS,
  // which is framework config and never the book.
  state.levels = info?.brent_levels || meta?.brent_levels || null;

  const ok = (t) => ({ t: `  ✓ ${t}`, c: 'green' });
  const dim = (t) => ({ t: `  · ${t}`, c: 'txt-muted' });
  const warn = (t) => ({ t: `  ⚠ ${t}`, c: 'gold' });
  const bad = (t) => ({ t: `  ✕ ${t}`, c: 'red', failed: true });

  lines.push({ t: '> LOADING INVESTMENT FRAMEWORK', c: 'txt' });
  lines.push({ t: '  [████████████████████] 100%', c: 'accent' });
  lines.push({ t: '> CHECKING DATA ADAPTERS…', c: 'txt' });

  lines.push(state.brent
    ? ok(`BRENT_CRUDE_FEED …… LIVE @ $${Number(state.brent.brent_price).toFixed(2)}`)
    : bad('BRENT_CRUDE_FEED …… UNAVAILABLE'));

  /* Tone matters here. A visitor's first impression of the product should not
     be a column of amber warnings about things that are working exactly as
     designed. `warn` is reserved for actual degradation; a private book is not
     degradation, it is the arrangement. */
  if (visitor) {
    lines.push(ok('QUANT_ENGINE ……… READY · FREE FOR ANY TICKER'));
    lines.push(dim('PRIVATE_BOOK …… KEYHOLDERS ONLY'));
    lines.push(dim('GEO_TRANSMISSION …… KEYHOLDERS ONLY'));
  } else {
    lines.push(portfolio
      ? ok(`EQUITY_PRICE_FEED … ${state.portfolio.length} POSITIONS`)
      : bad('EQUITY_PRICE_FEED … UNAVAILABLE'));
    const geoN = Object.keys(info?.geo_transmission || {}).length;
    lines.push(infoResult.ok
      ? (geoN ? ok(`GEO_TRANSMISSION …… ${geoN} VECTORS MAPPED`)
         : isUser() ? dim('GEO_TRANSMISSION …… NOTHING MATCHES YOUR BOOK YET')
         : warn('GEO_TRANSMISSION …… NOT CONFIGURED'))
      : bad(`INFO_ENDPOINT ……… ${infoResult.error?.message || 'failed'}`));
  }

  // The two degraded/absent states get an actionable sub-line, not just a
  // status word — a fresh clone with no key should tell the reader what to
  // do next, not just that something is missing.
  if (isUser()) {
    lines.push(dim('AI_RESEARCH ……… RUNS ON YOUR OWN AI KEY · ADD IT IN ◈ CONFIG'));
  } else if (health?.checks?.perplexity_key) {
    lines.push(ok('PERPLEXITY_API …… CONFIGURED · LIVE WEB'));
  } else if (health?.checks?.groq_key) {
    lines.push(warn('GROQ_API ………… FALLBACK · NO WEB SEARCH'));
    lines.push(dim('  add a PERPLEXITY_API_KEY for live web search · docs/SETUP.md'));
  } else {
    lines.push(warn('AI_PROVIDER ……… NOT CONFIGURED'));
    lines.push(dim('  run  python main.py setup  to connect a free engine · docs/SETUP.md'));
  }

  if (isOwner()) {
    lines.push(ok('SESSION ………… ACTIVE · AI ARMED'));
  } else if (isUser()) {
    lines.push(ok(`SESSION ………… SIGNED IN · ${api.auth.user?.email || ''}`));
  } else if (tier() === 'guest') {
    const g = api.auth.guest;
    const left = api.auth.divesLeft();
    lines.push(g && g.exhausted
      ? dim('SESSION ………… GUEST · DIVE COMPLETE · FREE TOOLS')
      : ok(`SESSION ………… GUEST · ${left}/${g?.modules_total ?? 5} DIVE STAGES INCLUDED`));
  } else {
    lines.push(dim('SESSION ………… VISITOR · FREE TOOLS'));
  }

  if (state.brent) {
    lines.push({ t: `> MACRO GATE ${state.brent.gate_open ? 'OPEN' : 'CLOSED'} · ${String(state.brent.signal || '').toUpperCase()}`,
                 c: state.brent.gate_open ? 'green' : 'red' });
  }
  lines.push({ t: '> FRAMEWORK LOADED · 5 VERTICALS ARMED', c: 'accent' });
  lines.push({ t: '> ARGUS SEES ALL. TYPE A TICKER OR COMMAND.', c: 'accent', pause: 500 });

  return lines;
}

/* ── Painting ────────────────────────────────────────────────────────── */

// Well-known ETF proxies, not raw index symbols: validate_ticker() only
// accepts [A-Z0-9.-]{1,12}, so Yahoo's caret-prefixed index notation
// (^GSPC, ^IXIC) would be rejected outright. SPY/QQQ/DIA are how retail
// platforms represent these benchmarks anyway.
const MARKET_TICKERS = ['SPY', 'QQQ', 'DIA']; // S&P 500, Nasdaq-100, Dow

/* The tape shows the user's own rows plus the fixed market tickers, but the
   two are never the same array — see state.marketRows' own comment. */
function tapeItems() {
  return [...state.rows, ...state.marketRows]
    .filter(r => r.last !== null)
    .map(r => ({ sym: r.sym, price: r.last, chg: r.chg, currency: r.currency }));
}

function paintAll() {
  ui.renderStatus(state.health, state.provider === 'groq' ? 'GROQ' : 'PERPLEXITY');
  ui.renderKeyState(tier(), api.auth.guest, api.auth.hr);
  // The server refuses an edit from anyone else, so do not offer the control.
  $('btn-add')?.classList.toggle('hidden', !canEdit());
  ui.renderBrent(state.brent, state.levels);
  ui.renderGeo(state.info?.geo_transmission, state.info?.portfolio || [], (t) => runCommand(`research ${t}`));
  buildRows();
  ui.renderTape(tapeItems());
}

function buildRows() {
  const rows = [];

  for (const p of state.portfolio) {
    const mp = p.my_position || {};
    const price = p.price === null || p.price === undefined ? null : Number(p.price);
    const stop = mp.stop_loss ?? null, trim = mp.trim_at ?? null;
    const st = ui.riskState(price, stop === null ? null : Number(stop), trim === null ? null : Number(trim));
    rows.push({
      sym: p.ticker, last: price, currency: p.currency,
      chg: mp.unrealized_pnl_pct ?? null,
      sig: st.label, dot: st.dot, held: true, sector: p.sector,
    });
  }

  const wl = state.info?.watchlist || {};
  for (const sym of Object.keys(wl)) {
    if (rows.some(r => r.sym === sym)) continue;
    rows.push({ sym, last: null, currency: null, chg: null, sig: 'WATCH', dot: 'amber', held: false });
  }
  state.rows = rows;
  ui.renderWatchlist(rows, (s) => runCommand(`research ${s}`), (s) => inspect(s),
    isVisitor() && api.auth.google ? 'Sign in to keep a watchlist here, or research any ticker now — try `quant AAPL`.'
    : isVisitor() ? 'The book is private. Research any ticker instead — try `quant AAPL`.'
                : isUser() ? 'Nothing here yet. Type `add AAPL` to follow a ticker, or add what you own under PROFILE.'
                : 'No instruments loaded.');
  ui.renderWatchFooter(rows, state.totals);
  loadSparklines();
  loadWatchPrices();
  loadMarketPrices();
}

/* Sparklines land after the table so rows appear immediately. Failures are
   silent — a row without a sparkline is still a complete row. */
function loadSparklines() {
  for (const r of state.rows) {
    if (!r.held) continue;
    api.getHistory(r.sym, '1mo')
      .then(h => {
        const v = (h.points || []).map(p => p.c);
        if (v.length > 1) ui.attachSparkline(r.sym, v, v[v.length - 1] >= v[0]);
      })
      .catch(() => {});
  }
}

/* Watchlist entries have no /api/portfolio row, so their price comes from the
   free quant endpoint — one call each, fired only once per session. */
let pricesFetched = false;
function loadWatchPrices() {
  if (pricesFetched) return;
  pricesFetched = true;
  for (const r of state.rows) {
    if (r.held || r.last !== null) continue;
    api.getQuant(r.sym)
      .then(d => {
        const price = d?.stock?.price;
        if (price === null || price === undefined) return;
        const row = state.rows.find(x => x.sym === r.sym);
        if (!row) return;
        row.last = Number(price);
        row.currency = d.stock.currency;
        ui.renderWatchlist(state.rows, (s) => runCommand(`research ${s}`), (s) => inspect(s));
        ui.renderWatchFooter(state.rows, state.totals);
        ui.renderTape(tapeItems());
      })
      .catch(() => {});
  }
}

/* Broad-market reference tickers (SPY/QQQ/DIA) for the tape — same one-shot
   free-quant pattern as loadWatchPrices() above, but writing to
   state.marketRows, never state.rows: these are display-only benchmarks,
   not the user's own holdings or watchlist, and must never affect the
   watchlist panel's counts or P&L total. inspect(sym) (wired via
   ui.wireTapeClicks in wire()) already renders a graceful "not held and
   not on the watchlist" overview for exactly this case — nothing new
   needed there. */
let marketPricesFetched = false;
function loadMarketPrices() {
  if (marketPricesFetched) return;
  marketPricesFetched = true;
  state.marketRows = MARKET_TICKERS.map(sym => ({ sym, last: null, currency: null, chg: null }));
  for (const sym of MARKET_TICKERS) {
    api.getQuant(sym)
      .then(d => {
        const price = d?.stock?.price;
        if (price === null || price === undefined) return;
        const row = state.marketRows.find(x => x.sym === sym);
        if (!row) return;
        row.last = Number(price);
        row.currency = d.stock.currency;
        ui.renderTape(tapeItems());
      })
      .catch(() => {});
  }
}

/* ── Tabs ────────────────────────────────────────────────────────────── */

function showTab(sym) {
  const tab = state.tabs.find(x => x.sym === sym);
  if (!tab) return;
  state.active = sym;
  ui.showPage(tab.page);
  paintChart();                   // it may have been drawn off screen, or in another colour
  ui.renderTabs(state.tabs, state.active, showTab, closeTab);
  ui.markSelected(sym);
  idleStatus('COMPLETE', 'ok');
}

/* The status line belongs to a run for as long as there is one. */
function idleStatus(text, kind) {
  if (state.busy) ui.setStatus('RUNNING', 'run');
  else ui.setStatus(text, kind);
}

/* Draws something that is not a tab: a view, the welcome or the command list. */
function newPage() {
  const page = el('div');
  ui.showPage(page);
  return page;
}

function closeTab(sym) {
  if (state.busy === sym) {
    ui.toast('This tab is still being written. Wait for it to finish, or press Stop.', 'warn'); return;
  }
  state.tabs = state.tabs.filter(t => t.sym !== sym);
  if (state.active === sym) {
    if (state.tabs.length) showTab(state.tabs[state.tabs.length - 1].sym);
    else { state.active = null; welcome(); idleStatus('READY'); }
  }
  ui.renderTabs(state.tabs, state.active, showTab, closeTab);
}

/* Opens a ticker's tab with an empty page. */
function openTab(sym) {
  // A new record each time, so whatever still loads for the old page stays there.
  const tab = { sym, page: newPage(), chart: null };
  const at = state.tabs.findIndex(t => t.sym === sym);
  if (at >= 0) state.tabs[at] = tab;
  else state.tabs.push(tab);
  if (state.tabs.length > 6) state.tabs.splice(state.tabs[0].sym === state.busy ? 1 : 0, 1);
  state.active = sym;
  // The output goes in the research pane, so the panel must say so.
  setViewChrome('research');
  ui.renderTabs(state.tabs, state.active, showTab, closeTab);
  ui.markSelected(sym);
  return tab;
}

/* ── Welcome / help ──────────────────────────────────────────────────── */

function welcome() {
  const o = newPage();
  ui.writeTitle(o, 'ARGUS://READY');
  const b = document.createElement('div');
  b.className = 'r-body';
  b.style.marginTop = '10px';
  b.innerHTML =
    `<p>Type <code>research &lt;SYM&gt;</code> for the full staged brief, or click any watchlist row.</p>
     <p><code>quant &lt;SYM&gt;</code> runs the free metrics only — no API spend.
        <code>help</code> lists every command.</p>
     <p class="dim">Alt-click a watchlist row (or press <code>i</code>) to open the inspector.</p>`;
  o.appendChild(b);

  /* Tier-aware footer. copy.js declared FRESHNESS_NOTE and guestAllowanceLine
     as belonging here, both modules imported them, and neither rendered them —
     so a guest learned what their key included only from the chip's tooltip or
     the cost modal, and nobody was told how fresh the data is. An unused
     import plus prose asserting it IS used is exactly the drift copy.js was
     created to prevent. */
  if (tier() === 'guest') {
    const g = el('p', 'dim');
    g.textContent = guestAllowanceLine(api.auth.guest);
    if (g.textContent) o.appendChild(g);
  }
  if (tier() === 'hr') {
    const h = el('p', 'dim');
    h.textContent = hrAllowanceLine(api.auth.hr);
    if (h.textContent) o.appendChild(h);
  }
  if (isUser()) {
    const u = el('p', 'dim');
    u.textContent = 'Your holdings, watchlist and research are private to your account.'
      + (state.selfKey ? '' : ' AI research runs on your own AI key — add it in ◈ CONFIG.');
    o.appendChild(u);
  }
  if (!isOwner()) {
    const f = el('p', 'ld-disc');
    f.textContent = FRESHNESS_NOTE;
    o.appendChild(f);
  }
}

function help() {
  const o = newPage();
  ui.writeTitle(o, 'ARGUS://COMMANDS');
  const rows = [
    ['research <SYM>', 'Full staged brief — quant, chart, then the paid AI modules behind a cost prompt.'],
    ['quant <SYM>', 'Fundamentals, quant grid and chart only. Always free.'],
    ['chart <SYM>', 'Price history with DCF, target, cost and stop reference lines.'],
    ['pos <SYM>', 'Open the position inspector.'],
    ['scan', 'Quant sweep across every holding. Free.'],
    ['brent', 'Brent framework detail and the current gate.'],
    ['add <SYM>', 'Add a ticker to your watchlist.'],
    ['rm <SYM>', 'Remove a ticker from your watchlist or holdings.'],
    ['portfolio', 'Invested, P&L, XIRR, weights and the analyst outlook.'],
    ['profile', 'Edit tailoring, positions, buy dates and watchlist.'],
    ['focus', 'Reading mode — hide the side panels. Esc restores.'],
    ['tour', 'Replay the 30-second orientation.'],
    ['request', 'Ask the owner to issue you a guest key.'],
    ['clear', 'Clear the output pane.'],
    ['help', 'This list.'],
  ];
  const b = document.createElement('div');
  b.className = 'r-body';
  b.style.marginTop = '10px';
  b.innerHTML = rows.map(([c, d]) =>
    `<div style="display:flex;gap:14px;margin-bottom:5px">
       <code style="min-width:130px;flex:0 0 130px">${c.replace(/</g, '&lt;')}</code>
       <span class="dim">${d}</span></div>`).join('');
  o.appendChild(b);
  idleStatus('READY');
}

/* ── Chart ───────────────────────────────────────────────────────────── */

function chartRefs(q, s) {
  const refs = [], mp = s.my_position || {};
  const add = (label, v, key) => {
    if (v === null || v === undefined) return;      // Number(null) is 0
    if (Number.isFinite(Number(v))) refs.push({ label, value: Number(v), key });
  };
  add('DCF', q.dcf_intrinsic_value, 'dcf');
  add('TARGET', s.analyst_target, 'target');
  add('COST', mp.avg_cost, 'cost');
  add('STOP', mp.stop_loss, 'stop');
  return refs;
}

function paintChart(tab = state.tabs.find(t => t.sym === state.active)) {
  const c = tab && tab.chart;
  if (c && c.history) drawChart(c.host, c.history, { refs: c.refs });
}

/* The price chart of one tab, with its own range buttons and lines. */
function addChart(tab, quant, stock) {
  const box = document.createElement('div');
  box.className = 'chart-box';
  box.innerHTML =
    `<div class="chart-hd">
       <span class="panel-h">PRICE://${tab.sym}</span>
       <div style="display:flex;align-items:center;gap:10px">
         <span id="chart-chg" class="dim tabnum" style="font-size:9px"></span>
         <div class="rng" role="group" aria-label="Chart range">
           ${['1mo', '6mo', '1y', '5y'].map(p =>
             `<button type="button" data-p="${p}"${p === state.period ? ' class="on"' : ''}>${p.toUpperCase()}</button>`).join('')}
         </div>
       </div>
     </div>
     <div id="chart" style="min-height:170px"></div>`;
  tab.chart = { host: box.querySelector('#chart'), chg: box.querySelector('#chart-chg'),
                refs: chartRefs(quant, stock), history: null };
  const buttons = box.querySelectorAll('.rng button');
  buttons.forEach(b => {
    b.onclick = () => {
      if (b.classList.contains('on')) return;
      buttons.forEach(x => x.classList.toggle('on', x === b));
      state.period = b.dataset.p;
      loadChart(tab, state.period);
    };
  });
  tab.page.appendChild(box);
  return loadChart(tab, state.period);
}

async function loadChart(tab, period) {
  const c = tab.chart;
  c.period = period;
  c.history = null;
  c.host.innerHTML = '<div class="chart-empty">Loading price history…</div>';
  try {
    const history = await api.getHistory(tab.sym, period);
    if (c.period !== period) return true;           // another range was picked meanwhile
    c.history = history;
    drawChart(c.host, history, { refs: c.refs });
    const v = history.change_pct;
    c.chg.textContent = v === null || v === undefined ? '' : `${ui.pct(v)} over period`;
    c.chg.className = `tabnum ${Number(v) >= 0 ? 'pos' : 'neg'}`;
    return true;
  } catch (err) {
    if (c.period === period) c.host.innerHTML = `<div class="chart-empty">${escapeHtml(err.message)}</div>`;
    return false;
  }
}

/* ── Free phase: fundamentals + quant + chart ────────────────────────── */

async function loadFree(tab, { withPipeline = true } = {}) {
  const { sym, page: o } = tab;
  ui.setStatus('RUNNING', 'run');

  let demo;
  const t0 = performance.now();
  try {
    demo = await api.getQuant(sym);
  } catch (err) {
    if (withPipeline) for (const s of ['fundamentals', 'quant', 'brent']) ui.pipeline.set(s, 'failed');
    ui.setStatus('ERROR', 'err');
    ui.toast(err.message, 'error');
    return false;
  }

  const s = demo.stock || {}, quant = demo.quant || {};

  /* An unknown symbol does not fail upstream — yfinance answers with a dict of
     nulls, so the API returns 200 and looks valid. A missing price is the only
     reliable "no such ticker" signal. */
  if (s.error || s.price === null || s.price === undefined) {
    if (withPipeline) for (const s of ['fundamentals', 'quant', 'brent']) ui.pipeline.set(s, 'failed');
    ui.setStatus('NO DATA', 'err');
    ui.toast(s.note || s.error || views.noPrice(sym), 'error', 9000);
    return false;
  }

  const ms = performance.now() - t0;
  if (withPipeline) {
    ui.pipeline.done('fundamentals', ms);
    ui.pipeline.done('quant', ms);
    ui.pipeline.done('brent', ms);
  }
  if (demo.brent) { state.brent = demo.brent; ui.renderBrent(demo.brent, state.levels); }

  // Identity line
  const id = document.createElement('div');
  id.className = 'r-body';
  id.style.marginTop = '10px';
  const bits = [];
  if (s.pct_from_52w_high !== null && s.pct_from_52w_high !== undefined)
    bits.push(`${ui.pct(s.pct_from_52w_high)} from 52w high`);
  if (s.market_cap) bits.push(`${ui.compact(s.market_cap, quant.currencies?.amounts)} cap`);
  if (s.analyst_rating) bits.push(String(s.analyst_rating).replace(/_/g, ' '));
  id.innerHTML =
    `<div style="display:flex;align-items:baseline;gap:12px;flex-wrap:wrap">
       <span style="font-size:22px;color:var(--white);font-weight:700" class="tabnum">${escapeHtml(ui.money(s.price, s.currency))}</span>
     </div>`;
  const nameLine = document.createElement('div');
  nameLine.className = 'dim';
  nameLine.style.marginTop = '2px';
  nameLine.textContent = [s.name || sym, ...bits].join('  ·  ');
  id.appendChild(nameLine);
  o.appendChild(id);

  ui.renderQuant(o, quant, s);

  if (withPipeline) ui.pipeline.set('history', 'running');
  const th = performance.now();
  const okc = await addChart(tab, quant, s);
  if (withPipeline) okc ? ui.pipeline.done('history', performance.now() - th)
                        : ui.pipeline.set('history', 'failed');

  loadExtras(sym, o, id);

  // Under the numbers, on every path. A reader who never triggers an AI stage
  // still needs to know what this output is and is not.
  const disc = document.createElement('p');
  disc.className = 'ld-disc';
  disc.textContent = DISCLAIMER;
  o.appendChild(disc);

  return true;
}

/* Earnings date and headlines. Free, and deliberately NOT awaited: they are not
   pipeline stages, and a slow or empty headline feed must never hold up the
   numbers or fail the run. Each removes its own placeholder on failure. */
function loadExtras(sym, o, ident) {
  api.getEarnings(sym).then(d => {
    if (!d || !d.next_earnings) return;
    const chip = document.createElement('span');
    chip.className = 'chip-earn';
    const days = Math.ceil((Date.parse(d.next_earnings) - Date.now()) / 864e5);
    chip.textContent = Number.isFinite(days) && days >= 0 && days <= 21
      ? `NEXT EARNINGS ${d.next_earnings} · ${days}D`
      : `NEXT EARNINGS ${d.next_earnings}`;
    ident.appendChild(chip);
  }).catch(() => { /* a missing date is normal, not an error */ });

  const box = document.createElement('div');
  o.appendChild(box);
  api.getNews(sym).then(d => ui.renderNews(box, d && d.items)).catch(() => box.remove());
}

/* ── Staged research ─────────────────────────────────────────────────── */

const AI_MODULES = [
  ['report', 'RESEARCH BRIEF'],
  ['context', 'COMPANY CONTEXT'],
  ['policy', 'POLITICIAN & GOVERNMENT TRADES'],
  ['patterns', 'HIDDEN PATTERNS'],
];

/* The note shown where the AI stages would have run. Two different situations,
   two different sentences — "add a key" is wrong advice for a guest who has one
   and has already used it. */
function aiLockedNote(spent, spentHr) {
  const n = document.createElement('div');
  n.className = 'r-body';
  n.style.marginTop = '14px';

  const p = document.createElement('p');
  p.className = 'dim';
  p.textContent = spentHr
    ? 'Your five preview research runs are used. Quant, charts, history, news '
      + 'and the whole portfolio stay free and unlimited.'
    : spent
    ? 'Your included deep dive is complete. Quant, charts, history and news stay '
      + 'free and unlimited until your key expires.'
    : isUser()
    ? 'AI research on your account runs on your own AI key. A Groq key is free; Gemini and '
      + 'Perplexity need a funded account.'
    : 'AI research is locked. Live web research, politician-trade disclosure, '
      + 'cross-source patterns and the final verdict need a key.';
  n.appendChild(p);

  if (isUser()) {
    const add = document.createElement('button');
    add.className = 'btn'; add.type = 'button'; add.textContent = 'ADD MY AI KEY';
    add.style.marginTop = '12px';
    add.onclick = openConfig;
    n.appendChild(add);
  } else if (!spent && !spentHr && !isOwner()) {
    const row = document.createElement('div');
    row.className = 'ld-actions';
    row.style.cssText = 'max-width:320px;margin-top:12px';
    const a = document.createElement('button');
    a.className = 'btn'; a.type = 'button'; a.textContent = 'REQUEST ACCESS';
    a.onclick = () => openLanding('request');
    const b = document.createElement('button');
    b.className = 'btn-g'; b.type = 'button'; b.textContent = 'I HAVE A KEY';
    b.onclick = () => openLanding('unlock');
    row.append(a, b);
    n.appendChild(row);
  }

  return n;
}

/* Mark every stage after the one that failed, so a halted run reads as halted
   rather than as four stages that mysteriously never started. */
/* What each stage has returned, per ticker. A guest who stops and starts again is
   not given a stage twice, and the verdict needs its text. In memory only. */
const kept = {};

function markRemainingLocked(failedKey, why) {
  if (state.run) state.run.labelled = true;   // so "skipped" does not paint over `why`
  let seen = false;
  for (const [k] of AI_MODULES) {
    if (k === failedKey) { seen = true; continue; }
    if (seen) ui.pipeline.set(k, 'locked', why);
  }
  ui.pipeline.set('synthesis', 'locked', why);
}

/* Re-read the allowance from the server and repaint the chip. The server is
   authoritative about what has been spent; the cached copy is only for display.

   Also the single place that notices an HR run has just completed and
   reacts — every code path that could have consumed an HR run-unit already
   calls this (the error branches below, and the staged pipeline's own
   `finally`), so wiring the announcement in here means no call site has to
   remember to check separately. `prevUsed` is captured from the CACHED
   count before the network round trip, which is what makes two refreshTier()
   calls in quick succession self-correcting rather than double-announcing:
   the first call's refresh already advances the cache, so a second call's
   `prevUsed` already reflects it and sees no further change. */
async function refreshTier() {
  const prevHrUsed = tier() === 'hr' ? (api.auth.hr?.runs_used ?? 0) : null;
  try {
    await api.auth.refresh();
    ui.renderKeyState(tier(), api.auth.guest, api.auth.hr);
    if (prevHrUsed !== null && tier() === 'hr') {
      await announceHrRunIfNew(prevHrUsed, api.auth.hr);
    }
  } catch { /* display only — a failure here changes no entitlement */ }
}

/* Takes the book off the page and out of memory, keeping only the run just
   made. The session is already gone, so paintAll() draws a visitor's page. */
function forgetBook() {
  state.tabs = state.tabs.filter(t => t.sym === state.busy);

  state.info = null;
  state.portfolio = [];
  state.totals = null;
  state.profile = null;
  ui.setGeoPriority([]);
  ui.closeInspector();
  $('insp-title').textContent = 'INSPECTOR://—';
  $('insp-body').textContent = '';
  paintAll();

  setViewChrome('research');
  if (state.tabs.length) showTab(state.tabs[0].sym);
  else { state.active = null; ui.renderTabs([], null); welcome(); }
}

/* used <= prevUsed covers both "nothing new" (a failed/skipped stage, or a
   duplicate refreshTier() call — see above) and "a refund put it back below
   where it was" (an already-billed run's mid-flight failure never refunds,
   so this only ever fires for the free-failure case, same as a guest's
   equivalent). Neither is a completed run, so neither announces anything. */
async function announceHrRunIfNew(prevUsed, hr) {
  if (!hr) return;
  const used = hr.runs_used ?? prevUsed;
  if (used <= prevUsed) return;

  if (hr.exhausted || used >= (hr.runs_total || 5)) {
    await ui.showHrFarewell();
    const done = await api.auth.signOut();
    // No reload: the result of this run is still to be read.
    forgetBook();
    ui.toast(done ? 'Signed out — thanks again for taking a look.'
                  : 'Could not confirm sign-out — the server did not respond. Close this browser to be safe.',
             done ? 'success' : 'warn', done ? 4000 : 9000);
    return;
  }
  const msg = hrRunToast(used);
  if (msg) ui.toast(msg, 'info', 7000);
}

async function research(rawSym, { paid = true, question } = {}) {
  if (state.busy) { ui.toast('A run is already in flight.', 'warn'); return; }

  const sym = String(rawSym || '').trim().toUpperCase().replace(/[^A-Z0-9.=-]/g, '');
  if (!sym) { ui.toast('Usage: research <SYM>', 'warn'); return; }

  state.busy = sym;
  $('btn-exec').disabled = true;
  const started = performance.now();
  // "Can this caller run paid AI?" is no longer "do they hold a session" — a
  // guest holds one and may still have nothing left to spend, and neither
  // does the HR preview key once its 5 runs are gone. A self-key visitor
  // holds no session at all and is still a yes: state.selfKey is a FOURTH,
  // independent way to reach this, orthogonal to tier().
  const spent      = tier() === 'guest' && api.auth.divesLeft() <= 0;
  const spentHr    = tier() === 'hr' && api.auth.runsLeft() <= 0;
  const ownKey     = state.selfKey;      // unlocking clears it; this run goes on with it
  const hasSelfKey = !!ownKey;
  // A customer holds a session too, but it carries no research on the owner's key.
  const hasKey     = (api.auth.has() && !isUser() && !spent && !spentHr) || hasSelfKey;

  const tab = openTab(sym), o = tab.page;
  // A question only narrows the report module's own prompt — context,
  // policy, patterns and synthesis still run (and cost) exactly as before,
  // so the title stays 'STAGED RESEARCH' rather than implying a cheaper or
  // narrower run. The echoed line below is what confirms the question
  // itself was actually captured.
  ui.writeTitle(o, `ARGUS://${sym} · ${paid ? 'STAGED RESEARCH' : 'QUANT ONLY'}`);
  if (question) ui.writeLine(o, `❯ ${question}`, 'dim');
  ui.pipeline.mount(o, !hasKey);
  if (!paid) for (const [k] of AI_MODULES) ui.pipeline.set(k, 'skipped');
  if (!paid) ui.pipeline.set('synthesis', 'skipped');

  ui.pipeline.set('fundamentals', 'running');
  ui.pipeline.set('quant', 'running');
  ui.pipeline.set('brent', 'running');

  try {
    const ok = await loadFree(tab);
    if (!ok) return;

    if (!paid) { ui.setStatus('COMPLETE', 'ok'); return; }

    if (!hasKey) {
      ui.setStatus('QUANT ONLY', 'ok');
      if (spent || spentHr) for (const [k] of AI_MODULES) ui.pipeline.set(k, 'locked', 'allowance used');
      o.appendChild(aiLockedNote(spent, spentHr));
      return;
    }

    /* A self-key visitor is a completely separate path from here on — one
       one-shot call (report + bull/bear), not the 4-module + synthesis
       pipeline the owner/guest path below runs. No session, no allowance,
       no ticker-binding to check — those all belong to the guest-budget
       system this caller was never part of. */
    if (hasSelfKey) {
      await runSelfKeyResearch(sym, question, o, ownKey);
      return;
    }

    /* A dive that cannot finish before the key dies spends the owner's money
       for a partial result and leaves the guest with nothing to show. Refuse
       to start rather than fail three stages in; the server re-checks anyway. */
    if (tier() === 'guest') {
      const only = api.auth.guest?.dive_ticker;
      if (only && only !== sym) {
        ui.setStatus('QUANT ONLY', 'ok');
        ui.toast(`Your guest key's deep dive is on ${only}. Quant, chart and news are free for any ticker.`,
                 'warn', 8000);
        for (const [k] of [...AI_MODULES, ['synthesis']]) ui.pipeline.set(k, 'locked', `${only} only`);
        return;
      }
      const hrs = api.auth.hoursLeft();
      if (hrs !== null && hrs < 0.75) {
        ui.setStatus('QUANT ONLY', 'ok');
        ui.toast('Your guest key expires in under 45 minutes — not enough time to '
               + 'finish a full dive. Ask the owner for a fresh key.', 'warn', 8000);
        for (const [k] of AI_MODULES) ui.pipeline.set(k, 'locked', 'key expiring');
        ui.pipeline.set('synthesis', 'locked', 'key expiring');
        return;
      }
    }

    const sel = await ui.showCostModal(sym, state.provider, {
      tier: tier(),
      guest: api.auth.guest,
      hr: api.auth.hr,
    });
    if (!sel) {
      for (const [k] of AI_MODULES) ui.pipeline.set(k, 'skipped');
      ui.pipeline.set('synthesis', 'skipped');
      ui.setStatus('QUANT ONLY', 'ok');
      ui.toast('AI stages skipped — quant, chart and P&L are loaded.', 'info');
      return;
    }
    for (const [k] of AI_MODULES) if (!sel[k]) ui.pipeline.set(k, 'skipped');
    if (!sel.synthesis) ui.pipeline.set('synthesis', 'skipped');

    const controller = new AbortController();
    state.run = { controller, cancelled: false };
    $('btn-stop').classList.remove('hidden');

    const texts = {};
    const show = (label, text) => {
      o.appendChild(Object.assign(document.createElement('div'), { className: 'r-head', textContent: label }));
      return typeBlock(o, text);
    };
    for (const [key, label] of AI_MODULES) {
      if (!sel[key]) continue;
      if (state.run.cancelled) { if (!state.run.labelled) ui.pipeline.set(key, 'skipped'); continue; }

      ui.pipeline.set(key, 'running');
      const t = performance.now();
      try {
        const data = await api.getResearchModule(sym, key, {
          question: key === 'report' ? question : undefined,
          signal: controller.signal,
        });
        texts[key] = data.output || '';
        (kept[sym] ??= {})[key] = texts[key];
        ui.pipeline.done(key, performance.now() - t);
        await show(`${label}${data.provider === 'groq' ? '  ·  GROQ · NO LIVE WEB' : ''}`, texts[key]);
      } catch (err) {
        /* Most kinds below are TERMINAL for the whole run, not per-stage
           hiccups, and each sets state.run.cancelled. Without that the loop
           treats a denial like a flaky upstream and carries on to the next
           module — four more paid requests that cannot possibly succeed, four
           more red toasts, and the rate bucket burned. The two exceptions are
           'stage' and the generic fallback, which are genuinely per-stage. */
        if (err.kind === 'aborted') { ui.pipeline.set(key, 'cancelled'); state.run.cancelled = true; }

        /* One stage of the dive was already claimed by an earlier run. The
           rest are still theirs, so skip this one and carry on — halting here
           is what stranded the remaining stages. */
        else if (err.kind === 'stage') {
          const earlier = kept[sym]?.[key];
          ui.pipeline.set(key, earlier ? 'done' : 'skipped', 'already run');
          refreshTier();
          if (earlier) { texts[key] = earlier; await show(`${label}  ·  FROM YOUR EARLIER RUN`, earlier); }
        }
        /* The provider itself is down. Every remaining stage would call the
           same one, so stop — and say so plainly rather than blaming the
           stage. Anything refused before billing has already been refunded
           server-side, so a guest's allowance survives this. */
        else if (err.kind === 'provider') {
          ui.pipeline.set(key, 'failed');
          state.run.cancelled = true;
          ui.toast(err.message, 'error', 9000);
          markRemainingLocked(key, api.isNoPrice(err) ? 'not run' : 'provider down');
          refreshTier();
        }
        else if (err.kind === 'budget' || err.kind === 'bound') {
          ui.pipeline.set(key, 'failed');
          state.run.cancelled = true;
          ui.toast(err.message, 'warn', 9000);
          markRemainingLocked(key, err.kind === 'budget' ? 'allowance used' : 'wrong ticker');
          refreshTier();
        }
        else if (err.kind === 'expired') {
          // endSession() is already taking the page to the landing.
          ui.pipeline.set(key, 'failed');
          state.run.cancelled = true;
          markRemainingLocked(key, 'key expired');
        }
        else if (err.kind === 'forbidden') {
          ui.pipeline.set(key, 'failed');
          state.run.cancelled = true;
          ui.toast(err.message, 'warn', 8000);
          markRemainingLocked(key, 'owner only');
        }
        else if (err.kind === 'unauthorized') {
          ui.pipeline.set(key, 'failed');
          state.run.cancelled = true;
          ui.toast(err.message, 'error');
          // openConfig() is the OWNER's re-unlock path. For anyone else it
          // opens a dialog demanding AGENT_SECRET, which a guest or visitor
          // cannot possibly supply.
          if (isOwner()) openConfig();
          else openLanding(tier() === 'guest' ? 'request' : 'unlock');
        } else {
          ui.pipeline.set(key, 'failed');
          ui.toast(`${key}: ${err.message}`, 'warn');
        }
      }
    }

    const any = Object.values(texts).some(Boolean);
    if (sel.synthesis && !state.run.cancelled && any) {
      ui.pipeline.set('synthesis', 'running');
      const t = performance.now();
      try {
        const res = await api.postSynthesis(sym, {
          report: texts.report || '', context: texts.context || '',
          policy: texts.policy || '', patterns: texts.patterns || '',
        }, { signal: controller.signal });

        ui.renderVerdict(o, res.synthesis);
        if (res.bull_case || res.bear_case) {
          o.appendChild(Object.assign(document.createElement('div'),
            { className: 'r-head', textContent: 'BULL vs BEAR' }));
          const grid = document.createElement('div');
          grid.style.cssText = 'display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px';
          for (const [txt, cls, lbl] of [[res.bull_case, 'green', '▲ BULL'], [res.bear_case, 'red', '▼ BEAR']]) {
            const c = document.createElement('div');
            c.style.cssText = `border:1px solid var(--border);border-left:2px solid var(--${cls});padding:9px;background:var(--bg-panel)`;
            c.innerHTML = `<div style="font-size:8px;letter-spacing:.1em;color:var(--${cls});margin-bottom:6px">${lbl}</div>`;
            const b = document.createElement('div');
            b.className = 'r-body';
            b.innerHTML = renderMarkdown(txt || '');
            c.appendChild(b);
            grid.appendChild(c);
          }
          o.appendChild(grid);
          if (window.matchMedia('(max-width:820px)').matches) grid.style.gridTemplateColumns = '1fr';
        }
        ui.pipeline.done('synthesis', performance.now() - t);
      } catch (err) {
        ui.pipeline.set('synthesis', err.kind === 'aborted' ? 'cancelled' : 'failed');
        if (err.kind !== 'aborted') ui.toast(`synthesis: ${err.message}`, 'warn');
      }
    } else if (sel.synthesis && !state.run.labelled) {
      ui.pipeline.set('synthesis', 'skipped');
    }

    ui.setStatus(state.run.cancelled ? 'STOPPED' : 'COMPLETE', state.run.cancelled ? 'err' : 'ok');
  } finally {
    // Also on the happy path. refreshTier() was wired only into the error
    // branches, so after a COMPLETED dive the cached allowance still read 0/5:
    // the chip kept saying "1 DIVE", and the next `research` passed the spent
    // check and showed the full confirmation modal for a dive that then 409'd
    // on every stage. The client had the data to prevent that. Same for 'hr' —
    // refreshTier() is also what notices a newly-completed run and fires the
    // counter toast / farewell, see its own comment.
    if (tier() === 'guest' || tier() === 'hr') await refreshTier();
    $('btn-stop').classList.add('hidden');
    const secs = ((performance.now() - started) / 1000).toFixed(1);
    ui.writeLine(o, `— run complete in ${secs}s —`, 'dim');
    state.run = null;
    state.busy = null;
    $('btn-exec').disabled = false;
  }
}

/* A visitor's own key, the SAME 4-module + synthesis staged pipeline
   research() runs for owner/guest below — à-la-carte module selection via
   ui.showCostModal's owner-style branch, one call per module against
   /api/byok/{ticker}/{module} instead of the session-gated routes.

   Deliberately its own loop rather than a branch inside the main one:
   several of that loop's error kinds (budget/bound/stage/expired) are
   guest-allowance concepts with no meaning for a caller who has no
   allowance at all — reusing it risks one of those firing for the wrong
   reason instead of just not existing here. state.run/$('btn-stop') are
   still wired the same way so Stop and the outer finally in research()
   (state.busy, the exec button, the "run complete" line) work identically
   for both paths without needing to know which one ran. */
async function runSelfKeyResearch(sym, question, o, { provider, key }) {
  const providerLabel = provider.toUpperCase();

  // tier: 'owner' selects showCostModal's à-la-carte UX (per-module
  // checkboxes, live running total) — it is a UI-mode selector on that
  // function, not a claim about who this caller is. `provider` here is
  // THIS visitor's chosen provider, deliberately not state.provider (the
  // OPERATOR's configured one) — the modal's Groq/Perplexity note must
  // describe the key actually paying for the run.
  const signedIn = api.auth.has();
  const sel = await ui.showCostModal(sym, provider, { tier: 'owner', ownKey: true });
  if (!sel) {
    for (const [k] of AI_MODULES) ui.pipeline.set(k, 'skipped');
    ui.pipeline.set('synthesis', 'skipped');
    ui.setStatus('QUANT ONLY', 'ok');
    ui.toast('AI stages skipped — quant, chart and P&L are loaded.', 'info');
    return;
  }
  for (const [k] of AI_MODULES) if (!sel[k]) ui.pipeline.set(k, 'skipped');
  if (!sel.synthesis) ui.pipeline.set('synthesis', 'skipped');

  // A customer's run needs no session on the server, so before spending their
  // key, ask whether theirs ended while the dialog was open.
  if (signedIn && !await api.auth.refresh()) return;
  if (endingSession) return;

  const controller = new AbortController();
  state.run = { controller, cancelled: false };
  $('btn-stop').classList.remove('hidden');

  const texts = {};
  for (const [modKey, label] of AI_MODULES) {
    if (!sel[modKey]) continue;
    if (state.run.cancelled) { if (!state.run.labelled) ui.pipeline.set(modKey, 'skipped'); continue; }

    ui.pipeline.set(modKey, 'running');
    const t = performance.now();
    try {
      const data = await api.getByokResearchModule(sym, provider, key, modKey, {
        question: modKey === 'report' ? question : undefined,
        signal: controller.signal,
      });
      texts[modKey] = data.output || '';
      ui.pipeline.done(modKey, performance.now() - t);

      const head = document.createElement('div');
      head.className = 'r-head';
      head.textContent = `${label}  ·  YOUR ${providerLabel} KEY`
        + (data.provider === 'groq' ? ' · NO LIVE WEB' : '');
      o.appendChild(head);
      await typeBlock(o, data.output || '');
    } catch (err) {
      if (err.kind === 'aborted') {
        ui.pipeline.set(modKey, 'cancelled');
        state.run.cancelled = true;
      } else if (err.kind === 'expired') {
        ui.pipeline.set(modKey, 'failed');
        state.run.cancelled = true;
        markRemainingLocked(modKey, 'signed out');   // endSession() does the rest
      } else if (err.status === 403) {
        // ALLOW_BYOK_VISITORS got turned off mid-run, or never was on —
        // every remaining stage would hit the identical refusal.
        ui.pipeline.set(modKey, 'failed');
        state.run.cancelled = true;
        ui.toast('This ARGUS instance has not turned on self-funded research.', 'warn', 8000);
        markRemainingLocked(modKey, 'not enabled');
      } else if (err.status === 400) {
        // A malformed key (soft_validate catches it before any provider
        // call) fails identically on every remaining stage — stop rather
        // than burn four more round trips proving it again.
        ui.pipeline.set(modKey, 'failed');
        state.run.cancelled = true;
        ui.toast(err.message || 'That key was rejected — check you copied it correctly.', 'error', 8000);
        markRemainingLocked(modKey, 'key rejected');
      } else if (err.kind === 'provider') {
        // A 502 provider_unavailable — the key passed soft_validate's format
        // check and something went wrong only once it reached the provider.
        // Deliberately NOT worded as "your key was rejected" any more: that
        // is only one of the things this branch catches, and asserting it
        // sent a real user through two good keys chasing what was actually a
        // wrong model id in _GEMINI_MAIN. The server already names the real
        // cause (_PROVIDER_REASON_TEXT, which says outright when the fault is
        // this server's rather than the caller's) — show that and nothing on
        // top of it, per the same rule the quant cards follow: the layer that
        // knows which branch it took is the only layer allowed to say.
        ui.pipeline.set(modKey, 'failed');
        state.run.cancelled = true;
        ui.toast(err.message || 'The provider call failed.', 'error', 8000);
        markRemainingLocked(modKey, api.isNoPrice(err) ? 'not run' : 'stopped');
      } else {
        ui.pipeline.set(modKey, 'failed');
        ui.toast(`${modKey}: ${err.message}`, 'warn');
      }
    }
  }

  const any = Object.values(texts).some(Boolean);
  if (sel.synthesis && !state.run.cancelled && any) {
    ui.pipeline.set('synthesis', 'running');
    const t = performance.now();
    try {
      const res = await api.postByokSynthesis(sym, provider, key, {
        report: texts.report || '', context: texts.context || '',
        policy: texts.policy || '', patterns: texts.patterns || '',
      }, { signal: controller.signal });

      // An anonymous run is saved nowhere else. A customer's is already in
      // their account, which is where showHistory() reads it from.
      if (!isUser()) saveLocalHistory(sym, 'synthesis', res);

      ui.renderVerdict(o, res.synthesis);
      if (res.bull_case || res.bear_case) {
        o.appendChild(Object.assign(document.createElement('div'),
          { className: 'r-head', textContent: 'BULL vs BEAR' }));
        const grid = document.createElement('div');
        grid.style.cssText = 'display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px';
        for (const [txt, cls, lbl] of [[res.bull_case, 'green', '▲ BULL'], [res.bear_case, 'red', '▼ BEAR']]) {
          const c = document.createElement('div');
          c.style.cssText = `border:1px solid var(--border);border-left:2px solid var(--${cls});padding:9px;background:var(--bg-panel)`;
          c.innerHTML = `<div style="font-size:8px;letter-spacing:.1em;color:var(--${cls});margin-bottom:6px">${lbl}</div>`;
          const b = document.createElement('div');
          b.className = 'r-body';
          b.innerHTML = renderMarkdown(txt || '');
          c.appendChild(b);
          grid.appendChild(c);
        }
        o.appendChild(grid);
        if (window.matchMedia('(max-width:820px)').matches) grid.style.gridTemplateColumns = '1fr';
      }
      ui.pipeline.done('synthesis', performance.now() - t);
    } catch (err) {
      ui.pipeline.set('synthesis', err.kind === 'aborted' ? 'cancelled' : 'failed');
      if (err.kind !== 'aborted') ui.toast(`synthesis: ${err.message}`, 'warn');
    }
  } else if (sel.synthesis && !state.run.labelled) {
    ui.pipeline.set('synthesis', 'skipped');
  }

  ui.setStatus(state.run.cancelled ? 'STOPPED' : 'COMPLETE', state.run.cancelled ? 'err' : 'ok');
}

/* Model Court — Perplexity and Gemini, run in parallel on the caller's own
   two keys, compared. Gated to a real session (owner or guest) before the
   key-entry modal even opens — decided explicitly in chat as the interim
   access boundary; a real paid-membership gate was requested for later,
   not built here. Neither key this modal collects is ever stored: they
   live only as local variables for the one request that uses them. */
async function runModelCourt(sym) {
  if (state.busy) { ui.toast('A run is already in flight.', 'warn'); return; }
  if (isVisitor()) {
    ui.toast(api.auth.google
      ? 'Sign in first — Model Court is part of an account.'
      : 'Model Court needs an unlocked session — the owner\'s key, or a guest key. '
        + 'Type `request` to ask the owner for access.', 'warn', 7000);
    return;
  }
  // The HR budget (unlike a guest's, which never touches Model Court at all)
  // does gate this — check before the key modal even opens, same reasoning
  // as the guest 45-min-left check in research(): a doomed call should never
  // reach the point of asking for confirmation.
  if (tier() === 'hr' && api.auth.runsLeft() <= 0) {
    ui.toast('Your five preview research runs are used — everything free stays open.',
             'warn', 7000);
    return;
  }

  // Owner-and-HR: which providers are already configured server-side (◈
  // CONFIG), so showModelCourtKeys can skip asking for a key it can already
  // fall back to (api_model_court's own owner-and-HR fallback — see
  // api.py). Never sent for a real guest — state.health.checks is read
  // regardless, but showModelCourtKeys only consults `configured` when its
  // second argument is true, and a real guest never sets it.
  const configured = {
    perplexity: !!state.health?.checks?.perplexity_key,
    gemini: !!state.health?.checks?.gemini_key,
  };
  const keys = await ui.showModelCourtKeys(sym, tier(), configured);
  if (!keys) return;

  state.busy = sym;
  $('btn-exec').disabled = true;
  const started = performance.now();

  const tab = openTab(sym), o = tab.page;
  ui.writeTitle(o, `ARGUS://${sym} · MODEL COURT`);

  try {
    const ok = await loadFree(tab, { withPipeline: false });
    if (!ok) return;

    const mode = keys.providerMode || 'both';
    const runningLine = mode === 'both' ? 'Running Perplexity + Gemini in parallel…'
                       : mode === 'perplexity' ? 'Running Perplexity…' : 'Running Gemini…';
    ui.writeLine(o, runningLine, 'dim');
    const res = await api.runModelCourt(sym, keys.perplexityKey, keys.geminiKey,
                                         { providerMode: mode });

    // Same shape per section: a heading, then either the real output or a
    // plain failure/unavailable line — never both, never neither. A
    // provider not requested this run (single-provider mode) gets no
    // section at all rather than a misleading "failed" line for something
    // that was never asked to run.
    const section = (label) => {
      o.appendChild(Object.assign(document.createElement('div'),
        { className: 'r-head', textContent: label }));
    };
    const failLine = (text, dim) => {
      const p = document.createElement('p');
      p.className = dim ? 'r-body dim' : 'r-body';
      p.textContent = text;
      o.appendChild(p);
    };

    // Master analysis leads. It is the thing the reader acts on; the two
    // briefs underneath are the audit trail for it — worth keeping (you can
    // always check what each search actually claimed) but not worth reading
    // first. Single-provider mode never produces one (run_model_court gates
    // it on provider_mode == 'both'), and its note says so plainly, so a
    // heading over that note would just repeat itself.
    if (mode === 'both') {
      section('MASTER ANALYSIS');
      if (res.analysis) await typeBlock(o, res.analysis);
      else failLine(res.analysis_note || 'Master analysis unavailable.', true);
    }

    if (res.perplexity) {
      section('PERPLEXITY · SOURCE BRIEF');
      if (res.perplexity.error) failLine(`Failed: ${res.perplexity.error}`);
      else await typeBlock(o, res.perplexity.report || '');
    }

    if (res.gemini) {
      section('GEMINI · SOURCE BRIEF');
      if (res.gemini.error) failLine(`Failed: ${res.gemini.error}`);
      else await typeBlock(o, res.gemini.report || '');
    }

    const ranOk = mode === 'both' ? !!res.analysis
                : mode === 'perplexity' ? !res.perplexity?.error
                : !res.gemini?.error;
    ui.setStatus(ranOk ? 'COMPLETE' : 'PARTIAL', ranOk ? 'ok' : 'err');
  } catch (err) {
    ui.setStatus('FAILED', 'err');
    ui.toast(err.message || 'Model Court failed.', 'error', 8000);
  } finally {
    // Same reason as research()'s own finally: an HR call here can have
    // consumed a run unit (api_model_court's 'court' budget check) even on
    // a partial or failed result, so the allowance is re-read and the
    // counter/farewell announced unconditionally, not only on success.
    if (tier() === 'hr') await refreshTier();
    const secs = ((performance.now() - started) / 1000).toFixed(1);
    ui.writeLine(o, `— run complete in ${secs}s —`, 'dim');
    state.busy = null;
    $('btn-exec').disabled = false;
  }
}

const HIST_MODE_LABEL = { full: 'FULL REPORT', synthesis: 'STAGED VERDICT', model_court: 'MODEL COURT' };

/* Recall list for a ticker's saved research. Owner/guest read the server
   (store.research_runs, via api.getResearchHistory); a self-key visitor —
   the only tier that ever has anything to recall with no session — reads
   its own localStorage cache instead. A plain visitor or guest with no
   self-key and nothing saved yet just sees the empty state; there is no
   third source to check. */
async function showHistory(rawSym) {
  if (state.busy) { ui.toast('A run is already in flight.', 'warn'); return; }
  const sym = String(rawSym || '').trim().toUpperCase().replace(/[^A-Z0-9.=-]/g, '');
  if (!sym) { ui.toast('Usage: history <SYM>', 'warn'); return; }

  const o = openTab(sym).page;
  ui.writeTitle(o, `ARGUS://${sym} · HISTORY`);

  let runs;
  if (!isVisitor()) {
    try {
      runs = (await api.getResearchHistory(sym)).runs || [];
    } catch (err) {
      ui.toast(err.message || 'Could not load history.', 'error');
      return;
    }
  } else {
    runs = loadLocalHistory(sym);
  }

  if (!runs.length) {
    ui.writeLine(o, `No saved research for ${sym} yet — run \`research ${sym}\` or `
               + `\`court ${sym}\` first.`, 'dim');
    return;
  }

  const list = document.createElement('div');
  list.className = 'hist-list';
  const detail = document.createElement('div');
  detail.className = 'hist-detail';

  const renderDetail = (run) => {
    detail.innerHTML = '';
    const p = run.payload || {};
    const section = (label) => detail.appendChild(Object.assign(
      document.createElement('div'), { className: 'r-head', textContent: label }));
    const body = (text) => {
      const b = document.createElement('div');
      b.className = 'r-body';
      b.innerHTML = renderMarkdown(text || '(not available)');
      detail.appendChild(b);
    };

    if (run.mode === 'synthesis') {
      ui.renderVerdict(detail, p.synthesis || '');
    } else if (run.mode === 'full') {
      section('REPORT');
      body(p.report);
    } else if (run.mode === 'model_court') {
      // Older saved runs predate provider_mode and are always 'both' in
      // effect — default to it so history from before this field existed
      // still renders both sections, same as it always has.
      const pmode = p.provider_mode || 'both';
      // `analysis` replaced `comparison` when the third call stopped being a
      // document diff and became the investment analysis. Rows saved before
      // that rename still carry the old keys, so read either — a recall list
      // that silently blanked older runs would be worse than the rename.
      const master = p.analysis || p.analysis_note || p.comparison || p.comparison_note;
      if (pmode === 'both') { section('MASTER ANALYSIS'); body(master); }
      if (p.perplexity) { section('PERPLEXITY · SOURCE BRIEF'); body(p.perplexity.report); }
      if (p.gemini)     { section('GEMINI · SOURCE BRIEF');     body(p.gemini.report); }
    } else {
      body('');
    }
  };

  runs.forEach((run, i) => {
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'btn-g hist-row';
    row.style.cssText = 'display:block;width:100%;text-align:left;margin-bottom:4px;padding:8px 10px';
    const when = new Date(run.created_at).toLocaleString();
    row.textContent = `${HIST_MODE_LABEL[run.mode] || run.mode} — ${when}`;
    row.onclick = () => {
      list.querySelectorAll('.hist-row').forEach(n => n.classList.remove('on'));
      row.classList.add('on');
      renderDetail(run);
    };
    list.appendChild(row);
    if (i === 0) { row.classList.add('on'); renderDetail(run); }
  });

  o.append(list, detail);
}

/* Typewriter that can be interrupted by Stop. */
function typeBlock(container, markdown) {
  /* Belt-and-braces: the reveal is decoration on a paid pipeline, so it
     resolves at most once and is force-completed after a ceiling no matter
     what. A stalled animation must never strand a run that already spent
     money — that is exactly what a background-tab setTimeout clamp did. */
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => { if (!settled) { settled = true; state.cancelType = null; resolve(); } };
    const cancel = ui.typeHTML(container, renderMarkdown(markdown), finish);
    state.cancelType = () => { cancel(); finish(); };
    setTimeout(() => { if (!settled) { cancel(); finish(); } }, 8000);
  });
}

/* ── Scan ────────────────────────────────────────────────────────────── */

async function scan() {
  if (state.busy) { ui.toast('A run is already in flight.', 'warn'); return; }
  state.busy = 'SCAN';
  $('btn-exec').disabled = true;
  ui.setStatus('SCANNING', 'run');

  const o = openTab('SCAN').page;
  ui.writeTitle(o, 'ARGUS://SCAN · ALL HOLDINGS');
  ui.writeLine(o, 'Free quant sweep — no API spend.', 'dim');

  const held = state.rows.filter(r => r.held);
  for (const r of held) {
    const line = document.createElement('div');
    line.className = 'pl run';
    line.innerHTML = `<span class="ic spin">◐</span><span class="nm">${r.sym}</span><span class="mt">…</span>`;
    o.appendChild(line);
    ui.follow(o);
    try {
      const d = await api.getQuant(r.sym);
      const q = d.quant || {}, s = d.stock || {};
      const up = q.dcf_upside_pct;
      const flags = (q.quant_flags || []).length;
      line.className = 'pl done';
      line.innerHTML =
        `<span class="ic">✓</span><span class="nm">${r.sym}  ` +
        `<span class="dim">${escapeHtml(ui.money(s.price, s.currency))} · ` +
        `DCF ${up === null || up === undefined ? 'n/a' : ui.pct(up)} · ${flags} flags</span></span>` +
        `<span class="mt ${r.chg >= 0 ? 'pos' : 'neg'}">${ui.pct(r.chg)}</span>`;
    } catch (err) {
      line.className = 'pl fail';
      line.innerHTML = `<span class="ic">✕</span><span class="nm">${r.sym}</span><span class="mt">${escapeHtml(err.message)}</span>`;
    }
  }

  ui.writeLine(o, '— scan complete —', 'dim');
  ui.setStatus('COMPLETE', 'ok');
  state.busy = null;
  $('btn-exec').disabled = false;
}

/* ── Brent detail ────────────────────────────────────────────────────── */

function brentDetail() {
  const o = openTab('BRENT').page;
  ui.writeTitle(o, 'ARGUS://BRENT · MACRO GATE');
  const b = state.brent;
  if (!b) { ui.writeLine(o, 'Brent feed unavailable.', 'dim'); idleStatus('ERROR', 'err'); return; }

  const box = document.createElement('div');
  box.className = 'r-body';
  box.style.marginTop = '10px';
  const levels = state.levels || {};
  const rows = Object.values(levels).map(v => {
    const [lo, hi] = v.range;
    const on = v.signal === String(b.signal || '').toUpperCase();
    const label = hi >= 9999 ? `>$${lo}` : lo === 0 ? `<$${hi}` : `$${lo}–${hi}`;
    return `<div style="display:flex;gap:12px;padding:5px 6px;${on ? 'background:var(--accent-soft);border-left:2px solid var(--accent)' : 'border-left:2px solid transparent'}">
      <span style="min-width:80px;color:${on ? 'var(--white)' : 'var(--txt-head)'}">${label}</span>
      <span style="min-width:150px;color:${on ? 'var(--accent)' : 'var(--txt-muted)'}">${v.signal}</span>
      <span class="dim">${v.action}</span></div>`;
  }).join('');

  box.innerHTML =
    `<div style="font-size:30px;color:var(--white);font-weight:700" class="tabnum">$${Number(b.brent_price).toFixed(2)}</div>
     <div style="margin:8px 0 14px;color:${b.gate_open ? 'var(--green)' : 'var(--red)'}">
       GATE ${b.gate_open ? 'OPEN — new positions allowed' : 'CLOSED — hold, no new buys'}</div>
     ${rows}
     <p class="dim" style="margin-top:14px">${b.framework_note || ''}</p>`;
  o.appendChild(box);
  idleStatus('COMPLETE', 'ok');
}

/* ── Inspector ───────────────────────────────────────────────────────── */

let inspected = null;
async function inspect(sym) {
  const mine = inspected = {};
  // Closed, or showing another ticker, by the time the answer is here.
  const stale = () => mine !== inspected || !$('insp').classList.contains('open');
  ui.openInspector(sym, { }, null);
  try {
    // api.getQuant() calls the anonymous-safe /api/demo/{ticker} — the exact
    // route that deliberately strips my_position/watchlist for EVERY caller,
    // by the same fix that closed the BYOK anonymous book-disclosure bug.
    // That's correct for that route: it also serves keyless GitHub visitors
    // with no session at all. It means the inspector, wired to this same
    // call, could never show the owner their own held position — found live
    // by clicking a held ticker in the tape and getting "not held" back for
    // a position the owner plainly holds. The fix is not to loosen /api/demo
    // (that would reopen the disclosure for every anonymous caller); it's to
    // merge in data this session is ALREADY entitled to and already holds in
    // memory: /api/portfolio (session-gated) for a held position, /api/info
    // for a watchlist entry. Anonymous/guest-without-that-ticker callers get
    // neither merged in, so they see exactly the same public view as before.
    const d = await api.getQuant(sym);
    if (stale()) return;
    const stock = { ...(d.stock || {}) };
    const pf = state.portfolio.find(p => p.ticker === sym);
    if (pf?.my_position) {
      stock.my_position = pf.my_position;
    } else {
      const wl = state.info?.watchlist?.[sym];
      if (wl) stock.watchlist = wl;
    }
    ui.openInspector(sym, stock, d.quant || {});
  } catch (err) {
    if (stale()) return;
    ui.toast(err.message, 'error');
    ui.closeInspector();
  }
}

/* ── Command parser ──────────────────────────────────────────────────── */

const CMDS = ['research', 'quant', 'chart', 'scan', 'brent', 'pos', 'add', 'rm',
              'portfolio', 'profile', 'focus', 'clear', 'tour', 'request', 'help', 'court',
              'history'];

/* Refuse a book edit before it reaches the network. The server enforces this
   with a 403 regardless; catching it here means the reader gets a sentence
   about whose book it is instead of a bare permission error. */
function refuseBookEdit(verb) {
  if (canEdit()) return false;
  ui.toast(isVisitor() && api.auth.google
    ? 'Sign in to keep your own watchlist and holdings.'
    : isVisitor()
    ? `The watchlist belongs to the terminal's owner. Type \`request\` to ask for access.`
    : `Guest access is read-only — you cannot ${verb} the owner's book.`, 'warn', 6000);
  return true;
}

/* Mirrors tools/validator.py's sanitize_question() cap — kept in sync
   deliberately so a long question gets an instant client-side warning
   instead of being silently truncated by the server with no feedback. */
const MAX_QUESTION_LEN = 300;

/** Anything typed after the ticker becomes a free-text research question,
    instead of being silently dropped — see runCommand's ticker/question
    split below. Returns undefined for no question, never an empty string.
    Strips HTML tags before measuring length, mirroring the order
    sanitize_question() applies server-side (strip, then truncate), so the
    two truncation points can't disagree on a question containing
    HTML-like characters. */
function captureQuestion(words) {
  const q = words.join(' ').replace(/<[^>]+>/g, '').trim();
  if (!q) return undefined;
  if (q.length > MAX_QUESTION_LEN) {
    ui.toast(`Question truncated to ${MAX_QUESTION_LEN} characters.`, 'warn');
    return q.slice(0, MAX_QUESTION_LEN);
  }
  return q;
}

async function runCommand(raw) {
  const line = String(raw || '').trim();
  if (!line) return;
  const [head, ...rest] = line.split(/\s+/);
  const cmd = head.toLowerCase();
  const arg = (rest[0] || '').toUpperCase().replace(/[^A-Z0-9.=-]/g, '');

  switch (cmd) {
    case 'help':  help(); return;
    case 'clear':
      if (state.busy) { ui.toast('A run is in flight. Wait for it to finish, or press Stop.', 'warn'); return; }
      state.tabs = []; state.active = null; ui.renderTabs([], null); welcome(); ui.setStatus('READY'); return;
    case 'scan':  await scan(); return;
    case 'brent': brentDetail(); return;

    case 'pos':
      if (!arg) { ui.toast('Usage: pos <SYM>', 'warn'); return; }
      await inspect(arg); return;

    case 'tour':    tour.startTour(tier()); return;
    case 'request': openLanding('request');     return;

    case 'add': {
      if (!arg) { ui.toast('Usage: add <SYM>', 'warn'); return; }
      if (refuseBookEdit('add to')) return;
      if (state.rows.some(r => r.sym === arg)) { ui.toast(`${arg} is already tracked.`, 'info'); return; }
      try {
        if (!await views.hasPrice(arg)) return;
        await api.addWatch(arg);
        await refreshBook();
        redrawView();
        ui.flashRow(arg);
        ui.toast(`${arg} added to the watchlist.`, 'success');
      } catch (err) { ui.toast(err.message, 'error'); }
      return;
    }
    case 'rm': {
      if (!arg) { ui.toast('Usage: rm <SYM>', 'warn'); return; }
      if (refuseBookEdit('remove from')) return;
      try {
        // The watchlist first. A holding is typed-in data, so ask before deleting it.
        const held = arg in (await api.getPositions()).positions;
        const watched = (await api.delWatch(arg)).ok;
        if (!watched && !held) { ui.toast(`${arg} is not tracked.`, 'warn'); return; }
        if (!watched) {
          if (!await ui.confirmDelete(arg)) return;
          await api.delPosition(arg);
        }
        await refreshBook();
        redrawView();
        ui.toast(!watched ? `${arg} deleted from your holdings.`
          : held ? `${arg} is off the watchlist. You still hold it. To delete the holding, type rm ${arg} again.`
          : `${arg} removed from the watchlist.`, 'success', 6000);
      } catch (err) { ui.toast(err.message, 'error'); }
      return;
    }
    case 'portfolio': await showView('portfolio'); return;
    case 'profile':   await showView('profile');   return;
    case 'focus':     toggleFocus();               return;

    case 'quant':
      if (!arg) { ui.toast('Usage: quant <SYM>', 'warn'); return; }
      await research(arg, { paid: false }); return;

    case 'chart': {
      if (!arg) { ui.toast('Usage: chart <SYM>', 'warn'); return; }
      if (state.busy === arg) { ui.toast('A run is already in flight.', 'warn'); return; }
      const tab = openTab(arg);
      ui.writeTitle(tab.page, `ARGUS://${arg} · PRICE`);
      const d = await api.getQuant(arg).catch(() => ({}));
      await addChart(tab, d.quant || {}, d.stock || {});
      idleStatus('COMPLETE', 'ok');
      return;
    }

    case 'research':
      if (!arg) { ui.toast('Usage: research <SYM>', 'warn'); return; }
      await research(arg, { question: captureQuestion(rest.slice(1)) }); return;

    case 'court':
      if (!arg) { ui.toast('Usage: court <SYM>', 'warn'); return; }
      await runModelCourt(arg); return;

    case 'history':
      if (!arg) { ui.toast('Usage: history <SYM>', 'warn'); return; }
      await showHistory(arg); return;

    default: {
      // Bare ticker is the most common input — treat it as research.
      const guess = head.toUpperCase().replace(/[^A-Z0-9.=-]/g, '');
      if (guess && guess.length <= 12 && !CMDS.includes(cmd)) {
        await research(guess, { question: captureQuestion(rest) }); return;
      }
      ui.toast(`Unknown command "${head}". Type help.`, 'warn');
    }
  }
}

/* ── Command hints ───────────────────────────────────────────────────── */

const NO_ARG = ['scan', 'brent', 'portfolio', 'profile', 'focus', 'clear', 'tour', 'request', 'help'];

function wireHints() {
  const input = $('cmd');
  const hint = $('cmd-hint');
  let idx = -1;

  const HINTS = [
    ['research', 'full staged brief'], ['court', 'both models, one master analysis'],
    ['history', 'past research, saved'],
    ['quant', 'free metrics only'],
    ['chart', 'price + reference lines'], ['scan', 'sweep all holdings'],
    ['brent', 'framework detail'], ['pos', 'open inspector'],
    ['portfolio', 'P&L, XIRR, outlook'], ['profile', 'edit positions & tailoring'],
    ['focus', 'reading mode'],
    ['add', 'track a ticker'], ['rm', 'untrack a ticker'],
    ['clear', 'reset output'], ['tour', '30-second orientation'],
    ['request', 'ask the owner for a key'], ['help', 'all commands'],
  ];

  const render = (list) => {
    if (!list.length) { hint.classList.add('hidden'); idx = -1; return; }
    hint.innerHTML = list.map(([c, d], i) =>
      `<div class="h${i === idx ? ' sel' : ''}" data-c="${c}"><b>${c}</b><span>${d}</span></div>`).join('');
    hint.classList.remove('hidden');
    hint.querySelectorAll('.h').forEach(n => {
      n.onclick = () => {
        input.value = n.dataset.c + (NO_ARG.includes(n.dataset.c) ? '' : ' ');
        hint.classList.add('hidden');
        input.focus();
      };
    });
  };

  input.addEventListener('input', () => {
    const v = input.value.trim().toLowerCase();
    if (!v || v.includes(' ')) { hint.classList.add('hidden'); idx = -1; return; }
    idx = -1;
    render(HINTS.filter(([c]) => c.startsWith(v)));
  });

  input.addEventListener('keydown', (e) => {
    const open = !hint.classList.contains('hidden');
    const items = Array.from(hint.querySelectorAll('.h'));
    if (e.key === 'ArrowDown' && open) { e.preventDefault(); idx = Math.min(items.length - 1, idx + 1); items.forEach((n, i) => n.classList.toggle('sel', i === idx)); return; }
    if (e.key === 'ArrowUp' && open)   { e.preventDefault(); idx = Math.max(0, idx - 1); items.forEach((n, i) => n.classList.toggle('sel', i === idx)); return; }
    if (e.key === 'Escape') { hint.classList.add('hidden'); idx = -1; return; }
    if (e.key === 'Enter') {
      if (open && idx >= 0) {
        e.preventDefault();
        const c = items[idx].dataset.c;
        input.value = c + (NO_ARG.includes(c) ? '' : ' ');
        hint.classList.add('hidden'); idx = -1;
        return;
      }
      // A command may open a dialog at once, with the keyboard on CANCEL. Without
      // this the same Enter would press it.
      e.preventDefault();
      hint.classList.add('hidden');
      const v = input.value; input.value = '';
      runCommand(v);
    }
  });

  document.addEventListener('click', (e) => {
    if (!e.target.closest('#cmdbar')) hint.classList.add('hidden');
  });
}


/* ── Views ───────────────────────────────────────────────────────────────
   The research column swaps content. Ticker tabs and the inspector belong to
   the research view only, so both are hidden elsewhere. */

const VIEW_LABEL = {
  research:  'ARGUS://RESEARCH',
  portfolio: 'ARGUS://PORTFOLIO',
  profile:   'ARGUS://PROFILE',
};

function setViewChrome(name) {
  state.view = name;
  $$('.vb').forEach(b => b.classList.toggle('on', b.dataset.view === name));
  $('tabs').classList.toggle('hidden', name !== 'research');
  // The pane header is the only thing naming the current view once you scroll.
  const label = $('res-label');
  if (label) label.textContent = VIEW_LABEL[name] || 'ARGUS://RESEARCH';
}

/* After a typed change to the book, so an open PORTFOLIO or PROFILE is not out of date. */
function redrawView() {
  if (state.view !== 'research') showView(state.view);
}

async function showView(name) {
  setViewChrome(name);
  ui.closeInspector();

  if (name === 'research') {
    if (state.active) showTab(state.active); else { welcome(); idleStatus('READY'); }
    return;
  }
  idleStatus(name.toUpperCase(), '');
  const out = newPage();

  /* A visitor has no session, so both of these views would 401 and print an
     error. They are not doing anything wrong — they simply are not the owner —
     so say that, and offer the two things that would change it. */
  if (isVisitor()) {
    views.renderLockedView(out, {
      title: VIEW_LABEL[name],
      body: api.auth.google
        ? 'Sign in to keep your own portfolio, watchlist and research here. Research on any '
          + 'ticker stays free and open to you without an account.'
        : name === 'portfolio'
        ? 'The book — positions, P&L, XIRR and the analyst outlook — belongs to '
          + 'this terminal\'s owner. Research on any ticker stays free and open to you.'
        : 'Profile settings belong to the terminal\'s owner. Your appearance '
          + 'preferences are saved in this browser and need no account.',
      onRequest: () => openLanding('request'),
      onUnlock:  () => openLanding('unlock'),
    });
    return;
  }

  if (name === 'portfolio') {
    await views.renderPortfolio(out, {
      onOutlook: runOutlook, tier: tier(), holdings: state.portfolio,
    });
  } else {
    await views.renderProfile(out, { onChanged: refreshBook, tier: tier() });
  }
}

/* One paid call covering every holding — same cost-confirm discipline as the
   research pipeline. */
async function runOutlook(box) {
  /* Owner only, and the server agrees (403). The outlook is unbudgeted spend
     over the owner's whole book, and it overwrites their single cached result —
     neither of which a guest allowance can bound. */
  if (!isOwner()) {
    ui.toast(tier() === 'guest'
      ? 'The portfolio outlook is owner-only. Your guest key covers one deep dive '
        + 'on a single ticker instead.'
      : 'Unlock with a key first — this is a paid call.', 'warn', 6000);
    return;
  }
  const ok = await ui.confirmSpend(
    'RUN PORTFOLIO OUTLOOK',
    'Searches live analyst coverage for every holding and builds a bear / base / bull band.',
    0.06);
  if (!ok) return;

  box.innerHTML = '<div class="dim" style="padding:14px">Searching analyst coverage — 30–60s…</div>';
  try {
    await api.runOutlook();
    await views.paintOutlook(box, runOutlook);
    ui.toast('Outlook updated.', 'success', 3000);
  } catch (err) {
    ui.toast(err.message, 'error');
    await views.paintOutlook(box, runOutlook);
  }
}

/* Re-read the store after any edit so the watchlist, tape and prompts agree. */
async function refreshBook() {
  try {
    const [info, portfolio] = await Promise.all([api.getInfo(), api.getPortfolio()]);
    state.info = info;
    state.portfolio = portfolio.positions || [];
    state.totals = portfolio.totals || null;
    pricesFetched = false;
    buildRows();
    ui.renderTape(tapeItems());
    ui.renderGeo(state.info?.geo_transmission, Object.keys(state.info?.watchlist || {}).concat(
      (state.portfolio || []).map(p => p.ticker)), (t) => runCommand(`research ${t}`));
  } catch (err) { ui.toast(`Refresh failed: ${err.message}`, 'warn'); }
}

/* ── Reading mode ────────────────────────────────────────────────────────── */

function loadFolds() {
  try { return JSON.parse(localStorage.getItem(FOLD_KEY) || '{}'); } catch { return {}; }
}
function saveFolds(f) {
  try { localStorage.setItem(FOLD_KEY, JSON.stringify(f)); } catch { /* private mode */ }
}

function applyFolds() {
  const folds = loadFolds();
  for (const btn of $$('.chev')) {
    const panel = btn.dataset.panel;
    const block = btn.closest('.blk, .blk-grow');
    if (block) block.classList.toggle('folded', Boolean(folds[panel]));
  }
}

function toggleFold(panel) {
  const folds = loadFolds();
  folds[panel] = !folds[panel];
  saveFolds(folds);
  applyFolds();
}

function toggleFocus(force) {
  const on = force === undefined ? !$('grid').classList.contains('focus') : Boolean(force);
  $('grid').classList.toggle('focus', on);
  $('btn-focus').classList.toggle('on', on);
  // Focus mode hides the side columns outright, so drop any open slide-in
  // rather than leave it to reappear when focus is switched back off.
  if (on) closePanels();
  try { localStorage.setItem(FOCUS_KEY, on ? '1' : '0'); } catch { /* private mode */ }
  paintChart();
}

/* ── Narrow-viewport slide-in panels ─────────────────────────────────────
   Four things can open or close these — the header toggle, the panel's own
   ✕, the scrim, and Escape. They all route through here so aria-expanded
   cannot drift out of step. Only one panel opens at a time; they occupy the
   same corner of the grid.

   This only owns the .open class. The scrim's visibility is CSS's job (see
   "#col1.open ~ #scrim" in style.css) precisely so that resizing past a
   breakpoint needs no listener here to stay correct. */

const PANEL_TOGGLE = { col1: 'btn-brent', col2: 'btn-watch' };

function setPanel(id, open) {
  const el = $(id);
  if (!el) return;
  const on = open === undefined ? !el.classList.contains('open') : Boolean(open);
  if (on) {
    // Opening one closes the other — they overlap at the same left edge.
    Object.keys(PANEL_TOGGLE).filter(k => k !== id).forEach(k => setPanel(k, false));
  }
  el.classList.toggle('open', on);
  const btn = $(PANEL_TOGGLE[id]);
  if (btn) btn.setAttribute('aria-expanded', on ? 'true' : 'false');
}

function closePanels() {
  Object.keys(PANEL_TOGGLE).forEach(k => setPanel(k, false));
}

/* ── Tailoring ───────────────────────────────────────────────────────────
   The onboarding answers have to change something, or they are decoration. */

function applyTailoring(profile) {
  state.profile = profile;
  if (!profile) return;

  state.period = { under1y: '1mo', '1to3y': '1y', '3to5y': '1y', over5y: '5y' }[profile.horizon] || '1y';

  // A long-horizon investor does not need the oil gate expanded every session.
  const folds = loadFolds();
  if (folds.brent === undefined) {
    folds.brent = profile.horizon === 'over5y' || profile.horizon === '3to5y';
    saveFolds(folds);
  }
  applyFolds();

  // Conservative spends less by default; aggressive opts into everything.
  try {
    if (!localStorage.getItem('argus.modules')) {
      const all = { report: true, context: true, policy: true, patterns: true, synthesis: true };
      const lean = { report: true, context: false, policy: false, patterns: false, synthesis: true };
      localStorage.setItem('argus.modules',
        JSON.stringify(profile.risk === 'conservative' ? lean : all));
    }
  } catch { /* private mode */ }

  ui.setGeoPriority(profile.sectors || []);
}

/* ── Config ──────────────────────────────────────────────────────────── */

function openConfig() {
  /* AGENT_SECRET itself is never held in the browser any more — it lives in
     an HttpOnly session cookie — so the Session field offers only the two
     actions that remain: sign out, or unlock when the session has lapsed.
     A Groq/Perplexity key is a different kind of secret (a provider
     credential the server calls out with, not something this app compares
     against) and the AI Research field below is owner-only — isOwner gates
     whether it even renders, matching POST /api/settings/provider-key's own
     require_owner on the server. */
  ui.showConfigModal(api.auth.has(), api.auth.isOwner(), state.health?.checks, async (action) => {
    if (action === 'signout') {
      // Start over, so nothing stays on a screen someone else may use.
      if (await api.auth.signOut()) { location.replace('/'); return; }
      ui.renderKeyState('visitor', null);
      ui.toast('Could not confirm sign-out — the server did not respond. Close this browser to be safe.',
               'warn', 9000);
      return;
    }
    openLanding('unlock');
  }, (key) => {
    if (key === 'accent') paintChart();
  }, async (provider, key) => {
    try {
      const res = await api.setProviderKey(provider, key);
      // Keep the cached boot-time health snapshot in sync so a second open
      // of this same modal (or the DATA modal) reflects the change without
      // needing a full page reload.
      if (res && res.ok && state.health) {
        state.health.checks = { ...state.health.checks,
          [provider === 'perplexity' ? 'perplexity_key' : 'groq_key']: res.configured };
      }
      return res;
    } catch (err) {
      return { ok: false, message: (err && err.message) || 'Could not reach the server.' };
    }
  }, {
    user: api.auth.user, google: api.auth.google, selfKey: state.selfKey,
    onSelfKey: (own) => { state.selfKey = own; },
  });
}

/* ── Ended session ───────────────────────────────────────────────────────
   Expired, revoked or suspended. The next person at this screen must find
   neither the last one's data nor their AI key, so the page starts again. */
let endingSession = false;
function leavePage() {
  if (endingSession) return false;
  endingSession = true;
  state.selfKey = null;
  // A run holds the key it started with, so stop it before waiting on anything.
  if (state.run) {
    state.run.cancelled = true;
    state.run.controller.abort();
  }
  return true;
}
window.addEventListener('argus:expired', async () => {
  if (!leavePage()) return;
  await api.auth.signOut();               // clears the dead cookie, so this cannot repeat
  location.replace('/?signin=expired');
});
// Somebody signed in or out in another tab. The cookie is theirs now, so leave it.
window.addEventListener('argus:changed', () => { if (leavePage()) location.replace('/'); });

/* ── Wiring ──────────────────────────────────────────────────────────── */

/* The server's database sleeps when idle — see api.js. One notice per wake. */
let _dbWakeNotified = false;
window.addEventListener('argus:db-waking', (e) => {
  if (_dbWakeNotified && e.detail.attempt > 1) return;
  _dbWakeNotified = true;
  ui.toast('ARGUS was idle, so its database is waking up — this can take up to 10 minutes. '
           + 'This page will carry on by itself.', 'info', 600000);
});

function wire() {
  $('btn-exec').onclick = () => { const v = $('cmd').value; $('cmd').value = ''; runCommand(v); };
  // Click-only path to Model Court — EXECUTE's own meaning never changes
  // (a bare ticker there still always means research). Reuses runCommand's
  // own ticker-normalization regex and the CMDS word list so this works
  // identically whether the box holds a bare ticker, `research PLTR`, or
  // `court PLTR` already — the leading command word (if any) is stripped.
  $('btn-court').onclick = () => {
    const tokens = $('cmd').value.trim().split(/\s+/).filter(Boolean);
    const sym = (CMDS.includes((tokens[0] || '').toLowerCase()) ? tokens[1] : tokens[0]) || '';
    const t = sym.toUpperCase().replace(/[^A-Z0-9.=-]/g, '');
    if (!t) { ui.toast('Type a ticker first, e.g. PLTR', 'warn'); return; }
    $('cmd').value = '';
    runModelCourt(t);
  };
  $('btn-cfg').onclick  = openConfig;
  $('btn-data').onclick = () => ui.showDataModal(state.health, state.info);

  // Click any tape symbol — the user's own holdings/watchlist or a market
  // reference ticker (SPY/QQQ/DIA) — to open its free overview. Wired once:
  // renderTape() only ever replaces #tape's children, so this delegated
  // listener survives every repaint with nothing to rewire.
  ui.wireTapeClicks((sym) => inspect(sym));

  $('btn-stop').onclick = () => {
    if (state.cancelType) state.cancelType();
    if (!state.run) return;
    state.run.cancelled = true;
    $('btn-stop').classList.add('hidden');
    // The server counted this stage when it began, and never gives it twice.
    if (tier() === 'guest' || tier() === 'hr') {
      ui.toast('Stopping after this stage. It already counts, so you get its result.', 'info', 6000);
      return;
    }
    state.run.controller.abort();
    ui.toast('Stopping — remaining stages will be skipped. A call already in flight still completes on the server.', 'info', 6000);
  };

  $('insp-close').onclick = ui.closeInspector;
  $('btn-focus').onclick  = () => toggleFocus();
  $('btn-add').onclick    = () => promptAdd();

  $$('.vb').forEach(b => { b.onclick = () => showView(b.dataset.view); });
  $$('.chev').forEach(b => {
    b.onclick = (e) => { e.stopPropagation(); toggleFold(b.dataset.panel); };
  });

  // A watchlist row click in the portfolio view routes back to research.
  window.addEventListener('argus:research', (e) => {
    showView('research').then(() => runCommand(`research ${e.detail}`));
  });
  $('btn-brent').onclick   = () => setPanel('col1');
  $('btn-watch').onclick   = () => setPanel('col2');
  $('col1-close').onclick  = () => setPanel('col1', false);
  $('col2-close').onclick  = () => setPanel('col2', false);
  $('scrim').onclick       = () => closePanels();

  $$('#watch-head span[data-sort]').forEach(s => {
    s.onclick = () => {
      ui.setSort(s.dataset.sort === 'sig' ? 'sig' : s.dataset.sort);
      ui.renderWatchlist(state.rows, (x) => runCommand(`research ${x}`), (x) => inspect(x));
    };
  });

  $('cmdref').querySelectorAll('[data-cmd]').forEach(n => {
    n.onclick = () => { $('cmd').value = n.dataset.cmd; $('cmd').focus(); };
  });

  document.addEventListener('keydown', (e) => {
    // The tour owns the keyboard while it is up. It stops propagation on the
    // keys it handles, but this listener is on document too — without the
    // guard, one Escape would both end the tour and close the reader's panels.
    if (tour.isTouring()) return;

    if (e.key === 'Escape') {
      ui.closeInspector();
      closePanels();
      if ($('grid').classList.contains('focus')) toggleFocus(false);
    }
    // "/" focuses the command line, as in every terminal worth using.
    if (e.key === '/' && document.activeElement !== $('cmd')) { e.preventDefault(); $('cmd').focus(); }
  });

  makeResponsive(document.body, () => paintChart());
  prefs.onChange((k) => { if (k === 'accent') paintChart(); });
}

/* ── Boot ────────────────────────────────────────────────────────────── */

async function promptAdd() {
  const t = await ui.promptTicker();
  if (t) runCommand(`add ${t}`);
}

document.addEventListener('DOMContentLoaded', async () => {
  ui.initTooltips();

  // How a trip to Google ended, if that is where this page load came from.
  // Read once and dropped from the address, so a refresh does not repeat it.
  const params = new URLSearchParams(location.search);
  const signin = views.SIGNIN_NOTES[params.get('signin')] || '';
  if (params.has('signin')) history.replaceState(null, '', location.pathname);

  // Session first: the boot log reports the tier, so it must know it.
  await api.auth.refresh();

  let started = false;
  const enter = async (unlocked = false) => {
    const lines = await bootSequence();
    if (!started) { started = true; ui.boot(lines, () => startTerminal()); return; }

    // Unlocked from inside the terminal. Starting it again would attach every
    // listener a second time, so only redraw what a session changes.
    pricesFetched = false;
    paintAll();
    if (state.view !== 'research' || (!state.active && !state.busy)) showView(state.view);
    const failed = lines.filter(l => l.failed).map(l => l.t.trim());
    if (failed.length) ui.toast(`Some data did not load: ${failed.join(' · ')}`, 'warn', 9000);
    else if (unlocked) ui.toast('Unlocked.', 'success', 3200);
  };

  /* Read the profile and decide: onboarding for a fresh install, terminal for
     everyone else.

     Only for someone with a book of their own. Onboarding ends in POST
     /api/profile and POST /api/positions, which refuse a guest — walking a guest through four steps and then
     failing the save would be a cruel way to find that out. A visitor has no
     session at all and would simply 401 on the first read. */
  const enterOrOnboard = async () => {
    let profile = null, known = true;
    try { profile = (await api.getProfile()).profile; }
    catch { known = isOwner(); }       // a failed read is not proof that a customer is new

    if (!profile && known && canEdit()) {
      let positions = {};
      try { positions = (await api.getPositions()).positions; } catch { /* empty book */ }
      views.showOnboarding(positions, async () => {
        try { profile = (await api.getProfile()).profile; } catch { /* ignore */ }
        applyTailoring(profile);
        // Onboarding just walked them through the same surfaces the tour
        // covers. Firing a 6-step coach-mark tour immediately after a 4-step
        // wizard is ten modal steps before they can type anything.
        try { localStorage.setItem('argus.toured', '1'); } catch { /* fine */ }
        enter(true);
      });
      return;
    }

    applyTailoring(profile);
    enter(true);
  };

  const landing = (mode, notice = '') => views.showLanding({
    mode, notice,
    onUnlocked: async () => {
      // A real session now exists and takes priority. Without this,
      // state.selfKey (once set) shadows it forever: research() checks
      // hasSelfKey before any tier/session check, so a visitor who used
      // BYOK and then unlocked as owner/guest would keep silently billing
      // their own pasted key through /api/byok/* instead of the now-active
      // session — a guest's "exactly one dive" allowance would never be
      // touched, and an owner would keep spending their own key instead of
      // the operator-configured provider.
      state.selfKey = null;
      await api.auth.refresh();
      await enterOrOnboard();
      // Once, right after a fresh HR redemption — never on a reload of an
      // already-live session, since that path never reaches showLanding or
      // this callback at all (see the `if (!api.auth.has())` guard below).
      if (tier() === 'hr') await ui.showHrWelcome();
    },
    onVisitor: () => enter(),   // no session => tier() is already 'visitor'
    onSelfKey: (provider, key) => {
      // Still no session — tier() stays 'visitor' exactly as onVisitor
      // above. selfKey only ever unlocks AI research specifically; it never
      // touches the owner's book or admin surface.
      state.selfKey = { provider, key };
      const label = provider.charAt(0).toUpperCase() + provider.slice(1);
      ui.toast(`Using your own ${label} key for research.`, 'success', 3200);
      enter();
    },
  });

  // Expose the landing so in-terminal calls to action can reach it too.
  openLanding = landing;

  if (!api.auth.has()) {
    let chose = null;
    try { chose = sessionStorage.getItem('argus.visitor'); } catch { /* fine */ }
    // The check itself failed, so this may well be somebody who is signed in.
    const note = signin || (api.auth.stale ? views.SIGNIN_NOTES.unchecked : '');
    if (chose && !note) { await enter(); return; }
    landing('landing', note);
    return;
  }
  if (signin) ui.toast(signin, 'warn', 9000);

  await enterOrOnboard();
});

/* Assigned during boot; called by the locked views and the `request` command. */
let openLanding = () => {};

function startTerminal() {
  {
    $('term').classList.add('on');

    /* Each stage is isolated: a throw in one used to abort the rest silently —
       a single missing alias in wire() once took the whole command line down
       while every other panel still looked healthy. Fail loudly instead. */
    for (const [name, fn] of [['paint', paintAll], ['wire', wire], ['hints', wireHints]]) {
      try { fn(); }
      catch (err) {
        console.error(`[argus] ${name} failed:`, err);
        ui.toast(`Init step "${name}" failed: ${err.message}`, 'error', 12000);
      }
    }

    applyFolds();
    try { if (localStorage.getItem(FOCUS_KEY) === '1') toggleFocus(true); } catch { /* private mode */ }

    welcome();
    ui.setStatus('READY');
    $('cmd').focus();

    /* First visit only, and never for an owner straight out of onboarding —
       enterOrOnboard() sets the flag for them, because a 6-step coach-mark
       tour immediately after a 4-step wizard is ten modal steps before the
       reader can type anything. They get the one-line hint in welcome(). */
    try { tour.maybeOfferTour(tier()); }
    catch (err) { console.error('[argus] tour failed:', err); }

    setInterval(async () => {
      try {
        const b = await api.getBrent();
        state.brent = b;
        ui.renderBrent(b, state.levels);
      } catch { /* the panel keeps the last good value */ }
    }, 5 * 60 * 1000);
  }
}
