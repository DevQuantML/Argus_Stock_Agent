# Stock Agent

Brent-crude-gated equity research agent. FastAPI backend, vanilla-JS frontend,
no build step.

## Working rules

These are production rules. They apply to every task in this repo, including
small ones.

### 1. Define before acting

Do not plan, research, reason deeply, or execute tools until the problem has
been explicitly defined and validated.

If the problem definition is incomplete or ambiguous, **ask clarifying
questions instead of proceeding on assumption**. A wrong assumption acted on
early costs more than a question asked up front. Questions are cheap; a
confidently-built wrong thing is not.

This does not mean stalling on trivia. Make routine judgment calls. Ask when
different readings of the request would lead to materially different work.

### 2. Re-verify before reporting

Before presenting any result, check the delivered work against what was
actually agreed, and state plainly which items were achieved and which were
not.

- Verify against the **artifact**, not against intent, memory, or a previous
  summary. Read the file; run the command; query the endpoint.
- A prior session's "done" is a claim to be tested, not a fact to inherit.
- If something was skipped, deferred, or only partly done, say so explicitly
  and say why. Do not let it be discovered later.
- Never report success for a path that was not exercised. If a code path
  could not be tested, name it as untested.

## Architecture

```
api.py                        FastAPI app — routes, tiered auth, rate limit, CSP
config.py                     MY_PORTFOLIO, WATCHLIST, BRENT_LEVELS, GEO_TRANSMISSION,
                               GEO_EVENT_LIBRARY
main.py                       CLI: python main.py setup | PLTR | scan | brent
store.py                      SQLite — positions, watchlist, sessions, profile,
                              guest keys + dive budget, access requests. The
                              default backend for local dev and every free
                              harness; never edited or replaced.
accounts.py                   customers who sign in with Google: their users, sessions and
                               books, in tables of their own on either backend; OwnerBook
                               and UserBook are the only way a route reaches a book
db_power.py                   OPT-IN: start/stop the Cloud SQL instance (sleep when idle,
                              wake on demand) via the Admin API; stdlib only
store_postgres.py             Postgres sibling of store.py, same public
                              surface, only reached when DATABASE_URL is set
                              (Cloud Run deploy) — see the sys.modules gotcha
                              below
tools/perplexity_research.py  the ONLY AI path — prompts, modules, synthesis
tools/google_login.py         Sign in with Google (OpenID Connect, stdlib only)
tools/gemini_native.py        Gemini's native endpoint wearing the OpenAI client's shape
                               (grounding is impossible via the compat endpoint)
tools/quant.py                DCF, ROIC, FCF yield, PEG, Sharpe, Beta (pure Python)
tools/fundamentals.py         annual statements with provenance (imported by quant.py)
tools/fx.py                   currency conversion: foreign-listed names (ADRs), portfolio totals
tools/stock_data.py           yfinance prices + live-book context
tools/oil_price.py            Brent futures → macro gate signal; one lookup per 5 minutes
tools/validator.py            validate_ticker, guard_tool_output, sanitize_question
tools/xirr.py                 money-weighted return for the portfolio analytics route
tools/notify.py               best-effort Telegram push (access-request alerts)
tools/hr_key.py               derives the HR preview key from AGENT_SECRET (no storage)
tools/setup_wizard.py         guided .env key setup — python main.py setup
static/                       frontend — index.html, style.css, js/*.js (ES modules)
scripts/verify_*.py           free harnesses — run before any PR
scripts/copy_database.py      copies one ARGUS Postgres into another, empty one: all or nothing
ops/backup/                   the nightly backup image: argus-backup.sh and its Dockerfile. A separate
                               Cloud Run job, not part of the app
docs/HANDOFF.md               design decisions, open items, verification log
docs/ACCOUNTS.md              turning on Google sign-in, approving and suspending customers
docs/DATABASE.md              moving the live database from Cloud SQL to Neon's free plan
docs/BACKUPS.md               the nightly backup: setting it up, checking it, restoring from it
docs/SETUP.md                 bring-your-own-key walkthrough — Groq (free) / Perplexity (paid)
```

### Provider policy

**Perplexity is the primary research engine, Groq is the declared fallback.**
`_get_provider()` in `tools/perplexity_research.py` picks between them:
Perplexity when `PERPLEXITY_API_KEY` is set, else Groq. Anthropic and
OpenRouter were removed deliberately — do not reintroduce an SDK to solve a
problem that a prompt change can solve.

**Gemini is a third provider, reachable only via BYOK** (`_get_provider(override=("gemini", key))`
— see the `/api/byok/*` gotcha below). It fits the same "no new SDK" discipline
above rather than breaking it: Gemini's OpenAI-compatible endpoint
(`generativelanguage.googleapis.com/v1beta/openai/`) speaks the exact same
`openai` package this file already depends on for Perplexity and Groq — no
new dependency. It is *not* offered by the CLI wizard, CONFIG modal, or
`.env` — `tools/setup_wizard.py`'s `PERSISTENT_PROVIDERS` deliberately
excludes it, because Google's own docs flag that compat layer as still
beta. Promoting it to full parity is a later, separate decision.

**Groq has no live web search; Perplexity and Gemini both do.** Any prompt
that depends on real-world freshness must declare that degradation in its own
output when `provider in _NO_LIVE_SEARCH` — see `_offline_notice()`. That tuple
(`("groq",)`) is the single gate; it replaced a `provider == "groq"` check
repeated per prompt. **If Gemini is ever moved back to the compat endpoint it
must be added to that tuple**, or the prompts will claim a freshness the run
cannot deliver.

**Gemini does NOT use the OpenAI-compatible endpoint — it is the one provider
here on a native client** (`tools/gemini_native.py`), and that is load-bearing,
not incidental: Grounding with Google Search is unavailable through
compatibility mode entirely. Google validates request *shape* before the
credential, so every documented form was probed against the live API with a
deliberately fake key (free, never billed) and all were refused — `{"google":
{"tools": [{"google_search": {}}]}}` → `Unknown name "google"`; `{"tools":
[{"google_search": {}}]}` (the form Google's own compat page shows, for image
generation) → `Unknown name "google_search"`; `{"tools": [{"type":
"google_search"}]}` → `Invalid tool type`; and `{"google":
{"thinking_config": …}}`, which that same page documents as working, →
`Unknown name "google"` too. A Google moderator confirms it outright:
*"Grounding with Google search is not available when using OpenAI
compatibility mode."* **Their compat docs are stale on this layer — probe,
don't read.**

`GeminiNativeClient` duck-types only the slice of `openai.OpenAI` that
`_call()` touches — `.chat.completions.create(…)` →
`.choices[0].message.content` and `.finish_reason` — so `_get_provider()` swaps it in and **no call
site changes**. Alternatives to that adapter were worse: branching `_call()`
on provider name puts a vendor `if` in the one function every research call
funnels through, and `google-genai` would be a new dependency for what is a
plain JSON POST. It uses stdlib `urllib` only, matching `tools/notify.py`.
Two details it must keep: it re-raises failures as
`RuntimeError("Error code: {status} - {body}")` so `_call()`'s classifier
sorts Gemini errors into the same buckets as every other provider with no
special-casing, and it exposes `.api_key` because `_call()` redacts exactly
that attribute out of provider messages before logging them.

### Three different keys — do not conflate them

| Key | Lives in | Purpose |
|---|---|---|
| `AGENT_SECRET` | `.env` **and** the browser Settings drawer | A password you choose — or the server generates one for you on first run and prints it once to the console. Gates `/api/research/*` so nobody else spends your credits. Changing it signs out every owner, guest and preview session (session rows are stored under an HMAC keyed with it); customers who sign in with Google are unaffected. |
| `PERPLEXITY_API_KEY` | `.env`, settable from the browser's **◈ CONFIG** (owner-only, write-only) | Provider credential. `POST /api/settings/provider-key` lets an already-unlocked owner set or clear it live, no restart — the value is never sent back to any browser once saved, matching `AGENT_SECRET`'s own write-only pattern. |
| `GROQ_API_KEY` | Same as above | Fallback provider credential. Same route, same write-only guarantee. |
| a **guest key** (`gk_…`) | issued by the owner, stored **hashed** in `guest_keys` | A 24-hour credential handed to one other person. Redeemed at `POST /api/session` like `AGENT_SECRET`, but yields a `tier='guest'` session: read-only on the book, and worth exactly **one** 5-stage research dive on **one** ticker. The raw key exists only in the approve response — the database holds SHA-256 and a 6-char display prefix. |
| the **HR preview key** (`hr_…`) | **derived** from `AGENT_SECRET`, never stored on its own | An `hmac(AGENT_SECRET, "argus-hr-access-v1")` string — see `tools/hr_key.py` — read off with `python main.py hrkey` or `GET /api/admin/hr-key`, never generated ahead of time. Redeemed the same way as a guest key, and stored the same way (a lazily-created `guest_keys` row, `role='hr'`), but the entitlement is different: owner-level **read** on everything, no write anywhere, and **5 research runs** (not stages) spendable across any ticker in either mode. Rotating `AGENT_SECRET` changes the derived string, which instantly makes the old key unredeemable and mints a different one with a fresh 5 — that rotation is the revoke lever; there is no separate "delete this key" action for it, only `POST /api/admin/hr-key/reset`, which restores 5 runs on the *current* derived key without changing which string that is, and makes a revoked one usable again. |

## Cost

**AI research spends real money — roughly $0.21 for a full 5-module run.**

Never trigger a paid research call to "check something works". The free paths
(`/api/demo`, `/api/portfolio`, `/api/history`, `/api/brent`, `/api/meta`,
`/api/news`, `/api/earnings`, `/health`) cover almost all verification. The frontend deliberately shows a cost-confirmation
modal before any paid stage; do not add a code path that bypasses it.

## Access tiers

Five of them. `sessions.tier` still only ever holds TWO values,
'owner' and 'guest'. The hr tier below is not a third: it is a `role` column on
top of the existing `tier='guest'` row. Customers are not in that table at all:
their sessions live in `user_sessions` (see "Customer accounts" below). See `AuthCtx` in `api.py` and the "HR
preview key, storage" gotcha further down for why.

