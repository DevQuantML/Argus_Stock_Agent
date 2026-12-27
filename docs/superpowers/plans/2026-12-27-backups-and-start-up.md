# Nightly Backups and a Start-up That Survives a Dead Database: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Copy the live database every night in a form that has been proven to restore, and let the site start and serve visitors when the database cannot be reached.

**Architecture:** A small container image, `ops/backup`, runs as a nightly Cloud Run job: dump, encrypt, restore into a throwaway server inside the same container, and only then store the file in a mounted bucket folder. Separately, an opt-in setting makes ARGUS open its database on the first request that needs it, not at start-up.

**Tech stack:** bash, `pg_dump` / `pg_restore` 16, `gpg`, `curl`; Python 3.11+ and psycopg2 for the app and the harness. No new Python dependency.

**Spec:** this file. There is no separate design document; the reasons are given with each task.

## Global Constraints

- This repository is **public**. No real project name, address, email, password or key, in any file or commit. Placeholders are capital words, such as `YOUR-PROJECT-ID`.
- Work only in the git worktree you were given. Never push, never touch GitHub, Google Cloud, Neon, Telegram, or the live site. `gcloud ... --help` is the only `gcloud` use allowed.
- Never print a database address or a password, not even in an error path. `psycopg2.ProgrammingError` quotes the whole address: never print it.
- Harnesses are free. Every provider, Telegram and Google key in them is set to `""`, never removed (`load_dotenv` refills a missing name).
- Read `CLAUDE.md` before editing. Documentation is in plain words for a beginner; every command stands alone in a `bash` block and works when pasted.
- Do not change anything under `static/`. The live-site instructions already handed out expect version 48.
- Without the new settings, behaviour stays exactly as it is. No existing check may be weakened, skipped or removed.
- Commit messages end with the two lines the dispatch gives you. No other mention of a model.
- Test Postgres 16: `postgresql://postgres:test@localhost:5433/`. Use only databases whose names start with your own prefix, and drop them afterwards.

## Review Focus

1. A backup that was never restorable (wrong passphrase stored, truncated file): the job must fail loudly and store nothing.
2. Restoring into a database that already has data: must refuse and change nothing.
3. A pooled Neon address (`-pooler` in the host), which `pg_dump` cannot use reliably: must be turned into the direct one.
4. A database that dies after start-up in the new mode: signed-out visitors keep working, signed-in people get a clear message, and nothing hangs beyond the existing limits.
5. A mistyped `DATABASE_URL` in the new mode: a malformed one still stops the start-up; the check needs no network.

---

### Task 1: Nightly backup image, harness and guide

**Files:**
- Create: `ops/backup/Dockerfile`, `ops/backup/argus-backup.sh`, `scripts/verify_backup.py`, `docs/BACKUPS.md`
- Modify: `.github/workflows/verify.yml`, `CLAUDE.md` (architecture list, harness list, one short section), the "Backups" paragraph at the end of `docs/DATABASE.md`

**Interfaces: `argus-backup.sh`**

| Command | Reads from the environment | Does |
|---|---|---|
| `backup` | `DATABASE_URL`, `BACKUP_PASSPHRASE`, optional `BACKUP_DIR` (default `/backups`), optional `HEALTHCHECK_URL` | The nightly run, below |
| `rehearse FILE` | `BACKUP_PASSPHRASE` | Decrypts FILE, restores it into a throwaway server, prints each table with its row count |
| `restore FILE` | `BACKUP_PASSPHRASE`, `TARGET_DATABASE_URL` | Restores into an **empty** database, then signs everyone out |

- The image is `postgres:16` plus `curl`, `ca-certificates` and `gnupg`; its default command is `backup`.
- `backup`, in order: turn a `-pooler.` host into the direct one; `pg_dump --format=custom --no-owner --no-acl` into a private temporary folder; encrypt with `gpg` AES-256 and the passphrase given on a file descriptor, never on a command line; **rehearse the encrypted file**; copy it to `BACKUP_DIR` as `argus-YYYY-MM-DDTHHMMSSZ.dump.gpg` (UTC); check the copy is byte-identical; signal success. The unencrypted dump never reaches `BACKUP_DIR` and is deleted on every exit.
- The rehearsal starts its own Postgres in the temporary folder, on a Unix socket only, as a user that is not root (`initdb` refuses root), and always stops it. It fails unless `pg_restore --exit-on-error` succeeds and the tables `users`, `positions` and `meta` exist.
- `restore` refuses a target that holds any table, runs in a single transaction, empties `sessions` and `user_sessions`, prints row counts, and ends with the by-hand reminders: delete again anyone who deleted their account since the backup, repeat suspensions and revoked keys, then change `DATABASE_URL`.
- Signals: `HEALTHCHECK_URL` on success, `HEALTHCHECK_URL/fail` on any failure. A signal that cannot be sent never changes the exit code. Any failure exits non-zero with one plain sentence saying which step failed.
- Output holds table names, row counts, file name and size. Never an address, a passphrase or a row.

