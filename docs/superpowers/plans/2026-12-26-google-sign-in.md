# Google sign-in Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** People sign in with Google and get their own private ARGUS account.

**Architecture:** `tools/google_login.py` talks to Google; `accounts.py` owns customer data in new tables; `api.py` resolves every caller to a book object and never reads the store's book directly.

**Tech Stack:** FastAPI, stdlib `urllib`, SQLite and Postgres, vanilla JS.

**Spec:** `docs/superpowers/specs/2026-12-26-google-sign-in-design.md`

## Global Constraints

- No new package, no build step, no external browser request.
- Existing tables: columns may be added; primary keys and CHECKs do not change.
- Every ticker write goes through `validate_ticker()`; every query is parameterised.
- `except Exception` around a store call re-raises `DatabaseUnavailable` first.
- All `?v=` values in `static/` are bumped together.
- Harnesses set provider keys to `""` and make no paid call.

## Review Focus

1. A sleeping database during sign-in: the person sees "waking up", not raw JSON (Task 3).
2. Same email, new Google account: a separate empty account, never the old one's data (Task 2).
3. A suspended or deleted customer with a live cookie: refused on the next request (Task 2).
4. Cancelling on Google's screen, or reopening an old callback link: back to the first screen with a message (Task 3).
5. An expired customer session starting own-key research: "session expired", not "not enabled" (Task 4).

### Task 1: Market data stops carrying a book

**Files:** Modify `tools/stock_data.py`, `tools/perplexity_research.py`, `api.py`. Test: `scripts/verify_hardening.py`, `scripts/verify_consistency.py`.
**Produces:** `get_price_and_fundamentals(ticker) -> dict` with no holdings; `add_book_context(stock: dict, positions: dict, watchlist: dict) -> dict` returning a copy.

- [x] Test: `get_price_and_fundamentals("AAPL")` on a held ticker has no `my_position`; owner `/api/portfolio` still has it.
- [x] Implement, run `verify_hardening`, `verify_consistency`, `verify_quant`, commit.

### Task 2: Customer storage

**Files:** Create `accounts.py`, `scripts/verify_accounts.py`. Modify `store.py`, `store_postgres.py`.
**Produces:** `store.txn()` yielding `run(sql, args=()) -> (rows, rowcount)` with `?` placeholders; `store.create_access_request(..., via="form")`; `accounts.admit(sub, email, name, open_to_all) -> (outcome, user_id | None)` with outcome `ok | pending | suspended`; `accounts.create_session(user_id) -> (token, expires)`; `accounts.session_user(token) -> dict | None`; `accounts.UserBook(user_id)` and `accounts.OwnerBook(tier, guest_key_id)` sharing `positions, upsert_position, delete_position, watchlist, add_watch, delete_watch, profile, save_profile, outlook, save_run, runs`; `accounts.delete_account(user_id)`; `accounts.list_accounts()`; `accounts.set_suspended(user_id, bool)`.

- [x] Tests: isolation between two users and the owner; admit outcomes; caps; deletion leaves no row in any `user_id` table; suspended session refused.
- [x] Implement, run on both databases, commit.

### Task 3: Talking to Google

**Files:** Create `tools/google_login.py`. Modify `api.py`.
**Produces:** `enabled() -> bool`; `start() -> (url, flow)`; `finish(code, state, flow) -> Identity(sub, email, name)`; `SignInError`. Routes `GET /auth/google/start`, `GET /auth/google/callback`, returning to `/?signin=<pending|suspended|cancelled|failed|waking|closed|unavailable>` on anything but success.

- [x] Tests, with the token exchange faked: happy path; wrong state, missing cookie, wrong `aud`, `iss`, `nonce`, expired token and unverified email are all refused; the secret and code never reach a log.
- [x] Implement, commit.

### Task 4: Routes use the caller's book

**Files:** Modify `api.py`. Test: `scripts/verify_accounts.py`, `scripts/verify_access.py`.
**Produces:** `AuthCtx.is_user`; `_book(ctx)`; `require_writer`; `DELETE /api/account`; `GET /api/admin/accounts`; `POST /api/admin/accounts/{id}/suspend|restore`.

- [x] Tests: the every-route marker sweep; `api.py` contains no direct book call; customers get 403 on owner-paid and admin routes; own-key research carries the customer's holdings and saves to their history.
- [x] Implement, commit.

### Task 5: Sign-in limit per visitor

**Files:** Modify `api.py`. Test: `scripts/verify_proxy_trust.py`.

- [x] Test: behind one trusted proxy, 10 failures from one visitor do not block another; 100 from the same proxy do.
- [x] Implement, commit.

### Task 6: Screens

**Files:** Modify `static/js/*.js`, `static/index.html`, `static/style.css`; create `static/google-g.svg`.

- [x] First screen, sign-in messages, own book editing, add-your-AI-key, delete account, owner's account list, honest privacy note.
- [x] Drive it in a real browser with a fake Google, desktop and phone width, commit.

### Task 7: Documents and CI

**Files:** Create `docs/ACCOUNTS.md`. Modify `CLAUDE.md`, `.env.example`, `README.md`, `.github/workflows/verify.yml`.

- [x] Google setup steps, run every harness, commit, push, draft pull request.