| Tier | How they arrive | What they get |
|---|---|---|
| **visitor** | "Continue without a key" on the landing — no session at all | Quant, charts, history, news, earnings, the Brent gate. Frontend-only tier; the server never issues it. |
| **guest** | A 24-hour `gk_…` key the owner issued | Visitor features, plus **read-only** sight of the owner's book, plus exactly one 5-stage dive on one ticker. |
| **hr** | The `hr_…` preview key, derived from `AGENT_SECRET` (`tools/hr_key.py`) | Everything a guest gets, PLUS full owner-level **read** access to the whole book (positions, cost basis, thesis, P&L, analytics, history, geo) — still **zero write** access anywhere, and still denied the admin view and the two unbudgeted paid routes. Spends from a pool of **5 research runs**, not 5 stages of one dive — any ticker, either mode (a staged dive or Model Court), Model Court funded by the owner's own server-configured provider keys. Stored as an ordinary `tier='guest'` session; `/api/session` reports it to the browser as `tier: "hr"`. |
| **user** | Google sign-in, once the owner approves the email (or `ACCOUNTS_OPEN=1`) | A customer. Full read **and write** on their OWN book, which starts empty. Never sees the owner's book, the admin view or the owner's paid routes. AI research and Model Court run on their own provider keys only. |
| **owner** | `AGENT_SECRET` | Everything, plus the admin view. |

`app.js` **derives** the tier — `const tier = () => api.auth.effectiveTier()` —
and never stores it. It was a `state.tier` field kept in step by a `syncTier()`
call after every refresh, and one call site forgot: unlocking through the config
modal left the mirror reading `visitor`, so the real owner's `add`/`rm` were
refused as a stranger's. A getter cannot drift from what it reads, and
`verify_consistency.py` fails the build if a `state.tier` field or `syncTier`
reappears.

The guest allowance is rendered as a **count** (`PLTR 2/5`), never a
spent/unspent flag — the budget is five separately consumable stages, and a
guest one stage in still has four.

## Frontend — ARGUS://TERMINAL

A dense Bloomberg-style research terminal: boot sequence, ticker tape, command
line, three-column grid (Brent + geo · watchlist + commands · research output),
inspector drawer. Command-driven with click fallbacks on every action.

```
index.html            boot overlay + terminal shell
privacy.html          /privacy: headings only, filled in by js/privacy.js from copy.js
js/theme-boot.js      accent/tempo/CRT before first paint (plain, blocking)
js/theme.js           preference store + typing tempo
js/app.js             boot, state, command parser, staged pipeline
js/ui.js              every renderer — panels, pipeline, verdict, modals
js/chart.js           SVG price chart + sparklines
js/md.js              XSS-safe markdown
js/api.js             fetch layer, tiered auth state, error normalisation
js/copy.js            disclaimer / privacy / freshness — defined once, imported everywhere
js/privacy.js         puts copy.js's wording on /privacy
js/tour.js            five-step coach-mark orientation (no imports, no network)
```

- **No build step, no npm, no CDN.** Everything is same-origin — the CSP is
  `script-src 'self'` and there must be zero external network requests. The
  source design pulled JetBrains Mono from Google Fonts; that is replaced by a
  system mono stack (`--mono`) because `font-src 'self'` blocks it.
- **CSP is path-aware** (`api.py`): pages (`/`, `/privacy`) and `/static/*` get a
  same-origin policy, API routes keep `default-src 'none'`. Inline `<script>` is
  blocked, which is why `theme-boot.js` is an external blocking script.
- **All colour goes through CSS custom properties.** `--accent` and its
  derivatives are swapped by `[data-accent]` on `<html>`. Never hardcode a
  colour in a component rule or an SVG presentation attribute — SVG attributes
  do not resolve `var()`, so use CSS classes (see `.ref-dcf`, `.spark-pos`).
- **`--txt-muted` is deliberately brighter than the source design.** Most muted
  text is 8–9px; the original `#4A6070` measured 2.84:1 and was unreadable at
  that size.
- **LLM output is untrusted.** It goes through `renderMarkdown()` in `md.js`,
  which HTML-escapes before parsing. Never `innerHTML` a model response
  directly. The typewriter reveals text nodes only, so it cannot reintroduce
  markup.
- **Never let an animation gate the pipeline.** Background tabs clamp
  `setTimeout` to ~1s, which once turned the typewriter into an indefinite
  stall that blocked a paid run mid-flight. `typeHTML()` bails to an instant
  reveal on hidden tab / reduced motion / a time cap, and `typeBlock()` caps it
  again at the call site.
- **Every tab and view draws in a page of its own; `#out` only shows one.** A run
  keeps writing in its tab's page while the reader is elsewhere. Pass that page to
  `ui.writeLine()` and the rest, and only `ui.showPage()` may touch `#out`. When
  they shared the pane, leaving a run wiped results that had been paid for, and
  late numbers landed under another company. `state.busy` names the running tab.
- **Init steps are individually try/caught** in `app.js`. A single missing
  alias in `wire()` once silently killed the whole command line while every
  panel still looked healthy — failures now toast loudly.
- Bump the `?v=` on `style.css`, `index.html`, `privacy.html` and **every**
  sub-module import — `app.js`, `ui.js`, `views.js` and `privacy.js` each carry
  their own — together whenever frontend files change. `grep -rn '?v=' static/` must show exactly one number,
  and `verify_consistency.py` fails the build if it does not. This is not
  housekeeping: two versions means two module instances and two `auth` objects,
  which shipped once already (see the gotcha below).

## Gotchas

- **A fresh clone with no `.env` self-bootstraps `AGENT_SECRET` at server
  startup, before `store.bootstrap()` runs.** `api.py` checks
  `os.getenv("AGENT_SECRET")` right after `load_dotenv()`; if unset **or
  still the literal `.env.example` placeholder**, it calls
  `tools.setup_wizard.ensure_agent_secret()` (which reuses `ensure_env_file()`
  under the hood — same neutralization, same permission lockdown, now
  re-applied by `write_env_key()` after every single write, not just the
  first — see the CR-injection/placeholder-auth-bypass/Windows-ACL gotcha
  below for why the placeholder check and the re-lock both had to be added),
  sets `os.environ["AGENT_SECRET"]` explicitly on the running process, and
  `logger.critical()`s it once, clearly formatted, with the instruction to
  paste it into "I HAVE A KEY". This is what lets a cloner skip the CLI
  wizard entirely — every AI provider key after that is added from the
  browser's **◈ CONFIG** (`POST /api/settings/provider-key`, `require_owner`),
  live immediately via `os.environ[key_name] = ...` since `_get_provider()`
  reads at call time. Every verification harness sets a real `AGENT_SECRET`
  in `os.environ` **before** `import api`, so this branch never fires during
  tests — only on a genuinely fresh clone. **Never** apply the generated
  value via `load_dotenv(override=True)`: that reloads every OTHER key in the
  file over whatever the process already has, clobbering a harness's (or a
  container's) deliberately-set values for something unrelated.