- [ ] **Step 1: Write `scripts/verify_backup.py`, in the style of `scripts/verify_copy_database.py`** (needs a Postgres in `DATABASE_URL` and the Postgres 16 tools and `gpg` on this machine; skips cleanly, exit 0, when they are missing, and says so). It fills a scratch database through `store_postgres` and `accounts` with invented people, holdings, sessions and saved research, including text with quotes, line breaks and non-Latin letters. Checks:
  - `backup` leaves exactly one file, whose name fits the pattern, that holds neither a planted email nor the text `PGDMP`; nothing is left in the temporary folder; exit code 0; one success signal (a local HTTP server counts them)
  - `rehearse` prints the true row count of every table; a wrong passphrase, a truncated file and a flipped byte each fail with a non-zero exit
  - `restore` into an empty database gives every table row for row the same as the source, except `sessions` and `user_sessions`, which are empty; ARGUS (`store_postgres` and `accounts`) can read a customer's book from it; a sequence-backed insert still works
  - `restore` into a database with one table refuses and changes nothing
  - an unreachable source and a missing passphrase each exit non-zero, send one `/fail` signal, and leave `BACKUP_DIR` empty
  - a folder that cannot be written fails; a signal address that does not answer does not
  - a host with `-pooler.` is changed (test the function by itself), and one without it is not
  - no run prints the database password or the passphrase