- **Three onboarding vulnerabilities, all found by an automated Claude
  Security scan whose adversarial verification panel itself twice failed on
  a session usage limit — meaning none of the three were ever confirmed by
  a panel vote, only by manual, empirical reproduction against the real
  code before being fixed.** All three sit in `tools/setup_wizard.py` and
  `api.py`'s bootstrap block.
  - **CR injection into `.env` via any provider-key write.**
    `soft_validate()` rejected `\n`/`\t` but not a bare `\r`. python-dotenv's
    parser treats a lone `\r` as a value/line terminator
    (`dotenv/parser.py`'s `_unquoted_value` is `[^\r\n]*`), so a crafted
    value like `"gsk_...\rAGENT_SECRET=<attacker value>"` passed validation
    unchanged, was written verbatim by `write_env_key()`
    (`quote_mode="never"`, no escaping), and parsed back as **two separate
    `.env` bindings** on the next `load_dotenv()`/`dotenv_values()` — a
    caller who briefly holds an owner session (e.g. a leaked/short-lived
    `AGENT_SECRET`) could plant a persistent backdoor that reasserts itself
    on every restart, defeating "rotate `AGENT_SECRET`" as a remediation.
    Reproduced live against the installed `python-dotenv` before the fix.
    Fixed by rejecting any C0 control character (`ord(c) < 0x20`), not just
    `\n`/`\t`.
  - **The published `AGENT_SECRET` placeholder silently became the real
    secret.** The bootstrap gate above used to be bare truthiness
    (`if not os.getenv("AGENT_SECRET")`). A plain `cp .env.example .env` —
    still a documented, supported path — leaves `AGENT_SECRET` set to the
    literal placeholder string, which `load_dotenv()` loads as a non-empty,
    truthy value, so the placeholder-repair call was skipped entirely and
    the server ran with a publicly-known string as its real owner
    credential. Reproduced live: sending
    `X-Agent-Key: change-me-to-a-strong-random-string` authenticated as
    owner. Fixed by widening the gate to also fire when the value equals
    `ENV_PLACEHOLDERS["AGENT_SECRET"]` — see the entry above.
  - **The Windows `.env` permission lockdown was undone by the very next
    write — twice.** First shipped as a bare `chmod(0o600)` in a silent
    `except OSError: pass`, which is a near no-op on Windows (chmod there
    only toggles the read-only attribute). Fixed once with a real `icacls`
    ACL restriction in `_lock_down_env_file()` — and that fix **itself**
    shipped with a second bug, caught only by a follow-up whole-repo review
    after the first fix was already merged-pending: `ensure_env_file()`
    called the lockdown once, then immediately ran its placeholder-clearing
    loop through `set_key()` directly, and python-dotenv's `set_key()`
    rewrites the file via a temp file + `os.replace()` — on Windows the
    replacement's ACL comes from the parent directory's inheritance, not
    from the file it replaces, silently discarding the restriction on the
    exact write that puts the real `AGENT_SECRET` on disk. `icacls` on the
    result showed only inherited entries; the two existing test assertions
    (no `Everyone`/`BUILTIN\Users`, current user present) still passed
    against this because they never checked for the `(I)`-inherited flag,
    and the scratch tempdir's own inherited ACL happened to look
    restrictive already. **The actual, durable fix moved the re-lock into
    `write_env_key()` itself**, so it re-applies after every write, not
    just the first — every caller (the CLI wizard, `POST
    /api/settings/provider-key`, and `ensure_agent_secret()`'s
    placeholder-repair branch on an *existing* `.env`, newly reachable from
    server startup by the previous fix and never locked down by anything
    before this one) goes through that one function. Confirmed independently
    three ways before trusting it: two review agents reproduced the break
    live (one by cloning the actual PR branch and running its own
    `verify_onboarding.py` — 80/80 passed, for the wrong reason), and a
    third direct reproduction against the real installed `python-dotenv`
    matched both. `scripts/verify_onboarding.py` now also asserts the
    absence of the `(I)` flag and that the lock survives a *second*
    `write_env_key()` call, not just the first.
- **`/api/byok/*` is the one route family in this file with no auth
  dependency AND no operator credential behind it — a visitor's own
  Groq/Perplexity key, sent as `X-Provider`/`X-Provider-Key` headers, funds
  research for that call only.** Off by default (`ALLOW_BYOK_VISITORS`
  unset → 403 before the headers are even read, via the shared `_byok_auth()`
  gate every route in the family calls); the operator opts in per-instance.
  The key is never written to `os.environ`, never persisted to `.env`, never
  logged — it exists only as the `override` argument threaded through
  `run_perplexity_research()` / `run_research_module()` / `run_synthesis()`
  → `_get_provider(override=...)`, and goes out of scope when the request
  returns. **Two shapes, both real, not one deprecating the other**:
  `GET /api/byok/{ticker}` is the one-shot function (report + bull/bear, one
  round trip — kept for the same curl-friendly reason the legacy
  `/api/research/{ticker}` stays alongside its own staged sibling); `GET
  /api/byok/{ticker}/{report,context,policy,patterns}` +
  `POST /api/byok/{ticker}/synthesis` mirror the owner/guest staged pipeline
  exactly, letting the frontend offer a self-funded visitor the same
  à-la-carte module selection (`ui.showCostModal`'s owner branch, reused
  as-is — `tier: 'owner'` there only selects that UI mode, it is not a claim
  about who the caller is). The staged routes live **after** `SynthesisBody`
  in `api.py`, not near `/api/demo` where they'd read more naturally —
  Python evaluates parameter type annotations at def-time, not lazily, so a
  route referencing that class has to physically follow its definition.
  `_PATH_BUDGETS`'s `"byok"` bucket is `(20, 300)`, sized for the staged
  pattern's real usage (5 requests per full run), not the one-shot route
  alone. Frontend: `state.selfKey` in `app.js` is a plain module-scope
  variable, never `localStorage`/`sessionStorage` — `AGENT_SECRET` was moved
  off exactly that kind of storage once its XSS-readability was recognised
  as a real risk, and a visitor's own paid key gets at least the same
  caution; lost on refresh, by design. `runSelfKeyResearch()` is its own
  loop in `app.js`, not a branch inside `research()`'s owner/guest one — that
  loop's `budget`/`bound`/`stage`/`expired` error kinds are guest-allowance
  concepts with no meaning for a caller who has no allowance at all.
  `scripts/verify_byok_visitor.py` proves a malformed key never reaches
  `run_perplexity_research`, `run_research_module`, or `run_synthesis` (three
  separate counting stubs, not one shared assumption) and that no successful
  call's response — one-shot or any of the five staged ones — ever contains
  the raw key.
- **`PROVIDER_KEY_NAMES` and `PERSISTENT_PROVIDERS` (`tools/setup_wizard.py`)
  are two different scopes, not one list and a subset comment.**
  `PROVIDER_KEY_NAMES` is the full map (`perplexity`, `groq`, `gemini`) —
  `_byok_auth()` checks membership here, so all three are reachable via
  `/api/byok/*`. `PERSISTENT_PROVIDERS = ("perplexity", "groq")` is the
  narrower one — the CLI wizard's prompt and `POST /api/settings/provider-key`
  both check *this* one, and that second check is what actually keeps a
  Gemini key out of `.env`/CONFIG, not just the fact that the wizard's own
  UI never shows it. **Using `PROVIDER_KEY_NAMES` in a future check that
  should have used `PERSISTENT_PROVIDERS` silently reopens exactly the
  BYOK-only boundary Phase 4 was built to hold.** `_get_provider()` itself
  changed shape for this: it now returns a 5-tuple
  (`client, main_model, debate_model, provider_name, extra_body`) — every
  call site unpacks all five, even the ones (like `run_portfolio_outlook`,
  owner-only, no override) that only ever get `extra_body=None` back.
- **`_call()`'s failure matcher must never test a bare `"invalid"`, and the
  one branch that says "the key was rejected" is the one that most needs to
  log the provider's own message.** Both rules were learned the expensive
  way. Gemini shipped with `_GEMINI_MAIN = "gemini-3-flash"` — not a real
  model id (Google publishes `gemini-3.7-flash`, `-3.6-`, `-3.5-`, and a
  `gemini-3-flash-preview`, but no bare `gemini-3-flash`) — *and* with an
  `extra_body` the endpoint rejects. Either alone breaks every Gemini call.
  What made it cost two of a user's real API keys instead of five minutes:
  Google's OpenAI-compat layer reports request-shape faults in OpenAI's
  taxonomy (`invalid_request_error`, `INVALID_ARGUMENT`), the matcher tested
  `"invalid" in err`, so **every** shape fault landed in the auth branch —
  the single branch that also declined to log the real message. The user was
  told "the key was rejected" for a typo in a constant, twice, with the
  evidence discarded. Now: `auth` matches only real credential signals,
  `not_found` and `bad_request` are their own reasons whose
  `_PROVIDER_REASON_TEXT` entries say **"not your key — report this"**
  outright, and every branch logs the provider message with the client's own
  `api_key` redacted out of it first. Two matcher subtleties, both found live
  and both pinned in `verify_access.py`: 429 is checked **before** auth
  because Google's `RESOURCE_EXHAUSTED` carries permission-flavoured wording,
  and auth matches `("api key" in err and "valid" in err)` rather than a
  literal phrase because Google sends *both* `API key not valid. Please pass
  a valid API key.` **and** a bare `Please pass a valid API key` — the latter
  at HTTP 400 with `INVALID_ARGUMENT` and no `401` anywhere, so a
  fixed-phrase match filed a genuinely bad key under "report this to the
  operator". `verify_access.py` pins the whole boundary in both directions:
  a shape fault must never read as auth, and a real key rejection must still
  read as auth despite carrying `INVALID_ARGUMENT` too.
- **Model Court (`POST /api/model-court/{ticker}`) is session-gated, not
  anonymous — the one BYOK route family that isn't.** Every other `/api/byok/*`
  route works with no session at all; this one requires `require_session`
  (owner **or** guest — deliberately not `require_owner`, since a guest's
  existing entitlements don't need to extend here for the gate to be
  "authenticated caller"). The reason is the two-key surface, not the cost:
  the caller supplies **both** `X-Perplexity-Key` and `X-Gemini-Key` fresh on
  every call, same never-persisted guarantee as every other BYOK path, and
  neither key touches the guest dive budget or `os.environ`. **This is an
  interim gate, stated as one in code and here** — a real paid-membership/
  access-code system was explicitly requested for later and is written down
  in the plan's Deferred section, not built. Don't read "requires a session"
  as "requires payment"; today it only means "not a total stranger."
  `run_model_court()` (`tools/perplexity_research.py`) runs
  `run_perplexity_research(ticker, question, override=(...))` for both
  providers **in parallel** via `ThreadPoolExecutor(max_workers=2)` — same
  pattern `api_portfolio()` already uses for concurrent yfinance calls, not
  new infrastructure. **Degradation is graceful by design, not
  all-or-nothing**: if one provider fails, the working side's result still
  comes back with the failure named, and the comparison stage is explicitly
  skipped with a `comparison_note` saying why — never silently dropped, never
  promoted to a hard error. The comparison call itself only runs when *both*
  succeed, reuses the caller's own Perplexity key/client (already supplied,
  already the higher-fidelity provider), and both reports are fenced through
  `sanitize_prompt_text()` before reaching that prompt — a live web search
  result is exactly as untrusted as the posted synthesis body Phase 3 already
  fences, just arriving from a different upstream. The rate-limit bucket is
  the existing `heavy` one (10/60, `/api/portfolio`'s) — reused deliberately,
  not a new bucket, because this is session-gated like the routes already in
  that bucket, not anonymous like `/api/byok/*`'s own `byok` bucket.
  **`scripts/verify_byok_visitor.py`'s section 7 stubs
  `tools.perplexity_research.run_perplexity_research` and `._call` directly
  on the module object** — patching `api.run_perplexity_research`, which is
  enough for the one-shot BYOK route, would not be seen by `run_model_court`,
  since it calls those names as its own module's globals, not through
  whatever `api.py` imported.
- **`run_perplexity_research()` carries a top-level `error` key for every
  failure, a bad or expired provider key included — and it did not always.**
  A runtime failure inside `_call()` (auth/ratelimit/timeout) used to produce
  a normal-shaped, "successful" dict where only `report` told the story, in a
  friendly string ("Research generation failed — check your ... key and try
  again."). That string is still there, beside `error`. **This shipped as a
  real, live bug in Model Court**, found only by live-testing with a
  deliberately bad key rather than trusting unit-test stubs (the original
  stubs modelled failure as `{"error": ...}`, a shape the real function
  did not produce for this case then — passing tests that gave false
  confidence). The bug's effect: `run_model_court`'s `pplx_ok`/`gemini_ok`
  read `True` on a bad key, so the "one side failed, skip comparison"
  degradation never fired, AND a third paid comparison call fired anyway,
  comparing two "generation failed" strings to each other — real money spent
  on a call that could never produce anything useful. **The rule now**: when
  the report call fails, `run_perplexity_research()` stops there, makes no
  bull or bear call, and returns `error`, `reason` (`_call()`'s own
  vocabulary) and `cost_incurred`. `error` is translated through
  `_PROVIDER_REASON_TEXT` into a short human phrase — "the key was rejected",
  not the bare word "auth" — since unlike
  `run_research_module`/`run_synthesis`, which deliberately generalise every
  reason because a guest must never be told to fix the *owner's* `.env`,
  Model Court's failure is about the *caller's own* key, so naming it is the
  actionable, correct thing to do here specifically. The exception is a preview
  key running on the server's keys: it gets the general text and no `reason`
  (`not_callers`). A result with a top-level `error` is never saved to history.
  **A second, related bug this fix immediately surfaced**: `api.js`'s
  `runModelCourt()` wrapped its response in `throwIfErrorField()` — a helper
  built for routes where a 200-with-`error` means the whole call was
  worthless (no provider configured, nothing else in the body usable). Once
  the first fix made the "both providers failed" response correctly carry a
  top-level `error`, this helper started throwing on it, discarding the
  useful `perplexity`/`gemini` sub-objects and replacing three intended
  failure sections with one contentless "FAILED" toast — the opposite of
  `run_model_court`'s whole point. `runModelCourt()` no longer wraps in
  `throwIfErrorField`; a genuine request-level failure (bad key format, no
  session, disabled instance, 500) is still a non-2xx status and still
  throws, from the unconditional check in `request()` itself — that check
  runs before `throwIfErrorField` would ever be reached, so removing the
  wrapper loses no real error handling. **Together these are why Model Court
  needed a live pass with an intentionally bad key, not just harness
  coverage with idealized stubs** — both bugs were invisible to the original
  109-assertion suite because its own failure-simulating stub returned the
  same wrong shape the code was wrongly designed around; fixing the stub to
  match the *real* function's contract is what let the harness catch the
  regression on the next run.
- **The self-key staged BYOK pipeline (`/api/byok/{ticker}/{report,context,
  policy,patterns,synthesis}`) had the identical generic-message bug as
  Model Court's, in `_byok_module_response()` and `api_byok_synthesis()` —
  found the same way, from a live report** (a real Gemini key producing
  nothing more useful than "the research provider is unavailable right
  now" on every stage, with no way to tell a bad key from a rate limit from
  anything else). Both functions took `run_research_module()`/
  `run_synthesis()`'s own `result["error"]` — the deliberately generic text
  meant to protect the *operator's* `.env` from a guest — and forwarded it
  verbatim in the 502 response, silently dropping the `result["reason"]`
  field that was sitting right there in the same dict. Same fix, same
  reused vocabulary: both now translate through `_PROVIDER_REASON_TEXT`
  (renamed from `_MODEL_COURT_REASON_TEXT` once it had two callers) before
  building the response — since this is the caller's own key, not the
  owner's, specificity is safe here for the same reason it's safe in Model
  Court. `scripts/verify_byok_visitor.py` section 6 gained two new checks
  (a failing module stub, a failing synthesis stub, both keyed on `reason`)
  — the existing section only ever stubbed the *success* shape for these
  two functions, so this exact regression had zero test coverage before.
- **`run_perplexity_research()` leaked the operator's real position data through
  the anonymous BYOK route — found live, on the actual deployed instance, not
  by review.** `get_price_and_fundamentals()` unconditionally injects
  `my_position`/`watchlist` into `stock` whenever the ticker matches a live
  holding — correct for the owner's own authenticated call, and already
  stripped once for `run_demo()`'s public `/api/demo/{ticker}` (see the
  gotcha above). That strip never covered `run_perplexity_research()`, so
  `GET /api/byok/{ticker}` — fully anonymous, no session, reachable the
  moment `ALLOW_BYOK_VISITORS=1` — returned real shares, avg cost, thesis
  text and stop-loss for any caller who guessed a ticker the operator holds.
  Model Court reaches the same function with `override` set too, so an
  authenticated owner loses their own position context there as well — an
  accepted, minor UX cost for one invariant ("BYOK-funded research never
  carries book context") rather than two different rules for two different
  `override` callers. Fixed the same way as the `run_demo()` precedent: strip
  `my_position`/`watchlist` from `stock` immediately after
  `_get_local_bundle()`, gated on `override` being truthy — `override`
  already means "this call is funded by a caller-supplied key, not the
  owner's own configured provider" everywhere else in this file, so it is the
  correct signal here too, not a new one invented for this fix. **The
  blast-radius note that used to sit here was WRONG and is corrected in the
  next gotcha below** — it claimed `_build_context()` "builds prose that
  never references either key, so there is no indirect leak." It does not
  reference `stock`'s keys, true; it calls `store.positions()` itself, which
  the check missed entirely, and the book kept reaching BYOK callers through
  the *prompt* for another day. `run_research_module()` and
  `run_synthesis()` genuinely never expose raw `stock`, which is the part of
  that claim that held. `scripts/verify_hardening.py` section 6b
  reuses the same planted `secret_thesis`/`secret_watch_note` markers as the
  `/api/demo` disclosure test and hits `/api/byok/AAPL` and `/api/byok/MSFT`
  anonymously with `ALLOW_BYOK_VISITORS=1` forced on, asserting the response
  carries neither key nor the planted secret text — stubbing `_call` rather
  than `run_perplexity_research` itself, so the real strip logic actually
  executes under test. **This was found by curling the live deployment after
  redeploying, not by re-reading the diff** — the discipline that caught it.
- **Superseded detail in the two entries around this one:** `stock` no longer
  carries `my_position`/`watchlist` for anybody, so there is nothing left to
  strip. `get_price_and_fundamentals()` returns market data only; the one route
  that shows holdings adds them itself with `add_book_context(data, book, …)`,
  and prompts get them from `_book_block(ticker, caller_book)`, where
  `caller_book` is what `_caller_book(override, book)` says THIS caller may see:
  the owner's own book on the owner's own provider, a customer's own book when
  the route passed it, otherwise nothing. The lessons below still stand.
- **The same book leak had a SECOND path — the prompt — and the fix above
  never touched it.** Stripping `my_position`/`watchlist` off `stock` cleans
  what comes BACK. It says nothing about what goes OUT. `_build_context()`
  called `store.positions()`/`store.watchlist()` on its own and baked an
  `ACTIVE POSITION` block (shares, average cost, stop-loss, tranches, and the
  operator's private thesis) straight into the context string — and that
  string is **cached** by `_get_local_bundle()` and handed to every caller,
  including the three that accept an `override`
  (`run_research_module`, `run_synthesis`, `run_perplexity_research`). So an
  anonymous `/api/byok/{ticker}` visitor's own Perplexity/Groq/Gemini account
  received the operator's book inside the prompt — invisible in the HTTP
  response, sitting in a stranger's provider history. Model Court's guest
  tier had the same exposure. Found by **capturing the actual prompt string**
  on an override call and grepping it for a planted thesis, specifically
  because the previous gotcha's confident "no indirect leak" claim deserved
  a test rather than trust. The fix inverts the default so the bug is
  unrepresentable rather than patched: `_book_block(ticker)` is now separate,
  `_get_local_bundle()`'s cached context is **always** book-free, and a
  caller entitled to the book appends it explicitly (`if not override:
  context += _book_block(ticker)`). A fourth caller added later gets the safe
  string by default and has to opt in. `verify_hardening.py` section 6c
  asserts **both directions** — the BYOK prompt carries neither the thesis nor
  the `ACTIVE POSITION` header, AND a positive control that the owner's own
  run still does, because a leak test that only checks the negative keeps
  passing if the book stops reaching anyone and silently guts the owner's
  own research.
- **A Dockerfile refactor can make an existing hardening check pass for the
  wrong reason.** Moving the real `uvicorn` invocation out of `Dockerfile`
  and into `docker-entrypoint.sh` (see the non-root/volume-ownership gotcha
  below) silently blinded `verify_hardening.py`'s pre-existing "every launch
  command disables proxy headers" check: it scans `Dockerfile`/`README.md`/
  `docs/HANDOFF.md` for lines starting with `"uvicorn "` or `"CMD ["`, and
  after the refactor `Dockerfile` contains neither — the check found zero
  matching lines and passed with an empty `bad` list, which reads identical
  to "everything found was compliant." Caught by asking why a check still
  passed after a change that should have affected it, not by trusting the
  green result. Fixed by adding a second, content-based check that reads
  `docker-entrypoint.sh` directly and asserts its `uvicorn api:app` line
  carries `--no-proxy-headers` — verified with a genuine positive control
  (temporarily stripped the flag, confirmed the new check FAILs, restored
  the file and diffed it against the committed version to confirm exact
  restoration) rather than assumed to work from reading the code.
- **A non-root Docker image and a platform-mounted volume (Railway's
  included) fight each other unless something chowns the mount after the
  platform creates it.** The volume is created root-owned at container start
  regardless of what `USER` the image declares, so `appuser` had no
  permission to write the database path — `store.bootstrap()` failed with
  "unable to open database file" on first deploy, even though the exact same
  image ran fine locally without a mounted volume. Fixed via
  `docker-entrypoint.sh`: the `Dockerfile` no longer sets `USER appuser` at
  build time (that would make the chowning step itself non-root, unable to
  fix the very problem it exists to fix); instead the entrypoint runs as
  root just long enough to `mkdir -p`+`chown` the database directory, then
  `exec su -s /bin/sh appuser -c "uvicorn ..."` — `su` without the `-`/login
  flag preserves the environment by default, which matters here because it
  is what carries Railway's injected `PORT`/`ARGUS_DB`/etc. through to the
  actual application process. The chown is best-effort (`|| true`) — some
  platforms mount an already-writable volume, or restrict `chown` even for
  root — and a directory still unwritable after this step surfaces its own
  clear `store.bootstrap()` error, which is the right failure mode. Root's
  involvement ends at that one line; the process that actually handles
  network traffic still never runs as root.
- **An unknown ticker returns HTTP 200 with all-null fields on the free
  routes.** yfinance does not error on a bogus symbol, so a null `price` is the
  only reliable "no such ticker" signal.
- **`/health` always returns 200**, never 500 — cloud platforms treat a 500
  health check as a dead instance. Status lives in the body. It has no rate
  limit, so `get_brent_price()` asks Yahoo once for everybody: a price is kept
  300 s, a failed lookup 30 s, and callers arriving meanwhile wait for it.
- Quant metrics are conditionally present. Every one of them — computed or
  not — has an entry in `quant["metric_status"]`. A metric that did not
  compute carries a `nature`, a `reason` and a `resolves`, and the frontend
  prints those verbatim. **Never write an absence reason in the frontend.**
  The card strings that used to live in `METRICS[x].absent` drifted away from
  what the engine actually decided: MELI's PEG card read "Forward P/E not
  reported" while its forward P/E was 31.7 and the real cause was contracting
  earnings. The engine knows which branch it took; only it may say.
- The four natures are not decoration. `transient` is the only one that means
  "a data problem" — the other three (`structural`, `unsupported`,
  `methodological`) are findings, and the heads-up strip stays grey for them
  so the amber one keeps its meaning.
- **A currency mismatch is converted, not declined.** An ADR files in its home
  currency and trades in another (SKHY/KRW, BABA/CNY, TSM/TWD, ASML/EUR,
  NVO/DKK — five of twelve large caps probed). `tools/fx.py` pulls the cross
  from the same yfinance feed and FCF yield and DCF are computed on the
  trading-currency figures. ROIC stays in the reporting currency because both
  its inputs come off the same statements — do not convert it. Portfolio totals
  are in the main currency every holding shares, else in dollars at today's rate
  (`fx.one_currency()`); a holding that cannot be converted is in no sum and is
  named in `totals.left_out`, while its row keeps its own figures.
- **Every amount in a prompt names its own currency**, through `_money()`: `$`
  for US dollars only, the code for others, nothing when unknown. Per-share
  figures and the holding's cost, stop and trim are in the quote's currency
  (`GBp` included), the rest follow `quant["currencies"]`, Brent is dollars.
  Codes pass `fx.currency_code()` on the way in from Yahoo.
- **Banks and insurance carriers decline the cash-flow metrics, and not
  because the feed is short.** Two different tells, both gated on
  `info["sector"] == "Financial Services"` — the sector alone would be far too
  broad, since Visa, Mastercard and the asset managers all sit under it and
  their free cash flow is a real valuation input (3.2%, 3.3%, 1.9%).
  - **Banks** — an income statement that loads cleanly while carrying no
    operating-income row. Yahoo *does* publish a Free Cash Flow row for a
    bank, so the metrics used to compute: JPM printed a -15.5% FCF yield and
    BAC a +2.8% one with a $23/share DCF behind it. For a deposit-taking
    institution that row tracks loan and deposit movement, not owner's cash.
    Catches JPM, BAC, GS, WFC, C; leaves V, MA, BLK computing. **These decline
    all three — ROIC too**, since ROIC needs the same missing row. ROIC's
    branch is gated on `is_bank_filer`, not on the missing row alone: gated on
    the row, it told *any* filer short of an operating-income line that the
    absence was "normal for banks and insurers", which is a confident
    explanation of the wrong business. A non-financial missing the row now
    declines `structural` and says so. No live ticker reaches that branch —
    a 27-name scan found only HSBC missing the row, and it is a bank — so it
    is covered by a stub, not by the standing set.
  - **Insurance carriers** — the industry label, because the bank tell does
    not fire here: a carrier *does* file an operating-income row, so it slid
    past and priced itself. Measured 2026-08-11, ALL returned a 14.5% FCF
    yield and a $2,794 intrinsic value against a $270 share price, PGR $2,281
    against $214, MET $630 against $97, EG $1,738 against $369 — an order of
    magnitude out, stated with total confidence. Premiums are banked years
    before the claims they cover are paid, so that float runs through
    operating cash flow while remaining money held for policyholders.
    **These decline FCF yield and DCF only — ROIC still computes, with a
    caveat attached.** The asymmetry with the banks is deliberate: a carrier's
    ROIC is built from a real filed operating-income row over real filed
    equity, and it lands within a few points of reported ROE (PGR 31.1 vs
    34.9, AIG 7.0 vs 7.2, CB 12.7 vs 14.8, EG 9.7 vs 12.6) — approximately the
    right number, not the order-of-magnitude artifact free cash flow was. But
    invested capital is `equity + net debt`, which excludes the policyholder
    float that earned much of the numerator, so the ratio reads as a
    lightly-levered ROE rather than a return on operating capital. Since the
    threshold flag calls >15% "quality cleared", carriers get a second
    `quant_flag` saying exactly that, and `metric_status["roic"]["caveat"]`
    carries it for any other consumer. **Do not silently drop that caveat** —
    without it the engine asserts operating efficiency it did not measure.
- **The insurer rule must not match on the word "Insurance" alone.** Yahoo
  files carriers as `Insurance - <line>` (Property & Casualty, Life,
  Diversified and Reinsurance are the four labels seen live) and the broking
  houses as `Insurance Brokers` — one prefix apart. A broker earns commission
  on policies it does not carry and holds no float, and its cash flow is a
  real input: AJG 2.8%, AON 4.3%, WTW 4.9%, BRO 5.8%, against the carriers'
  13.5–27.8%. So the rule is "starts with insurance, does not start with
  insurance broker" — excluding the broker rather than listing the carriers,
  so an underwriting line never seen before is declined rather than handed a
  DCF. The label is normalised by `_norm_industry()` so `info["industry"]` and
  `info["industryKey"]` collapse to one form. Exchanges (CME, ICE) are never
  at risk — they file as `Financial Data & Stock Exchanges`.
  `scripts/verify_metric_status.py` guards both directions: `INSURANCE_FILERS`
  must decline `unsupported` and name the insurance industry they declined on
  (a carrier caught by the *bank* tell, after a short statement feed, would
  otherwise pass while proving nothing), and `FCF_MEANINGFUL` must never be
  declined `unsupported` at all. That set holds **two** brokers on purpose:
  **`MMC` has returned no sector, no bars and a 404 quote summary since at
  least 2026-08-11**, so it proves nothing about the carve-out and left AJG
  carrying the assertion alone. MMC stays as the dead-symbol canary — it is
  what surfaced an over-broad Sharpe assertion — and AON restores the live
  redundancy. A control that has quietly stopped controlling anything is worse
  than no control, so check MMC before trusting it.
- **Start the server with `--workers 1 --no-proxy-headers`. Both flags fail
  silently.** The in-memory rate limiter needs a single worker. And uvicorn
  enables `--proxy-headers` *by default*, which rewrites `request.client` from
  the client-supplied `X-Forwarded-For` before any app code runs — overriding
  `TRUST_PROXY` entirely and poisoning `request.client.host`, the value the
  failed-unlock backstop trusts *because* it is meant to be unforgeable. Leave
  it on and a caller rotates the header for a fresh rate-limit bucket per
  request. `TestClient` does not run that middleware, so no in-process test can
  catch it; `scripts/verify_hardening.py` guards the launch commands instead.
- **Every `/api/*` path is metered in middleware**, classified by
  `_budget_for()` in `api.py`. Anything matching no prefix falls through to a
  default budget, so a new route is limited from the moment it exists. `/health`,
  `/` and `/static/*` are exempt deliberately — a 429 on `/health` reads as a
  dead instance to a cloud platform, and one page load pulls several assets.
  Buckets are namespaced, so the middleware and `require_auth` never charge the
  same request to one budget.
- **Everything caller-supplied that reaches a provider prompt is fenced**, and
  there are now three such inputs: stored `thesis`/`note`/`sector`, the posted
  synthesis body, and the `question` query parameter. All go through
  `sanitize_prompt_text()` and arrive inside `<<<UNTRUSTED:…>>>` markers the
  text cannot forge. Inside that function, fence stripping runs *before* the
  HTML strip: `_HTML_TAG_RE` is `<[A-Za-z/!][^<>]*>` and will eat the `<END:X>`
  inside a marker, which destroys the evidence and makes the real guard a no-op.
  `scripts/verify_hardening.py` asserts it.

  **That ordering is why `question` is fenced with ONE call, not
  `sanitize_prompt_text(sanitize_question(q))`.** Chaining them puts the HTML
  strip first, so a forged `<<<END:QUESTION>>>` is eaten down to a bare `<<>>`
  before the fence-stripper ever sees it. The forged fence is broken either
  way — but chained it is broken by accident of a regex's shape, and editing
  that regex silently removes the protection. `sanitize_prompt_text` takes the
  same length cap as a parameter (`max_len=_MAX_QUESTION_LEN`), so nothing is
  lost by dropping the chain. The harness asserts both the neutralisation and
  the absence of the chained form.

  `question` is fenced inside `run_research_module`, not at the API boundary,
  so the route and the CLI are both covered — a guard that runs for only some
  callers is a guard waiting to be bypassed.
- **A session is a tier, never a boolean.** `store.session_info()` returns
  `{tier, guest_key_id, expires_at}`; `api._auth_ctx()` turns that into an
  `AuthCtx`. The old `session_valid() -> bool` was the whole vulnerability:
  `require_auth` accepted *any* valid session, so the moment a second credential
  class existed its holder was indistinguishable from the operator and inherited
  `POST /api/portfolio/outlook` — ~$0.06 a call with no budget concept at all.
  **Never reintroduce a bare-boolean credential check.** `require_owner` guards
  three kinds of route — the five book-mutating ones, the two unbudgeted paid
  ones, and the whole `/api/admin/*` surface — and answers a
  guest with **403, not 401** — a 401 sends the frontend to the unlock screen and
  asks a guest for an owner secret they were never given.
- **The guest budget is per-module, and the PRIMARY KEY is the lock.** A dive is
  five stages (4 module GETs + synthesis). A ticker-only budget would still let a
  guest re-fire `/report` a hundred times. `guest_key_uses` has
  `PRIMARY KEY (key_id, module)`, and `consume_guest_unit()` claims a stage with
  one `INSERT` inside `BEGIN IMMEDIATE` — there is no read-then-write window,
  which matters because the four module calls of a staged run overlap.
  `scripts/verify_access.py` races 8 threads at one stage and asserts exactly one
  winner. **Everything in that function talks to the raw connection**: `_lock` is
  a plain non-reentrant `threading.Lock` and `_rows`/`_exec` both acquire it, so
  calling either from inside the lock deadlocks on the first guest research call.
  The surrounding file's idiom is the opposite.
- **The HR preview key is a `role`, not a `tier`, and that split is the whole
  design.** `sessions.tier` and `research_runs.tier` both carry
  `CHECK (tier IN ('owner','guest'))` in **both** store backends — widening
  that CHECK on a live Cloud SQL database for a fourth-tier feature was
  rejected up front as not worth the migration risk. Instead `guest_keys`
  gained a `role TEXT CHECK (role IN ('guest','hr'))` column (`ADD COLUMN` in
  `store.py`'s `_migrate()`; `ADD COLUMN IF NOT EXISTS` + a SAVEPOINT-guarded
  `ADD CONSTRAINT` in `store_postgres.py`'s `_connect()`, since that file has
  no `_migrate()` of its own), and an HR session is stored as an entirely
  ordinary `tier='guest'` row. `session_info()`'s existing `LEFT JOIN` to
  `guest_keys` already reaches this column for free — it just also selects
  `g.role` now and returns it — so every guarantee a guest session already
  had (revocation and expiry biting on the very next request) applies to the
  HR key with no new logic. `AuthCtx.tier` keeps meaning exactly what it
  always did; `AuthCtx.role` is the new, narrower axis, and
  `AuthCtx.is_guest` is now `tier == 'guest' and role == 'guest'` specifically
  so every pre-existing guest-only branch (the one-dive-one-ticker budget,
  the "belongs to the terminal's owner" 403 wording) keeps applying to real
  guests only. `AuthCtx.__init__`'s `role` parameter defaults from `tier`
  when omitted (`'guest' if tier == 'guest' else 'owner'`) rather than to a
  fixed constant — a fixed default would have silently broken every
  pre-existing `AuthCtx("guest", some_id)` construction in `scripts/
  verify_access.py`'s own test harness, written before `role` existed, which
  all rely on `is_guest` reading True from the tier alone.
- **A stale HR row is still a real, hash-lookupable row — `guest_key_for()`
  had to be scoped to `role='guest'` explicitly, and this was found live, not
  by review.** The HR key is derived, not stored ahead of time, but the row
  backing an *already-redeemed* HR session persists in `guest_keys` exactly
  like a guest key's row does. `POST /api/session` tries `hr_key_ok()` before
  falling through to the ordinary guest-key branch — but after an
  `AGENT_SECRET` rotation, the OLD `hr_…` string correctly fails `hr_key_ok()`
  against the new secret, and the code fell through to
  `store.guest_key_for(body.key)`, which searched `guest_keys` by hash with
  no role filter and found the old `role='hr'` row anyway — handing back a
  genuine, ordinary `tier='guest'` session on a credential the operator
  believed they had just killed by changing their password. Reproduced with a
  real rotation against a real database, not reasoned about. Fixed by scoping
  `guest_key_for()` (both backends) to `role='guest'`, mirroring
  `find_or_create_derived_key()`/`hr_key_row()`'s own `role='hr'` scoping from
  the other side — the two credential spaces must never be able to answer for
  each other's lookups. **Any future function that queries `guest_keys` by
  `key_hash` alone must ask which role it means to match**, the same way
  `list_guest_keys()` already had to be scoped to `role='guest'` so the HR row
  does not appear in the ordinary guest-key admin list.
- **A "run" is a `(ticker, mode)` pair, tracked in its own table, not an
  overloaded reuse of `guest_key_uses`.** The HR budget's actual rule — 5
  whole runs across ANY ticker, in EITHER mode — is a different shape from a
  guest's "5 stages of ONE dive on ONE ticker", not a variant of it, so it
  gets its own ledger: `key_run_units (key_id, ticker, mode, unit)`, PRIMARY
  KEY on all four columns. `mode` is `'staged'` (the four module GETs plus
  synthesis, `unit` = the module name) or `'court'` (`api_model_court`'s
  one-off charge, `unit` = `'court'` always). `consume_run_unit()` checks
  `COUNT(DISTINCT ticker, mode)` against `HR_RUN_BUDGET = 5` only when the
  specific `(ticker, mode)` slot has never been touched before — an
  already-started run's remaining stages stay claimable with no additional
  budget check, matching a guest's own "'used' means this stage, not the
  whole allowance" semantics. This means `report` and `court` on the SAME
  ticker consume **two separate slots**, not one — confirmed live: 1 staged
  stage + 1 Model Court call on `AAPL` read back as `runs_used: 2`, and
  re-running Model Court on the same ticker afterward correctly reads `used`
  (`hr_stage_used`, 402) rather than `exhausted`. Postgres needs the same
  SAVEPOINT-around-the-racing-INSERT treatment `consume_guest_unit()`
  documents (a failed statement aborts the whole transaction there, unlike
  SQLite) — `store_postgres.consume_run_unit()` has it.
- **Model Court's owner-only server-key fallback had to become
  `is_owner or is_hr`, and the ticker now gets validated before that budget
  check runs.** Without the fallback extension, an HR caller has no
  Perplexity/Gemini key of their own and Model Court is simply unreachable —
  the entire point of extending the preview key to this feature. Without
  validating the ticker first (`_validated_ticker`, the same helper the
  staged routes already use), a malformed ticker string would burn a real
  run slot before `run_model_court()`'s own internal validation ever got a
  chance to reject it for free — `api_model_court` now validates, then
  resolves the fallback keys, then runs `soft_validate()` on whatever key
  ends up in hand, then charges the HR budget, in that order, so a refused
  caller at any earlier step never loses a run. **Operational precondition,
  not a code guarantee**: this fallback reads `PERPLEXITY_API_KEY` /
  `GEMINI_API_KEY` from the process environment at call time. On Cloud Run, a
  key added through the ◈ CONFIG modal lands in a container-local `.env` and
  is lost on the next cold start (existing `min-instances=0` gotcha,
  documented above) — both must be set as real Cloud Run env vars/secrets or
  Model Court silently 400s for the HR caller on a fresh instance.
- **Refund only what provably cost nothing.** `_refund_if_free()` keys off a
  structured `cost_incurred: False` set by the layer that made — or did not make
  — the network call, never off the wording of an error string. These
  qualify: no price for the ticker and no provider configured (nobody is asked),
  and a refusal by the provider (401, 429, out of credit, unknown model,
  malformed request); all end before any work is billed.
  Any other failure keeps the stage: a mid-flight timeout may already have been
  billed, and refunding it would be unlimited retries of a paid operation. A
  refund never unbinds `dive_ticker`, so "one dive, one ticker" stays a rule with
  no exception to explain in the UI.
- **The sessions migration lives in `_connect()`, not `bootstrap()`.**
  `bootstrap()` returns early once the `seeded` meta flag is set, so a migration
  placed there would never run on exactly the established databases that need it.
  `_migrate()` inspects `PRAGMA table_info` rather than tracking a version, so
  running it twice is a no-op by construction.
- **A "free" harness must set provider keys to `""`, never pop them.** `api.py`
  calls `load_dotenv()` at import with the default `override=False`, which fills
  any name *absent* from the environment — so popping `PERPLEXITY_API_KEY` and
  then importing `api` hands the harness a live provider client off the real
  `.env`. Setting the name to an empty string keeps it present, dotenv skips it,
  and `_get_provider()` falls through to its `ValueError`. `verify_access.py`
  does this, asserts the emptiness *after* import, and additionally counts
  provider invocations — with a positive control proving the counter can fire, so
  "never entered" is evidence rather than a monkeypatch that silently missed.
- **A blank line in `.env` is not the same as an absent one, and `ARGUS_DB`
  used to get this wrong.** `.env.example` documents `ARGUS_DB=` (and
  `TRUST_PROXY=`) as "leave blank for the default" — but
  `load_dotenv(override=False)` only skips a name already present in the
  process environment; a `KEY=` line with nothing after the `=` still SETS
  that key, to `""`. `os.getenv("ARGUS_DB", default)` only falls back when the
  key is *absent*, so a present-but-empty value silently wins over the
  default, `Path("")` resolves to the cwd, and `sqlite3.connect()` on a
  directory fails with an opaque "unable to open database file" that gives no
  hint the cause is an env var. This is exactly what a fresh
  `cp .env.example .env` produces — it is not a hypothetical. `DB_PATH` is now
  `Path(os.getenv("ARGUS_DB") or (Path(__file__).parent / "argus.db"))`; `or`
  treats "unset" and "set to empty" as the same request, matching what the
  comment already promised. `TRUST_PROXY` never had this bug — `_trusted_hops()`
  wraps the `int()` conversion in a `try/except ValueError` and fails closed to
  0, so an empty string degrades safely there by accident of unrelated code,
  not by the same guarantee.
- **`POST /api/research/{t}/synthesis` fences its body.** `_synthesis_prompt()`
  interpolates the four posted module strings and `run_synthesis` fires three
  paid calls off them. While the only caller was the operator's own browser
  echoing back model output that was a trusted loop; guest access makes it
  untrusted input steering three calls on the *owner's* provider account. Every
  field goes through `sanitize_prompt_text()` for **every tier** — a guard that
  runs for only some callers is a guard waiting to be bypassed.
- **`/api/meta` is public; `/api/info` is not, and the difference is
  `GEO_TRANSMISSION`.** `BRENT_LEVELS` is never overridden by `config_local.py`
  (the override imports only `MY_PORTFOLIO`, `WATCHLIST`, `GEO_TRANSMISSION`), so
  the Brent ladder is always the published framework and is safe to serve to a
  keyless visitor. `GEO_TRANSMISSION` *is* overridden and its values name real
  holdings by construction (`"AAPL (supply chain exposure)"`), which makes the
  geo map a description of the book. **Do not loosen `/api/info` to feed visitor
  mode** — add to `/api/meta` instead. `verify_access.py` plants a sentinel
  ticker in `GEO_TRANSMISSION` and asserts it never reaches `/api/meta`.
- **The tour sits at z-index 55 — below the modal layer at 60.** The
  cost-confirmation dialog lives at 60 and is the project's guarantee against
  unintended spend. Above it, `#tour` would dim that dialog and, since its root
  takes pointer events across the viewport, swallow the click on CANCEL.
  `startTour()` additionally refuses to run while any `.ov` or the gate is open.
- **Request emails and notes are attacker-supplied and land in the owner's
  authenticated page.** Everything in the admin view is written with
  `textContent`/`el(tag, cls, text)` — never interpolated into a template,
  escaped or not. The CSP would stop an injected `<script>` executing, but markup
  injection could still deface the view, and there is no reason to lean on the
  CSP for a value that has no business being markup.
- **A denied access request is inert.** `email_norm` is UNIQUE and the conflict
  clause only updates *pending* rows, so a denied person's resubmissions change
  nothing and return the same cheerful body forever. That is deliberate
  anti-enumeration — but it means one misclick is a silent permanent block, so
  denied rows stay **visible and reopenable** in the admin view.
- **The owner's Telegram push fires only on `is_new`, not on every 200.**
  `POST /api/access-request` returns the identical body for a new address, a
  pending resubmission, and a no-op hit on an approved/denied row — that's the
  anti-enumeration guarantee above. Notifying on every one of those would let a
  denied address on a retry loop page the owner's phone forever over a
  submission that changes nothing in the database. `store.create_access_request`
  now returns `(outcome, is_new)`; `api_access_request` only schedules
  `notify_telegram` when `is_new` is True. The push itself runs via FastAPI
  `BackgroundTasks` **after** the response is sent, and `tools/notify.py`
  swallows every failure (unset token, network error, Telegram outage) — a
  side-channel notification must never affect what the public endpoint returns.
  No `parse_mode` is set on the Telegram call, so the caller-supplied email/note
  reach Telegram as literal text with no Markdown/HTML injection surface.
- **The owner can approve a request by replying to the Telegram push with the
  email — no webhook, and it works identically on localhost or deployed.**
  `tools.notify.start_telegram_reply_listener()` long-polls Telegram's
  `getUpdates` from a daemon thread rather than registering a webhook: a
  webhook needs a public HTTPS URL Telegram can call back into, and polling
  needs only outbound requests, which this process can always make. It starts
  from `api.py`'s FastAPI `lifespan`, not at import time — a bare `import api`
  or the bare `TestClient(api.app)` this project's whole harness suite uses
  (no `with` block) never runs `lifespan`, so importing or testing api.py
  starts no thread and touches no network. Only `with TestClient(app) as c:`
  or a real `uvicorn.run()` triggers it.
  **The chat-id check in `_process_update` is the entire authorization
  boundary** — a message from any chat other than the configured
  `TELEGRAM_CHAT_ID` is dropped before it ever reaches the handler. The bot is
  not a public interface; anyone who starts a chat with it and replies gets
  silently ignored, not an error.
  `api._handle_telegram_reply()` matches the reply's email against **pending**
  requests only (`store.list_access_requests("pending")`), which is what stops
  a stale or duplicate reply from minting a second key for an address already
  approved or denied — the email simply will not be found there any more.
  Approval itself goes through `api._mint_and_approve()`, shared with the
  admin web route's APPROVE button, so the two paths cannot drift into
  different behaviour. On first start the listener discards whatever backlog
  `getUpdates` returns before processing anything — a server restart must not
  replay a reply from days ago and auto-approve something stale.
- **Every `?v=` in `static/` must agree.** ES modules are keyed by full URL, so
  `api.js?v=15` and `api.js?v=16` are two module instances with two separate
  `auth` objects. This actually shipped: `views.js` sat a version behind, so SIGN
  OUT in the profile view cleared one auth cache while `app.js` read the other
  and still believed the session was live, and the accent swatches fired a
  listener array the chart had never subscribed to. `verify_consistency.py` now
  asserts agreement (not a specific number, so future bumps need no edit) — and
  caught the same drift recurring during the very next change.

- **`TRUST_PROXY` is a hop count, not a boolean.** It says how many reverse
  proxies you control sit in front of the app; 0/unset means none. `_client_ip()`
  and `_is_https()` index `X-Forwarded-*` that many entries *from the right*,
  because those headers are appended to — the leftmost entry is written by the
  client and is hostile input. Setting it higher than the number of proxies you
  actually run reads into the client-controlled part and silently restores the
  rate-limiter bypass. `scripts/verify_proxy_trust.py` asserts the boundary.

- **`store.py` and `store_postgres.py` are two full sibling implementations
  of the same function surface, chosen ONCE per process via a `sys.modules`
  pre-registration in `api.py`, not per-call-site conditionals.** `store.py`
  isn't only imported by `api.py` — `tools/perplexity_research.py` and
  `tools/stock_data.py` both call `store.positions()`/`store.watchlist()`
  directly, at request-serving time. A conditional import repeated at each
  of those three files would be fragile by construction: a future 4th file
  that imports `store` and forgets the conditional would silently read a
  *different* database than the rest of the running process — the same
  shape of bug as the `state.tier` mirror and `?v=` drift gotchas elsewhere
  in this file. Instead, `api.py` does this once, before its own first
  `import store` (which must stay physically after this block, not before):
  ```python
  if os.getenv("DATABASE_URL"):
      import store_postgres
      sys.modules["store"] = store_postgres
  import store
  ```
  Because Python checks `sys.modules` before ever touching the filesystem,
  every later `import store` anywhere in the process resolves to the same
  real module object — genuine shared state, not a copy. A wildcard-import
  facade (`from store_postgres import *`) was considered and rejected: a
  function's closure captures its *defining* module's globals, so a test or
  caller poking `store._conn = None` through a copy-based facade would never
  be seen by the real backend's own `_connect()`. `store.py` (SQLite) is
  therefore **never edited or replaced** — it stays exactly what every
  existing free harness already exercises, and Postgres is purely additive,
  reached only when the operator sets `DATABASE_URL` (the Cloud Run + Cloud
  SQL deploy). `main.py` (the CLI) does not import `store` at all and needs
  no equivalent — confirmed by grep before relying on it.
- **A Postgres transaction aborts entirely on the first failed statement,
  and SQLite doesn't work that way.** `store_postgres.py`'s
  `consume_guest_unit()` deliberately provokes a unique-constraint failure
  on a genuine race (two concurrent claims of the same guest-dive stage) and
  catches it in Python — but on Postgres, catching the *exception* does not
  un-abort the *transaction*: every earlier statement in that same
  transaction (the `dive_ticker` UPDATE, already correctly bound) would be
  silently discarded when the surrounding `_txn()` wrapper commits at the
  end, unless the risky INSERT is wrapped in its own `SAVEPOINT` /
  `ROLLBACK TO SAVEPOINT` first. store.py's SQLite version needed no
  equivalent — sqlite3's default transaction handling is more forgiving
  here. Proven live under real concurrency, not just reasoned about:
  `scripts/verify_postgres_store.py` fires 8 threads at one stage and
  asserts exactly one wins.
- **SQLite `IS ?` (NULL-safe comparison, used to scope an owner row where
  `guest_key_id` is always NULL) does not translate to Postgres `IS %s`.**
  Standard SQL `IS` only accepts a literal (`NULL`/`TRUE`/`FALSE`/`UNKNOWN`)
  on its right side, not a bound parameter — Postgres rejects it as a syntax
  error. The correct, standard-SQL translation is `IS NOT DISTINCT FROM %s`,
  used identically in `store_postgres.py`'s `save_research_run()` and
  `list_research_runs()`.
- **`ORDER BY created_at DESC` with no tiebreaker is not deterministic
  under a tie, and research-run saves can tie.** Found live while stress-
  testing `store_postgres.py`'s retention prune (25 rapid saves in one
  test loop) — every row landed on the *identical* `created_at` string
  because the loop ran faster than this system clock's resolution. Without
  a tiebreaker, the prune's own `DELETE ... OFFSET` and
  `list_research_runs()`'s separate `SELECT` can each resolve the tie
  differently, so the prune can discard a row the very next read had just
  shown as "kept." This is not Postgres-specific — `store.py`'s original
  SQLite version has the identical `ORDER BY created_at DESC` with no
  tiebreaker, so both files now sort `created_at DESC, id DESC` — `id` is
  monotonic by construction and immune to clock resolution. Real production
  usage (paid research runs, minutes apart) essentially never ties; this
  was a real latent bug nonetheless, caught only because
  `verify_postgres_store.py`'s stress test checks *which specific row*
  survives a prune, not just the surviving count.
- **Cloud SQL's `db-f1-micro`/`db-g1-small` shared-core tiers require
  `--edition=enterprise` explicitly** — a newer `gcloud sql instances
  create` defaults to the `ENTERPRISE_PLUS` edition on at least some
  projects, which rejects those tier names outright
  (`Invalid Tier (db-f1-micro) for (ENTERPRISE_PLUS) Edition`). Not a
  deprecation of the tier itself, just an edition mismatch — pass the flag.
- **Cloud Run's ephemeral filesystem means `POST /api/settings/provider-key`
  (the CONFIG-modal path for adding a Groq/Perplexity key without a
  restart) does not survive an instance recycle on this deploy target.**
  `write_env_key()` writes to `.env` next to `api.py` inside the container
  image layer, which was already true on Railway too (only `ARGUS_DB` sat
  on a mounted volume there) — but Cloud Run's `min-instances=0` scale-to-
  zero makes a fresh, `.env`-less container far more frequent than a
  Railway restart ever was. `os.environ[key_name] = ...` still takes effect
  immediately for the live process, so the change *appears* to work in the
  same session; a cold start reverts it. Neither the anonymous BYOK route
  nor Model Court depend on a server-persisted provider key, so this does
  not block using either feature — it only affects an owner trying to give
  *this specific instance* its own standing Perplexity/Groq key. A real fix
  (writing through Secret Manager instead of a local file) is a deliberate
  future decision, not built as part of this migration.
- **`--max-instances=1` is still mandatory on Cloud Run even after moving
  off SQLite.** Postgres itself handles genuine concurrent writers safely
  (unlike SQLite), so the storage layer alone no longer forces a single
  instance — but the in-memory rate limiter (`_rate_limit_store`, a plain
  Python dict) is still per-process, not shared. Autoscaling to more than
  one Cloud Run instance would let a caller get up to N× the intended
  request budget by landing on different instances, silently reopening
  exactly the kind of limiter bypass `TRUST_PROXY` guards against above.

## Verification harnesses

Every one of these spends nothing. The quant pair reads yfinance statements,
prices and FX crosses; the rest use `TestClient` against a scratch `ARGUS_DB`
with the provider keys blanked. **Run them all before any PR.**

```
scripts/verify_quant.py           the numbers are right
scripts/verify_metric_status.py   the absences are right, and FX converts
scripts/verify_access.py          owner vs guest, the one-dive budget, request flow
scripts/verify_accounts.py        customers: Google sign-in, separate books, every route as every
                                   caller (SQLite, or Postgres when DATABASE_URL is set)
scripts/verify_hardening.py       limiter budgets, backstop, prompt fencing, launch flags
scripts/verify_proxy_trust.py     TRUST_PROXY hop-count boundary
scripts/verify_consistency.py     one quantity, one value — P&L rounding and ?v=
scripts/verify_ticker_validation.py  every ticker write goes through the validator
scripts/verify_docs.py            this file has not drifted from the tree
scripts/verify_onboarding.py      the setup wizard's .env writer, and what /health leaks
scripts/verify_postgres_store.py  store_postgres.py against a REAL local Postgres — the one
                                   harness here that needs a database running, not free-as-in-
                                   zero-setup; skips cleanly (exit 0) if none is reachable
scripts/verify_copy_database.py   copy_database.py moves everything or nothing (needs a Postgres,
                                   like the one above)
scripts/verify_backup.py          the nightly backup restores, or fails loudly (needs a Postgres, the
                                   Postgres 16 tools and gpg; skips without them)
scripts/verify_byok_visitor.py    anonymous self-funded research: opt-in, key-scoped, never persisted;
                                   also Model Court: session gate, dual-key, graceful degradation
```

One line to run the free set:

```
python scripts/verify_access.py && python scripts/verify_accounts.py && python scripts/verify_hardening.py && python scripts/verify_proxy_trust.py && python scripts/verify_consistency.py && python scripts/verify_docs.py && python scripts/verify_ticker_validation.py && python scripts/verify_onboarding.py && python scripts/verify_byok_visitor.py
```

`verify_access.py` is the one to extend when touching auth. Its cost safety is
structural rather than intentional — see the `.env` re-injection gotcha above —
and it holds a **positive control** that drives an entitled caller through the
same stubbed provider, so a zero invocation count is evidence rather than a
monkeypatch that silently failed to bind. A control that has stopped
controlling is worse than no control.

`verify_quant.py`'s `currency mismatch` assertion was inverted as part of the FX
work: it
used to require `dcf_intrinsic_value is None` whenever the currencies
disagreed, which was right when declining was the only honest option and is
wrong now that `tools/fx.py` converts. It now asserts the opposite, and reads
`currency_mismatch["resolved"]` three ways — **absent fails** (the FX feature
has been removed), **False skips** (the cross did not load, and holding the
metrics back is correct behaviour), **True asserts** the converted DCF, the
FCF yield scale, and that `sources.dcf.fx` records the rate. Do not collapse
those three into a boolean; a plain truth test either goes flaky on an
upstream outage or goes blind to the regression.

## Customer accounts (Google sign-in) — opt-in

Inert unless `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `PUBLIC_BASE_URL` are
all set. Owner steps: `docs/ACCOUNTS.md`. Design and reasons:
`docs/superpowers/specs/2026-12-26-google-sign-in-design.md`.

- **A route reaches a book only through `_book(ctx)` in `api.py`**, which returns
  an `OwnerBook` or a `UserBook` with the same methods. Never call
  `store.positions()`, `store.watchlist()`, `store.profile()` or the research
  history functions from a route: that reads the OWNER's data whoever is asking.
  `verify_accounts.py` fails the build on it, and also calls every route as every
  caller looking for the owner's and another customer's planted data. A new route
  is swept automatically.
- **Which gate to use.** `require_owner`: owner only. `require_writer`: anyone
  with a book of their own to edit (owner or customer). `require_session`: any
  signed-in caller, returns the ctx. `require_auth`: research on the owner's
  paid keys, so it refuses a customer with `403 own_key_required`.
- **Customers never spend the owner's money.** Their research goes through
  `/api/byok/*` with their own key, and works even with `ALLOW_BYOK_VISITORS` off.
  Model Court's fallback to the server's keys stays owner and hr only.
- **A person is their Google account ID (`sub`), never their email.** An address
  can pass to someone else; a new Google account with an old address gets a
  separate, empty account.
- **Customer tokens start with `u.`** and only their SHA-256 is stored. A dead
  one is a signed-out caller, never a fall-through to another tier. On
  `/api/byok/*` it answers `401 session_expired`, so research is not run and then
  lost with nowhere to save it.
- **`access_requests.via`** is `google` for a request that came through sign-in.
  Approving one mints no guest key (`guest_key: null`). It is sticky, so a later
  form post with the same email cannot turn it back into a key request.
- **Deleting an account also deletes that person's access requests**, so coming
  back needs a new approval. Deleting a request, there or in the admin view, also
  takes the email off the guest keys made for it (`accounts.REMOVED_LABEL`).
- **A deletion is recorded outside the database**, in one log line and one Telegram
  message, because a restored backup brings the account back. The account number and
  the time only, never the name or email.
- **`PUBLIC_BASE_URL` decides the callback address, never the Host header**,
  which the caller writes.
- **The Google button is a plain link.** The page policy is `form-action 'none'`.
  Its colours and wording follow Google's branding rules, so it does not take the
  accent colour.
- **A customer's AI key lives in `state.selfKey`**, in memory only, the same rule
  as an anonymous visitor's. For every tier, a confirmed sign-out, an ended
  session or deleting the account reloads the page, so nothing stays on screen.
  The one exception is the sign-out after the last preview run: `forgetBook()`
  takes the book off the page and leaves that run's result to be read.
- **A session can end without saying so.** A browser drops a cookie once its time
  is up, so while the page believes it is signed in, `api.js` treats any 401, or
  `authenticated: false` from `GET /api/session`, as the end. The answers to
  signing in and out are not counted.
- **Tabs share one cookie, so a page says whose it is.** `GET /api/session` gives
  a page its mark (`page`), and `api.js` sends it back as `X-Argus-Page`. If the
  browser's sign-in has changed since, the server refuses with `401 session_changed`
  before the route runs, and the page starts again. Tabs also tell each other. A new
  `fetch` must go through `request()` in `api.js`, or it skips this.
- **`ACCOUNT_PRIVACY` in `static/js/copy.js` is a promise to customers**, and
  `VISITOR_PRIVACY` is one to everybody else. Storing, logging or sending anything
  new about them means changing it in the same commit. So does keeping backups for
  more than about 40 days.
- **`GET /privacy` shows both to anyone**, so that it can be given to Google or a
  payment company. It must not read the database: it has to open when that is away.
  The server writes one thing into it, `CONTACT_EMAIL`, escaped.
- **Failed sign-ins are counted twice:** 10 per visitor and 100 per socket
  address in 15 minutes. Behind a proxy every visitor shares one socket address,
  so the old single count of 10 let one stranger lock everyone out. The shared
  count is still there because it is the one a caller cannot forge.

## The Postgres connection

`store_postgres.py` holds one connection, shared by every request behind `_lock`.
Whoever waits on the database makes everybody wait.

- **The host may close it between two requests.** Neon does after 5 idle minutes,
  Cloud SQL when `DB_AUTOSLEEP` stops it. A connection idle for 20 s is checked
  before use, on every host. Without that, the first visitor after a quiet spell
  gets an error.
- **Every wait has a limit** (`_LIMITS`): 5 s to connect, 3 s for a network that
  has gone silent. With no limit on the second, a connection dropped without a
  goodbye was still stuck two minutes later, with the whole site behind it.
- **A start-up that cannot reach the database is fatal** outside `DB_AUTOSLEEP`
  and `DB_LAZY_START`, on purpose: Cloud Run then keeps the previous revision
  serving, so a mistyped `DATABASE_URL` cannot take the site down.
- **`DB_LAZY_START=1` gives that up so that a dead database cannot take the site
  down either.** Opt-in, for Neon; `DB_AUTOSLEEP` wins when both are on. Start-up
  makes no connection and refuses only a malformed address. The first call that
  needs the database connects, creates the tables and seeds.
  - A database that cannot be reached, or that answers but cannot be used
    (read-only, no right to create tables), raises `DatabaseUnreachable`, a subclass of
    `DatabaseUnavailable`, so the `except DatabaseUnavailable: raise` rule under
    "Database sleep" covers it. The answer is a 503 with code `db_unreachable` and
    **no** `X-Argus-DB`: that header makes the browser retry for 12 minutes.
  - One failed attempt to connect answers everybody for 10 s, so that they do not
    queue behind `_lock` for an attempt each. A single lost connection is not
    remembered: the next caller reconnects.
- **`require_auth`, `require_owner` and `require_session` are `def`, not `async def`.**
  They read the session from the database, and on the event loop that wait would
  hold up every visitor.
- **Signed-out visitors never touch the database**, so an open tab cannot use up a
  free plan's hours. `verify_db_power.py` checks it. A new public route that reads
  the database breaks that.
- **`psycopg2.ProgrammingError` on connect quotes the whole address, password
  included.** Never log or print it. An `OperationalError` names the host, and part
  of the password when that has a `/` or an `@` in it. Log `store_postgres.reason(exc)`
  instead, and raise `from None` where a traceback could print the original.

## Nightly backups

`ops/backup/argus-backup.sh` runs as its own Cloud Run job. Owner steps:
`docs/BACKUPS.md`. Check a change with `verify_backup.py`.

- **A file is stored only after it was opened again and restored** into a
  throwaway Postgres. Keep that order: dump, encrypt, rehearse, copy, compare,
  rename, signal. It gets its real name last and never over another file, so a
  file with that name is always whole.
- **Every tool that can take long runs through `limited`,** so that a stop request
  works at once. The time limits of one night must add up to less than the job's 10
  minutes; `verify_backup.py` adds them up.
- **The tools' own error text is thrown away on purpose.** `pg_dump` names the
  server and `pg_restore` quotes the row it stopped at, and the output goes to a
  log. The script says which step failed, in one sentence.
- **The image has no `/backups` folder, and the script never makes one.** Without
  the mounted bucket it must fail, not store a file in a container that is about
  to go.
- **`gpg --decrypt` accepts a file that was never encrypted,** whatever the
  passphrase, so the script asks for `DECRYPTION_OKAY`, not only exit code 0.
- **A new table with sign-ins or tokens** has to be left out of a restore, like
  `sessions` and `user_sessions`: `leave_out_sign_ins` in the script. The rehearsal
  runs it too, so that no file is stored that a restore would refuse.
- **Moving to a newer Postgres** means changing the image and the `PATH` line in
  the script first: `pg_dump` refuses a server newer than itself.

## Database sleep (DB_AUTOSLEEP) — opt-in, Cloud Run + Cloud SQL only

Off unless `DB_AUTOSLEEP=1` **and** `DB_AUTOSLEEP_INSTANCE` are set. Everything
below is inert otherwise, and `store.py` (SQLite) is untouched.

- **"Stopped" means `settings.activationPolicy == NEVER`.** `db_power.py` flips
  that through the Cloud SQL Admin API as the Cloud Run service account.
- **Waking happens only on the request path** (`store_postgres._txn`), never at
  start-up and never in the idle check. Cloud Scheduler cold-starts this
  process every few minutes; if start-up woke the database the sleep would be
  undone each time. `verify_db_power.py` asserts start-up makes zero Admin API
  calls.
- **A request that needs the sleeping database** raises `DatabaseUnavailable`
  *after* `_lock` is released (the wake is an HTTP call), and `api.py` answers
  `503` + `Retry-After` + `X-Argus-DB: waking`. `static/js/api.js` retries on
  that header — **except paid calls** (research, Model Court, the outlook
  POST), which are never replayed (a replay is a second charge).
- **Every broad `except Exception` around a store call in `api.py` must
  re-raise `DatabaseUnavailable` first**, or the browser sees a generic 500
  instead of a retryable 503. The three "save research history" handlers are
  the deliberate exception: a failed save must never discard a paid result.
- **Idle rule** (`db_power.decide_idle`): stop only if nobody used the database
  for `DB_IDLE_MINUTES` **and** the database itself has been up that long. The
  second clause stops an idle check landing between a wake and the visitor's
  first retry from putting it straight back to sleep.
- **Activity marker**: `meta.last_active`, written inside normal transactions
  at most once a minute. `idle_probe()` reads it without writing, so the check
  never counts as activity.
- **Undo, any time:** set the instance's activation policy back to `ALWAYS`
  (console: Cloud SQL -> argus-db -> Start), then unset `DB_AUTOSLEEP`.