- [ ] **Step 2: Run it and see it fail** because the script does not exist
- [ ] **Step 3: Write the script and the Dockerfile**
- [ ] **Step 4: Run it and see it pass**; run `shellcheck` if it is there, and `bash -n`
- [ ] **Step 5: CI.** Add `verify_backup.py` beside the other Postgres harnesses, then a step that builds the image and runs `backup` and `rehearse` in it against the service container (`--network host`). Prove the image here only if a Docker daemon can be started; otherwise say it is untested
- [ ] **Step 6: Write `docs/BACKUPS.md`**: what is copied and how often; the setup (bucket in the service's region with public access prevention and a delete-after-30-days rule; passphrase in a password manager **and** Secret Manager; a service account of its own that reads two secrets and writes one bucket; `gcloud run jobs deploy --source`; a nightly Cloud Scheduler trigger; the optional Healthchecks address); the first run and what a good one prints; restoring; the monthly download to the owner's computer, replaced each time; what it costs. Check every flag against `gcloud ... --help`
- [ ] **Step 7: Update `CLAUDE.md` and `docs/DATABASE.md`; run `verify_docs.py`; commit**

---

### Task 2: Start without the database, and record deletions

**Files:**
- Modify: `store_postgres.py`, `db_power.py` (the exception only), `api.py`, `.env.example`, `docs/DATABASE.md` (sections 3 and "If the hours run out"), `docs/ACCOUNTS.md` (section 4), `CLAUDE.md` ("The Postgres connection", "Customer accounts")
- Test: `scripts/verify_db_power.py`, `scripts/verify_accounts.py`

**Why:** ARGUS connects at start-up and stops if it cannot. When Neon's monthly hours run out, the whole site would be down, although a visitor who is not signed in needs no database. Each cold start also wakes Neon and uses up those hours.

**Interfaces:**
- `DB_LAZY_START=1`: only counts when `DATABASE_URL` is set and `DB_AUTOSLEEP` is not on.
- `class DatabaseUnreachable(DatabaseUnavailable)` in `db_power.py`. A subclass, so that every existing `except DatabaseUnavailable: raise` in `api.py` lets it through.
- `store_postgres.lazy_start() -> bool`

**Behaviour with the setting on:**
- Start-up makes no connection. It checks the form of `DATABASE_URL` without the network, and a malformed one is fatal as today, without printing it.
- The first request that needs the database connects, creates the schema and seeds, as `_connect()` already does.
- A database that cannot be reached, at the first connection or later, raises `DatabaseUnreachable`. `api.py` answers `503`, `Retry-After: 60`, `{"error": "ARGUS cannot reach its database right now. Prices, charts and news still work. Please try again in a few minutes.", "code": "db_unreachable", "retry_after": 60}` and **no** `X-Argus-DB` header, so the browser does not retry for 12 minutes. It never calls the Cloud SQL API.
- A failure is remembered for 10 seconds: requests in that time get the same answer at once and do not queue behind `_lock` for a fresh 5-second attempt each.
- `/health` and every route a signed-out visitor uses work with the database down.

**Deletions:** when a customer deletes their account, log one line and send the owner a Telegram message through the existing `notify_telegram`, after the response (`BackgroundTasks`): `A customer deleted their account: <user id>. If you ever restore a backup older than <UTC date and time>, delete it again.` The account number only, never the name or email. Deleting an account that is already gone sends nothing.

- [ ] **Step 1: Write the failing checks.** `verify_db_power.py`: start-up in lazy mode makes no connection (count them); the first call connects, creates the schema and seeds; `DatabaseUnreachable` when the server is gone, at first use and after having worked, and recovery when it is back; the 10-second memory (count connection attempts) and that it ends; the exact 503 body and headers through `TestClient` on a real route; a signed-out `GET /api/session`, `/` and `/health` answer 200 with the database down; a malformed address stops the start-up and is not printed; with the setting off, the original `psycopg2` error and the fatal start-up are unchanged; with `DB_AUTOSLEEP` on, the setting changes nothing. `verify_accounts.py`: a deletion sends exactly one message holding the account number and neither name nor email, and a failing Telegram does not change the answer
- [ ] **Step 2: Run them and see them fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run them and see them pass**, then all the free harnesses and the Postgres ones
- [ ] **Step 5: Update the documentation.** Say plainly what the setting costs: a wrong but well-formed address no longer blocks a deploy, so sign in after every deploy to check
- [ ] **Step 6: Commit**

---

### Task 3: A public privacy page, and wording that matches the new behaviour

Starts after Task 2 is merged into the branch, because both change `api.py`. For this task alone, the rule against changing `static/` does not apply.

**Files:**
- Create: `static/privacy.html`, `static/js/privacy.js`
- Modify: `static/js/copy.js`, `static/index.html`, `static/style.css` (only if the page needs it), `static/js/*.js` (version number and one link), `api.py`, `.env.example`, `docs/ACCOUNTS.md`, `CLAUDE.md`
- Test: `scripts/verify_accounts.py`, `scripts/verify_hardening.py`

**Why:** A customer can only read what happens to their data after they reach the sign-in screen, and Google and payment companies ask for the address of a privacy page. Task 2 also sends something new about a customer to Telegram, and `ACCOUNT_PRIVACY` is a promise that has to say so.

**Behaviour:**
- `GET /privacy` is public, needs no database, and has the same page headers and policy as `/`. It is served even when the database is down.
- The words come from `copy.js`: the page's script imports `ACCOUNT_PRIVACY`, `PRIVACY_NOTE` and `DISCLAIMER` and writes them with `textContent`. No sentence is written twice. A `noscript` line says the page needs JavaScript.
- Headings: `PRIVACY`, `If you sign in with Google`, `If you ask the owner for a key`, `If you only look around`, `Contact`. The third is a new constant, `VISITOR_PRIVACY`: `If you use ARGUS without signing in, nothing about you is saved in its database. The server's log keeps your internet address, the pages and tickers you open and any question you type for research, as most websites do. Your browser keeps your display settings and recent searches on your own device.` Check each claim against the code first, and correct the sentence, not the code, where it is wrong.
- `CONTACT_EMAIL` (optional, `.env.example`): shown under `Contact`, escaped by the server. Without it the page says `Write to the person who gave you the address of this site.`
- The landing page and PROFILE link to `/privacy`.
- `ACCOUNT_PRIVACY`: the third entry adds `If you delete your account, the owner gets a Telegram message with your account number, so that a restored backup does not bring you back.` The last entry's `Copies in database backups expire later.` becomes `Copies in database backups are deleted within about 40 days.` (Thirty days in the bucket, and seven more before Google really removes a deleted file.)
- The note for `?signin=waking` says `ARGUS was asleep and is starting up`, which is wrong when the database cannot be reached. One sentence that is true in both cases replaces it: `ARGUS could not reach its database just now. Please sign in again in a few minutes.` Check where else that note's wording appears.
- Every `?v=` in `static/` goes to 49.

- [ ] **Step 1: Write the failing checks**: `/privacy` answers 200 signed out and with the database down, carries the page policy, holds no inline script, shows an escaped `CONTACT_EMAIL` (try `"><img src=x>`), and the fallback line without it; each constant is defined once
- [ ] **Step 2: Run them and see them fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run them, `verify_consistency.py` and the full free set; look at the page in a real browser at desktop and phone width with zero console errors and no request to another host**
- [ ] **Step 5: Commit**
