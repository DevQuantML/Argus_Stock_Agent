"""
store.py — SQLite persistence for profile, positions, watchlist, sessions.

Stdlib only (sqlite3 + hashlib.scrypt). No ORM: the queries are a dozen
one-liners and an ORM would be more code than it saves.

Design notes:
  * config.MY_PORTFOLIO / WATCHLIST are SEED DATA. bootstrap() copies them in
    on first run; after that this database is authoritative. That is what makes
    an edited or deleted position actually stick.
  * Every query is parameterised — no f-string SQL anywhere in this file.
  * Every ticker write goes through validate_ticker() so a malformed symbol
    cannot reach yfinance or a prompt via the database.
  * Session tokens are stored only as hashes. A database read must not yield
    a usable credential.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import accounts
from config import MY_PORTFOLIO, WATCHLIST
from tools.validator import validate_ticker

logger = logging.getLogger(__name__)

# `os.getenv("ARGUS_DB", default)` only falls back when the key is ABSENT —
# a .env line "ARGUS_DB=" (exactly what .env.example ships, and what a fresh
# `cp .env.example .env` produces) sets it to a PRESENT empty string, which
# getenv returns as-is. Path("") resolves to the cwd, and sqlite3.connect()
# on a directory fails with an opaque "unable to open database file" that
# gives no hint the cause is an env var, not a permissions problem. `or`
# treats "unset" and "set to empty" as the same request: use the default.
DB_PATH = Path(os.getenv("ARGUS_DB") or (Path(__file__).parent / "argus.db"))

SESSION_DAYS = 30

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS profile (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    name        TEXT NOT NULL DEFAULT '',
    experience  TEXT NOT NULL DEFAULT '',
    risk        TEXT NOT NULL DEFAULT '',
    horizon     TEXT NOT NULL DEFAULT '',
    sectors     TEXT NOT NULL DEFAULT '[]',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    ticker     TEXT PRIMARY KEY,
    shares     REAL,
    avg_cost   REAL,
    buy_date   TEXT,
    stop_loss  REAL,
    trim_at    REAL,
    tranches   TEXT NOT NULL DEFAULT '[]',
    thesis     TEXT NOT NULL DEFAULT '',
    sector     TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS watchlist (
    ticker      TEXT PRIMARY KEY,
    note        TEXT NOT NULL DEFAULT '',
    tranches    TEXT NOT NULL DEFAULT '[]',
    brent_gated INTEGER NOT NULL DEFAULT 0,
    exchange    TEXT NOT NULL DEFAULT '',
    sector      TEXT NOT NULL DEFAULT '',
    added_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    -- CHECKed like access_requests.status is; the same schema should not
    -- constrain one enum column and leave the security-relevant one open.
    -- Only lands on fresh databases (ADD COLUMN cannot add a CHECK), so it
    -- is belt-and-braces behind create_session's ValueError.
    tier       TEXT NOT NULL DEFAULT 'owner' CHECK (tier IN ('owner','guest')),
    guest_key_id INTEGER
);
-- Guest keys: time-boxed credentials the operator issues to other people.
-- Only the SHA-256 of the key is stored — a
-- database read must not yield a usable credential. key_prefix is the first
-- few characters, kept in the clear purely so the admin list can identify a
-- row; it is far too short to be guessed back into a key.
CREATE TABLE IF NOT EXISTS guest_keys (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash    TEXT NOT NULL UNIQUE,
    key_prefix  TEXT NOT NULL DEFAULT '',
    label       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    revoked_at  TEXT,
    dive_ticker TEXT,
    -- 'guest' (the 24h/5-stage/one-ticker key an operator hands to one
    -- person) or 'hr' (the AGENT_SECRET-derived preview key — see
    -- tools/hr_key.py). Deliberately NOT a new value in sessions.tier /
    -- research_runs.tier's own CHECK: those two columns are load-bearing
    -- CHECK constraints on a live database, and this project does not widen
    -- a CHECK on an existing table without a real migration story. An HR
    -- session is stored as an ordinary tier='guest' row; this column is what
    -- api.py's AuthCtx.role reads to tell the two apart.
    role        TEXT NOT NULL DEFAULT 'guest' CHECK (role IN ('guest','hr'))
);
-- Run-unit ledger for role='hr' keys. Shape differs from guest_key_uses
-- (PRIMARY KEY (key_id, module), one ticker only) because the HR budget is
-- "5 runs across ANY tickers, in EITHER mode" rather than one dive welded to
-- one ticker — a materially different rule, not a variant of the guest one,
-- so it gets its own ledger rather than an overloaded reuse of the guest
-- table. A "run" is a (ticker, mode) pair; `unit` is the specific stage
-- claimed within it (report/context/policy/patterns/synthesis for
-- mode='staged', 'court' for mode='court'). The PRIMARY KEY is the
-- check-and-set for "this exact stage of this run already happened", the
-- same pattern guest_key_uses uses for the identical reason: the four
-- module GETs of one staged run overlap in flight, so there is no room for
-- a read-then-write window.
CREATE TABLE IF NOT EXISTS key_run_units (
    key_id  INTEGER NOT NULL,
    ticker  TEXT NOT NULL,
    mode    TEXT NOT NULL,
    unit    TEXT NOT NULL,
    used_at TEXT NOT NULL,
    PRIMARY KEY (key_id, ticker, mode, unit)
);
-- One row per consumed stage of a guest's single included deep dive. The
-- PRIMARY KEY is the budget: an INSERT that violates it is a stage already
-- spent, which makes claiming a unit a single atomic statement rather than a
-- read-then-write with a race between the two.
CREATE TABLE IF NOT EXISTS guest_key_uses (
    key_id  INTEGER NOT NULL,
    module  TEXT NOT NULL,
    used_at TEXT NOT NULL,
    PRIMARY KEY (key_id, module)
);
-- Access requests from people who want a key. Deliberately no IP column: the
-- rate limiting is in-memory anyway, and its absence is what lets the privacy
-- note promise that only an email, an optional note and a timestamp are kept.
CREATE TABLE IF NOT EXISTS access_requests (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    email      TEXT NOT NULL,
    email_norm TEXT NOT NULL UNIQUE,
    note       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending','approved','denied')),
    created_at TEXT NOT NULL,
    decided_at TEXT,
    -- 'form' or 'google'. Someone who came through Google signs in with it, so
    -- approving them must not also mint a guest key to the owner's book.
    via        TEXT NOT NULL DEFAULT 'form'
);
CREATE TABLE IF NOT EXISTS outlook (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- Saved research artifacts — owner and guest only. Anonymous visitor/BYOK
-- research is deliberately NOT persisted here: there is no session to scope
-- it to, and it is funded by a stranger's own key, so writing it to the
-- operator's disk would be a privacy and unbounded-growth liability this
-- project has avoided everywhere else (that tier gets a localStorage-only
-- recall on the frontend instead). guest_key_id is NULL for an owner row and
-- a specific key's id for a guest row — the pair (tier, guest_key_id) is the
-- scope every read is filtered by, so one guest can never read another
-- guest's or the owner's saved research by guessing an id.
CREATE TABLE IF NOT EXISTS research_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker       TEXT NOT NULL,
    mode         TEXT NOT NULL CHECK (mode IN ('full','synthesis','model_court')),
    tier         TEXT NOT NULL CHECK (tier IN ('owner','guest')),
    guest_key_id INTEGER,
    payload      TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_research_runs_scope
    ON research_runs (tier, guest_key_id, ticker, created_at);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Newest N runs kept per (tier, guest_key_id, ticker) scope — SQLite on a
# small mounted volume must not grow unbounded from research history alone.
# Enforced in save_research_run(), not as a periodic sweep, so the bound
# holds from the very first write rather than however long until a sweep
# next runs.
RESEARCH_HISTORY_LIMIT = 20
# And a total for one guest or preview key.
RESEARCH_TOTAL_LIMIT = 100

_now = lambda: datetime.now(timezone.utc).isoformat()


def _connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Built in a local variable and only published to the module global
        # on full success — if any step below raises, _conn stays None and
        # the next call retries initialisation from scratch, instead of
        # every future caller silently reusing a half-set-up connection.
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(_SCHEMA + accounts.SCHEMA)
        _migrate(conn)
        conn.commit()
        _conn = conn
    return _conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a table's CREATE TABLE IF NOT EXISTS ran.

    IF NOT EXISTS only creates a table on a fresh database — it is a no-op
    against an existing file, so a new column needs an explicit ALTER TABLE
    here or it silently never appears on any database that predates it.
    Inspecting the live schema (PRAGMA table_info) rather than tracking a
    version counter makes running this twice a no-op by construction.

    Every ALTER is wrapped because _connect() has no lock of its own; two
    threads can both observe _conn is None and both reach this line before
    either commits. Whichever loses that race hits "duplicate column name"
    — which only ever means the other thread just added it — so it's caught
    and ignored rather than left to fail the request. Only the thread that
    actually adds a column runs that column's backfill, so a backfill never
    runs twice.
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
    # DEFAULT 'owner' is load-bearing: every session row predating this
    # column could only have been created by presenting AGENT_SECRET, so
    # backfilling them as owner sessions is correct — and SQLite only
    # accepts ADD COLUMN ... NOT NULL when a non-null default is supplied.
    if "tier" not in cols:
        try:
            conn.execute("ALTER TABLE sessions ADD COLUMN tier TEXT NOT NULL DEFAULT 'owner'")
        except sqlite3.OperationalError:
            pass
    if "guest_key_id" not in cols:
        try:
            conn.execute("ALTER TABLE sessions ADD COLUMN guest_key_id INTEGER")
        except sqlite3.OperationalError:
            pass

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(guest_keys)")}
    if "role" not in cols:
        try:
            # SQLite's ADD COLUMN cannot carry a CHECK constraint added after
            # the fact — the CHECK in _SCHEMA above only binds a table created
            # fresh by this statement. Every existing row predates the 'hr'
            # role by construction, so DEFAULT 'guest' is the correct and only
            # backfill: no ALTER TABLE ... ADD COLUMN ... CHECK (...) syntax
            # exists in SQLite, and the column would otherwise silently accept
            # any string on a database that migrated rather than started fresh.
            conn.execute("ALTER TABLE guest_keys ADD COLUMN role TEXT NOT NULL DEFAULT 'guest'")
        except sqlite3.OperationalError:
            pass

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(access_requests)")}
    if "via" not in cols:
        try:
            conn.execute("ALTER TABLE access_requests ADD COLUMN via TEXT NOT NULL DEFAULT 'form'")
        except sqlite3.OperationalError:
            pass

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(watchlist)")}
    if "sector" not in cols:
        try:
            conn.execute("ALTER TABLE watchlist ADD COLUMN sector TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            return

        # bootstrap() only seeds sector on first run and never re-runs, so a
        # watchlist row that existed before this column did would otherwise
        # be stuck at '' forever. Backfill from config for anything that
        # matches and is still blank; anything already set (or not in
        # config) is left alone.
        for ticker, cfg in WATCHLIST.items():
            sector = cfg.get("sector") or ""
            if sector:
                conn.execute(
                    "UPDATE watchlist SET sector = ? WHERE ticker = ? AND sector = ''",
                    (sector, ticker),
                )


def _rows(sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        return _connect().execute(sql, args).fetchall()


def _exec(sql: str, args: tuple = ()) -> None:
    # `with conn` commits, or rolls back if the statement fails, so the
    # connection is ready for the next write.
    with _lock, _connect() as c:
        c.execute(sql, args)


@contextmanager
def txn():
    """One write transaction for accounts.py. Yields run(sql, args), which
    returns (rows, rowcount). Holds _lock: nothing inside may call _rows(),
    _exec() or another txn()."""
    with _lock:
        c = _connect()
        c.execute("BEGIN IMMEDIATE")

        def run(sql: str, args: tuple = ()):
            cur = c.execute(sql, args)
            return cur.fetchall(), cur.rowcount

        try:
            yield run
        except BaseException:
            c.rollback()
            raise
        c.commit()


def _loads(s: str, fallback):
    try:
        v = json.loads(s)
        return v if v is not None else fallback
    except (json.JSONDecodeError, TypeError):
        return fallback


# ── Bootstrap ─────────────────────────────────────────────────────────────

def bootstrap() -> None:
    """Seed positions/watchlist from config on first run only.

    Guarded by a meta flag rather than by row count: if the user deletes every
    position on purpose, re-seeding on the next boot would resurrect them.
    """
    _connect()
    if _rows("SELECT value FROM meta WHERE key = ?", ("seeded",)):
        return

    for ticker, cfg in MY_PORTFOLIO.items():
        try:
            t = validate_ticker(ticker)
        except ValueError:
            logger.warning("bootstrap: skipping invalid portfolio ticker %r", ticker)
            continue
        _exec(
            """INSERT OR IGNORE INTO positions
               (ticker, shares, avg_cost, buy_date, stop_loss, trim_at, tranches, thesis, sector)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (t, cfg.get("shares"), cfg.get("avg_cost"), None,
             cfg.get("stop_loss"), cfg.get("trim_at"),
             json.dumps(cfg.get("tranches") or []),
             cfg.get("thesis") or "", cfg.get("sector") or ""),
        )

    for ticker, cfg in WATCHLIST.items():
        try:
            t = validate_ticker(ticker)
        except ValueError:
            logger.warning("bootstrap: skipping invalid watchlist ticker %r", ticker)
            continue
        _exec(
            """INSERT OR IGNORE INTO watchlist
               (ticker, note, tranches, brent_gated, exchange, sector, added_at)
               VALUES (?,?,?,?,?,?,?)""",
            (t, cfg.get("thesis") or "", json.dumps(cfg.get("tranches") or []),
             1 if cfg.get("brent_gated") else 0, cfg.get("exchange") or "",
             cfg.get("sector") or "", _now()),
        )

    _exec("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", ("seeded", _now()))
    logger.info("store: seeded %d positions, %d watchlist entries from config",
                len(MY_PORTFOLIO), len(WATCHLIST))


# ── Positions ─────────────────────────────────────────────────────────────

def positions() -> dict[str, dict]:
    """All holdings, shaped like config.MY_PORTFOLIO so callers are unchanged."""
    out = {}
    for r in _rows("SELECT * FROM positions ORDER BY ticker"):
        out[r["ticker"]] = {
            "shares": r["shares"], "avg_cost": r["avg_cost"], "buy_date": r["buy_date"],
            "stop_loss": r["stop_loss"], "trim_at": r["trim_at"],
            "tranches": _loads(r["tranches"], []),
            "thesis": r["thesis"], "sector": r["sector"],
        }
    return out


def upsert_position(ticker: str, data: dict) -> str:
    """Partial update: `data` must contain only the keys the caller set.

    Callers pass model_dump(exclude_unset=True) — an omitted key keeps its
    stored value rather than being overwritten with a default.

    The read (existing row) and the write (merged INSERT/UPDATE) run inside
    ONE held transaction, not two independent positions()/_exec() calls —
    each of those takes and releases _lock separately, which left a window
    for a lost update: two nearly-simultaneous partial updates (e.g. two
    browser tabs, or a double-submit) could both read the same pre-update
    row before either writes, and whichever commits second silently reverts
    the other's field back to what IT read, even though it never touched
    that field — exclude_unset=True's per-field-patch semantics are exactly
    what makes a full-row overwrite masquerade as a safe partial one.
    consume_guest_unit() below already holds one BEGIN IMMEDIATE transaction
    for the identical reason; this does the same.
    """
    t = validate_ticker(ticker)
    with _lock:
        c = _connect()
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT * FROM positions WHERE ticker = ?", (t,)).fetchone()
            existing = {} if row is None else {
                "shares": row["shares"], "avg_cost": row["avg_cost"], "buy_date": row["buy_date"],
                "stop_loss": row["stop_loss"], "trim_at": row["trim_at"],
                "tranches": _loads(row["tranches"], []),
                "thesis": row["thesis"], "sector": row["sector"],
            }
            merged = {**existing, **data}
            c.execute(
                """INSERT INTO positions
                     (ticker, shares, avg_cost, buy_date, stop_loss, trim_at, tranches, thesis, sector)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ticker) DO UPDATE SET
                     shares=excluded.shares, avg_cost=excluded.avg_cost, buy_date=excluded.buy_date,
                     stop_loss=excluded.stop_loss, trim_at=excluded.trim_at,
                     tranches=excluded.tranches, thesis=excluded.thesis, sector=excluded.sector""",
                (t, merged.get("shares"), merged.get("avg_cost"), merged.get("buy_date"),
                 merged.get("stop_loss"), merged.get("trim_at"),
                 json.dumps(merged.get("tranches") or []),
                 merged.get("thesis") or "", merged.get("sector") or ""),
            )
        except Exception:
            c.rollback()
            raise
        c.commit()
    return t


def delete_position(ticker: str) -> bool:
    t = validate_ticker(ticker)
    with _lock:
        c = _connect()
        cur = c.execute("DELETE FROM positions WHERE ticker = ?", (t,))
        c.commit()
        return cur.rowcount > 0


# ── Watchlist ─────────────────────────────────────────────────────────────

def watchlist() -> dict[str, dict]:
    out = {}
    for r in _rows("SELECT * FROM watchlist ORDER BY ticker"):
        out[r["ticker"]] = {
            "thesis": r["note"], "note": r["note"],
            "tranches": _loads(r["tranches"], []) or None,
            "brent_gated": bool(r["brent_gated"]),
            "exchange": r["exchange"] or None,
            "sector": r["sector"] or None,
        }
    return out


def add_watch(ticker: str, note: str = "", sector: str = "") -> str:
    t = validate_ticker(ticker)
    _exec(
        """INSERT INTO watchlist (ticker, note, tranches, brent_gated, exchange, sector, added_at)
           VALUES (?,?,'[]',0,'',?,?)
           ON CONFLICT(ticker) DO UPDATE SET
               note=excluded.note,
               -- Only overwrite sector when a non-blank one was supplied.
               -- add_watch(t, note) with no sector is the common re-add path
               -- (the command line's `add PLTR "thesis"`), and excluded.sector
               -- is '' there — assigning it unconditionally would silently wipe
               -- a sector already set, and a blank sector matches no geo event
               -- at all, so the ticker would quietly drop out of the panel.
               sector=CASE WHEN excluded.sector != '' THEN excluded.sector
                           ELSE watchlist.sector END""",
        (t, (note or "")[:500], (sector or "")[:80], _now()),
    )
    return t


def delete_watch(ticker: str) -> bool:
    t = validate_ticker(ticker)
    with _lock:
        c = _connect()
        cur = c.execute("DELETE FROM watchlist WHERE ticker = ?", (t,))
        c.commit()
        return cur.rowcount > 0


# ── Profile ───────────────────────────────────────────────────────────────

_EXPERIENCE = {"new", "intermediate", "professional"}
_RISK       = {"conservative", "balanced", "aggressive"}
_HORIZON    = {"under1y", "1to3y", "3to5y", "over5y"}


def profile() -> dict | None:
    r = _rows("SELECT * FROM profile WHERE id = 1")
    if not r:
        return None
    p = r[0]
    return {
        "name": p["name"], "experience": p["experience"], "risk": p["risk"],
        "horizon": p["horizon"], "sectors": _loads(p["sectors"], []),
        "created_at": p["created_at"], "updated_at": p["updated_at"],
    }


def save_profile(data: dict) -> dict:
    """Whitelist every field — free-form values must not reach the UI or prompts."""
    name = str(data.get("name") or "").strip()[:60]
    exp  = data.get("experience") if data.get("experience") in _EXPERIENCE else "intermediate"
    risk = data.get("risk")       if data.get("risk")       in _RISK       else "balanced"
    hor  = data.get("horizon")    if data.get("horizon")    in _HORIZON    else "1to3y"
    sectors = [str(s)[:40] for s in (data.get("sectors") or [])][:12]

    now = _now()
    existing = profile()
    _exec(
        """INSERT INTO profile (id, name, experience, risk, horizon, sectors, created_at, updated_at)
           VALUES (1,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
             name=excluded.name, experience=excluded.experience, risk=excluded.risk,
             horizon=excluded.horizon, sectors=excluded.sectors, updated_at=excluded.updated_at""",
        (name, exp, risk, hor, json.dumps(sectors),
         existing["created_at"] if existing else now, now),
    )
    return profile()


# ── Sessions ──────────────────────────────────────────────────────────────

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _session_hash(token: str) -> str:
    # Keyed with the owner's password, so changing it signs sessions out.
    # Read at call time, like everywhere else that uses it.
    secret = os.getenv("AGENT_SECRET") or ""
    return hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def create_session(tier: str = "owner", guest_key_id: int | None = None,
                   expires_at: datetime | None = None) -> tuple[str, datetime]:
    """Return (raw_token, expires_at). Only the hash is persisted.

    Defaults reproduce the previous behaviour exactly — a 30-day owner session
    — so existing callers need no change.

    A guest session passes the *key's* expiry as expires_at rather than
    now + 24h. Redeeming a key in its 23rd hour must yield a one-hour session,
    never a fresh 24, or the key's lifetime would restart on every unlock.
    """
    if tier not in ("owner", "guest"):
        raise ValueError(f"unknown session tier: {tier!r}")
    token = secrets.token_urlsafe(32)
    expires = expires_at or (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS))
    _exec("INSERT INTO sessions (token_hash, created_at, expires_at, tier, guest_key_id) "
          "VALUES (?,?,?,?,?)",
          (_session_hash(token), _now(), expires.isoformat(), tier, guest_key_id))
    return token, expires


def session_info(token: str) -> dict | None:
    """Resolve a session token to {tier, guest_key_id, expires_at}, or None.

    This replaced a bool-returning session_valid(). The boolean was the whole
    problem: api.py treats any valid session as a full credential, so once
    guest keys exist a guest would be indistinguishable from the operator and
    could spend on routes that have no budget concept at all.

    A guest session is valid only while its key is *also* valid. The LEFT JOIN
    is what makes revocation and the 24-hour wall bite immediately rather than
    at the cookie's own expiry — a revoked key kills its live sessions on their
    very next request.
    """
    if not token:
        return None
    rows = _rows(
        """SELECT s.expires_at, s.tier, s.guest_key_id, g.role AS key_role,
                  g.revoked_at AS key_revoked, g.expires_at AS key_expires
             FROM sessions s
             LEFT JOIN guest_keys g ON g.id = s.guest_key_id
            WHERE s.token_hash = ?""",
        (_session_hash(token),),
    )
    if not rows:
        return None
    r = rows[0]
    now = datetime.now(timezone.utc)

    try:
        if datetime.fromisoformat(r["expires_at"]) < now:
            destroy_session(token)
            return None
    except ValueError:
        return None

    if r["tier"] == "guest":
        # A guest row whose key vanished is not a usable session. Fail closed:
        # every one of these means the key is gone, dead, or past its wall.
        if r["guest_key_id"] is None or r["key_expires"] is None:
            destroy_session(token)
            return None
        if r["key_revoked"]:
            destroy_session(token)
            return None
        try:
            if datetime.fromisoformat(r["key_expires"]) < now:
                destroy_session(token)
                return None
        except ValueError:
            return None

    # role distinguishes an ordinary guest key from the HR preview key within
    # the same tier='guest' storage row — see AuthCtx's own docstring in
    # api.py for why this is a second axis rather than a third tier value.
    # An owner row has no guest_keys join at all, so key_role is NULL there;
    # 'owner' is the correct, only sensible role for that case.
    role = r["key_role"] if r["tier"] == "guest" else "owner"
    return {"tier": r["tier"], "guest_key_id": r["guest_key_id"],
            "expires_at": r["expires_at"], "role": role}


def destroy_session(token: str) -> None:
    if token:
        _exec("DELETE FROM sessions WHERE token_hash = ?", (_session_hash(token),))


def purge_expired_sessions() -> None:
    _exec("DELETE FROM sessions WHERE expires_at < ?", (_now(),))


# ── Guest keys ────────────────────────────────────────────────────────────
# A guest key is a 24-hour credential the operator hands to one person. It
# buys exactly one full research dive on exactly one ticker; everything free
# stays unlimited for its lifetime.
#
# THREADING NOTE for everything below: _lock is a plain, NON-reentrant
# threading.Lock, and _rows()/_exec() each acquire it. Any function here that
# holds the lock must therefore talk to the raw connection directly. Calling
# _rows() or _exec() from inside a `with _lock:` block deadlocks the process on
# the first request that reaches it. The surrounding file's idiom is the
# opposite, which is exactly why this is spelled out.

GUEST_HOURS = 24


def _expired(iso: str) -> bool:
    """True when an ISO timestamp is in the past, or unparseable.

    Fails closed on a bad value: a timestamp we cannot read is not evidence
    that a credential is still live. Every expiry test on a guest key goes
    through here so the fail-closed rule cannot differ between them.
    """
    try:
        return datetime.fromisoformat(iso) < datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return True


# The five paid stages of one dive: four module GETs plus the synthesis POST.
GUEST_MODULES = ("report", "context", "policy", "patterns", "synthesis")


def create_guest_key(label: str = "", hours: int = GUEST_HOURS) -> tuple[int, str, datetime]:
    """Mint a key. Returns (id, raw_key, expires_at); the raw key is shown once.

    Only the SHA-256 is persisted —
    a database read must not yield a usable credential. key_prefix keeps the
    first few characters in the clear so the operator's admin list can identify
    a row; at 6 characters it is far too short to be guessed back into a key.
    """
    raw = "gk_" + secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=hours)
    with _lock:
        c = _connect()
        cur = c.execute(
            "INSERT INTO guest_keys (key_hash, key_prefix, label, created_at, expires_at) "
            "VALUES (?,?,?,?,?)",
            (_hash_token(raw), raw[:6], (label or "")[:254], _now(), expires.isoformat()),
        )
        c.commit()
        return cur.lastrowid, raw, expires


def guest_key_for(raw_key: str) -> dict | None:
    """Look a key up by hash. Returns the row plus a 'dead' reason, or None.

    Hash-indexed rather than a loop of constant-time comparisons over every
    stored key: any timing signal from the lookup concerns the digest, not the
    key, and turning that into a key needs a preimage attack.

    Scoped to role='guest' — WITHOUT this, a stale HR row (created by an
    earlier AGENT_SECRET, before the operator rotated it) stays sitting in
    this same table forever, and POST /api/session's own fallthrough calls
    this exact function once hr_key_ok() correctly rejects the now-mismatched
    key. A role-blind lookup would then find that old row by hash and hand
    the caller a genuine tier='guest' session off a credential the operator
    believed they had just killed by rotating their password — reproduced
    live while verifying this feature, not a hypothetical. role='hr' rows are
    looked up exclusively through find_or_create_derived_key()/hr_key_row(),
    both scoped the same way from the other side, so the two credential
    spaces never cross.

    'dead' distinguishes revoked from expired so POST /api/session can say
    something true. That leaks nothing — the caller already holds the key.
    """
    if not raw_key:
        return None
    rows = _rows("SELECT * FROM guest_keys WHERE key_hash = ? AND role = 'guest'",
                 (_hash_token(raw_key),))
    if not rows:
        return None
    r = dict(rows[0])
    r["dead"] = None
    if r["revoked_at"]:
        r["dead"] = "revoked"
    elif _expired(r["expires_at"]):
        r["dead"] = "expired"
    return r


def guest_usage(key_id: int) -> dict:
    """The guest's allowance, in the exact shape the frontend contract needs.

    modules_used is a count, never a boolean. The budget is five separately
    consumable stages, so a guest one stage in has four left — reporting that
    as "used" would tell them their dive is gone while most of it remains.
    """
    rows = _rows("SELECT * FROM guest_keys WHERE id = ?", (key_id,))
    if not rows:
        return {"expires_at": None, "dive_ticker": None, "modules_total": len(GUEST_MODULES),
                "modules_used": 0, "exhausted": True, "revoked": True}
    r = rows[0]
    used = _rows("SELECT module FROM guest_key_uses WHERE key_id = ?", (key_id,))
    n = len(used)
    return {
        "expires_at":    r["expires_at"],
        "dive_ticker":   r["dive_ticker"],
        "modules_total": len(GUEST_MODULES),
        "modules_used":  n,
        "exhausted":     n >= len(GUEST_MODULES),
        "revoked":       bool(r["revoked_at"]),
    }


def list_guest_keys() -> list[dict]:
    """Admin listing of ordinary guest keys. Never returns key_hash — that is
    the credential material.

    Scoped to role='guest' deliberately: the HR preview key is a materially
    different credential (5 runs across any ticker, not one dive on one) and
    gets its own admin-panel card via hr_key_row()/hr_usage(), not a row in
    this list that would need a special-cased column layout to explain.
    """
    out = []
    for r in _rows("SELECT * FROM guest_keys WHERE role = 'guest' ORDER BY created_at DESC"):
        usage = guest_usage(r["id"])
        expired = _expired(r["expires_at"])
        out.append({
            "id": r["id"], "key_prefix": r["key_prefix"], "label": r["label"],
            "created_at": r["created_at"], "expires_at": r["expires_at"],
            "revoked": bool(r["revoked_at"]), "expired": expired,
            "dive_ticker": r["dive_ticker"],
            "modules_used": usage["modules_used"], "modules_total": usage["modules_total"],
        })
    return out


def revoke_guest_key(key_id: int) -> bool:
    """Revoke a key and drop its sessions in the same breath.

    session_info()'s JOIN already makes any surviving cookie dead on its next
    request; deleting the rows as well means the session does not linger in the
    table waiting for an expiry that no longer matters.
    """
    with _lock, _connect() as c:
        cur = c.execute(
            "UPDATE guest_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (_now(), key_id),
        )
        c.execute("DELETE FROM sessions WHERE guest_key_id = ?", (key_id,))
        return cur.rowcount > 0


def revoke_all_guest_access() -> int:
    """Kill switch for guests: revokes every key and ends every guest session.

    Changing AGENT_SECRET also signs everyone out, but a guest key that is
    still valid can be redeemed again. This ends the keys, secret unchanged."""
    with _lock:
        c = _connect()
        cur = c.execute("UPDATE guest_keys SET revoked_at = ? WHERE revoked_at IS NULL", (_now(),))
        c.execute("DELETE FROM sessions WHERE tier = 'guest'")
        c.commit()
        return cur.rowcount


def revoke_other_owner_sessions(current_token: str) -> int:
    """Kill every owner session except the caller's own.

    revoke_all_guest_access() only ever touched tier='guest' rows by design —
    there was no path to cut off a specific compromised owner session (a
    stolen cookie, a shared machine) short of direct DB surgery. This is that
    path. Scoped to "other" deliberately: the admin calling it must not lock
    themselves out mid-use, so their own current session survives.
    """
    with _lock:
        c = _connect()
        cur = c.execute(
            "DELETE FROM sessions WHERE tier = 'owner' AND token_hash != ?",
            (_session_hash(current_token),),
        )
        c.commit()
        return cur.rowcount


# ── Guest budget ──────────────────────────────────────────────────────────

def consume_guest_unit(key_id: int, ticker: str, module: str) -> str:
    """Claim one stage of the guest's dive.

    Returns 'ok' | 'used' | 'other_ticker' | 'expired' | 'revoked' | 'missing'.

    The whole thing runs in one BEGIN IMMEDIATE transaction on the raw
    connection. Two guarantees come out of that:

      * The INSERT's PRIMARY KEY(key_id, module) is the check-and-set. There is
        no "read whether it is used, then mark it used" window for a second
        concurrent request to slip through — the four module calls of a staged
        run can and do overlap.
      * dive_ticker is bound by a conditional UPDATE (... WHERE dive_ticker IS
        NULL) and then re-read. Two simultaneous first-calls for different
        tickers cannot both win: one sets it, the other reads back the winner's
        value and is refused.
    """
    t = validate_ticker(ticker)
    if module not in GUEST_MODULES:
        raise ValueError(f"unknown guest module: {module!r}")

    with _lock:
        c = _connect()
        c.execute("BEGIN IMMEDIATE")
        # One exit point, deliberately. The outcome is computed into `result`
        # and committed once, below.
        #
        # This was `try: … return … finally: c.commit()`. The bare finally
        # committed whatever a FAILED transaction had already written — in
        # practice the conditional UPDATE binding dive_ticker — leaving a guest
        # with a key welded to a ticker it consumed no stage on, refused 409 on
        # every other symbol, and nothing logged.
        #
        # The obvious repair (`except: rollback; raise` / `else: commit`) is
        # WRONG here and silently so: an `else` clause does not run when the
        # try block exits via `return`, and every branch below returns. The
        # commit never happened, the transaction stayed open, and the next
        # BEGIN IMMEDIATE died with "cannot start a transaction within a
        # transaction" — which is exactly why the original reached for finally.
        try:
            row = c.execute("SELECT * FROM guest_keys WHERE id = ?", (key_id,)).fetchone()
            if row is None:
                result = "missing"
            elif row["revoked_at"]:
                result = "revoked"
            elif _expired(row["expires_at"]):
                result = "expired"
            else:
                c.execute(
                    "UPDATE guest_keys SET dive_ticker = ? WHERE id = ? AND dive_ticker IS NULL",
                    (t, key_id),
                )
                bound = c.execute(
                    "SELECT dive_ticker FROM guest_keys WHERE id = ?", (key_id,)
                ).fetchone()["dive_ticker"]
                if bound != t:
                    result = "other_ticker"
                else:
                    try:
                        c.execute(
                            "INSERT INTO guest_key_uses (key_id, module, used_at) "
                            "VALUES (?,?,?)",
                            (key_id, module, _now()),
                        )
                        result = "ok"
                    except sqlite3.IntegrityError:
                        result = "used"
        except Exception:
            c.rollback()
            logger.error("consume_guest_unit failed (key_id=%s ticker=%s module=%s)",
                         key_id, t, module, exc_info=True)
            raise

        c.commit()
        return result


def refund_guest_unit(key_id: int, module: str) -> None:
    """Give a stage back when it cost nothing.

    Called only when the provider was never configured, which raises before any
    network call — so no money moved and charging for it would be theft of an
    allowance. Any other failure keeps the unit: the call may well have been
    billed upstream.

    Deliberately does NOT unbind dive_ticker. "One dive, one ticker" stays a
    rule with no exceptions to explain in the interface, and a guest whose dive
    genuinely died needs a new key, not a second target.
    """
    _exec("DELETE FROM guest_key_uses WHERE key_id = ? AND module = ?", (key_id, module))


# ── HR preview key ────────────────────────────────────────────────────────
# A single AGENT_SECRET-derived credential (tools/hr_key.py) for handing the
# terminal to someone outside the guest-key flow — a recruiter, a hiring
# manager — without ever giving them the password itself. Stored as an
# ordinary guest_keys row with role='hr': it rides every guarantee a guest
# key already has (session_info()'s LEFT JOIN kills its sessions the instant
# it is revoked or past expires_at) and adds only what is actually
# different — a budget of 5 whole RUNS across any ticker and either mode,
# tracked in key_run_units, rather than one dive welded to one ticker.
#
# There is no minting step and the key is never persisted anywhere on its
# own (see tools/hr_key.py's docstring for why) — the row is created lazily,
# the first time the derived key is ever redeemed at POST /api/session, by
# find_or_create_derived_key() below.

HR_RUN_BUDGET = 5
HR_KEY_LABEL = "HR preview key"
# expires_at is NOT NULL in the schema (guest_keys predates any credential
# with a nullable expiry), so this row needs *some* value to satisfy it. It
# is not the functional wall — HR_RUN_BUDGET is — it exists purely so the
# column constraint holds; 365 days comfortably outlives a review cycle, and
# rotating AGENT_SECRET (which changes the derived string itself, and with
# it which row future redemptions look up) is the real "make the old one
# stop working" lever.
HR_KEY_LIFETIME_DAYS = 365


def find_or_create_derived_key(raw_key: str) -> dict:
    """Look up the HR row by the raw key, creating it on first redemption.
    Hashes internally, same as guest_key_for() — a database read must never
    be the thing that produces a usable credential.

    Never accepts an arbitrary key on trust: the caller (POST /api/session)
    must already have proven `raw_key` against tools.hr_key.hr_key_ok()
    before this is ever reached, so "look up or create" here can only ever
    describe the ONE row this process's current AGENT_SECRET derives — this
    is not a general key-minting path.

    Races the INSERT against key_hash's UNIQUE constraint rather than
    locking out a second concurrent first-redemption: if the same HR link is
    opened by two people in the same instant, both should get the one real
    row, not one of them an error.
    """
    key_hash = _hash_token(raw_key)
    with _lock:
        c = _connect()
        row = c.execute("SELECT * FROM guest_keys WHERE key_hash = ? AND role = 'hr'",
                         (key_hash,)).fetchone()
        if row is not None:
            return dict(row)

        expires = datetime.now(timezone.utc) + timedelta(days=HR_KEY_LIFETIME_DAYS)
        try:
            cur = c.execute(
                "INSERT INTO guest_keys (key_hash, key_prefix, label, created_at, "
                "expires_at, role) VALUES (?,?,?,?,?,'hr')",
                (key_hash, raw_key[:6], HR_KEY_LABEL, _now(), expires.isoformat()),
            )
            c.commit()
            row_id = cur.lastrowid
        except sqlite3.IntegrityError:
            # Lost the race to a concurrent first redemption of the same key.
            # The winner's row is what both callers want — not an error.
            c.rollback()
            row = c.execute("SELECT * FROM guest_keys WHERE key_hash = ?",
                             (key_hash,)).fetchone()
            return dict(row)

        row = c.execute("SELECT * FROM guest_keys WHERE id = ?", (row_id,)).fetchone()
        return dict(row)


def hr_key_row(raw_key: str) -> dict | None:
    """Look up the HR row by the raw key WITHOUT creating it — for the admin
    panel, which must show 'no runs yet' before the key has ever been
    redeemed. Contrast with find_or_create_derived_key(), which always wants
    a row to exist because it backs an actual session creation.
    """
    rows = _rows("SELECT * FROM guest_keys WHERE key_hash = ? AND role = 'hr'",
                 (_hash_token(raw_key),))
    return dict(rows[0]) if rows else None


def hr_usage(key_id: int) -> dict:
    """The HR key's allowance, in the shape _budget_gate and the frontend need.

    Counts RUNS — distinct (ticker, mode) pairs ever claimed — not
    individual module stages: the HR budget's unit is coarser than a
    guest's by design (5 whole dives across any tickers, not 5 stages of
    one). 'not found' reads as exhausted/revoked, matching guest_usage()'s
    own fail-closed rule for a row that no longer exists.
    """
    rows = _rows("SELECT revoked_at, expires_at FROM guest_keys WHERE id = ? AND role = 'hr'",
                 (key_id,))
    if not rows:
        return {"runs_total": HR_RUN_BUDGET, "runs_used": 0, "runs_left": 0,
                "exhausted": True, "revoked": True, "slots": []}
    r = rows[0]
    slots = _rows("SELECT DISTINCT ticker, mode FROM key_run_units WHERE key_id = ?", (key_id,))
    used = len(slots)
    return {
        "runs_total": HR_RUN_BUDGET,
        "runs_used": used,
        "runs_left": max(0, HR_RUN_BUDGET - used),
        "exhausted": used >= HR_RUN_BUDGET,
        "revoked": bool(r["revoked_at"]),
        "slots": [{"ticker": s["ticker"], "mode": s["mode"]} for s in slots],
    }


def consume_run_unit(key_id: int, ticker: str, mode: str, unit: str) -> str:
    """Claim one stage of an HR key's run budget.

    Returns 'ok' | 'used' | 'exhausted' | 'expired' | 'revoked' | 'missing'.

    A "run" is a (ticker, mode) pair. Up to HR_RUN_BUDGET distinct runs may
    ever be STARTED, but every stage within an already-started run stays
    claimable regardless of budget — 'used' means THIS exact stage was
    already claimed, not that the allowance is gone, matching
    consume_guest_unit()'s own distinction and the plan's intent that
    deselecting modules in the cost modal must not forfeit the rest of that
    same run.

    Same transactional shape as consume_guest_unit(), for the same reason:
    one BEGIN IMMEDIATE, one exit point at the bottom (a bare `finally` here
    would commit a failed transaction's partial writes — see that function's
    own comment for the concrete bug that taught this), and the
    PRIMARY KEY (key_id, ticker, mode, unit) on key_run_units is the
    check-and-set for "already claimed" so the four module calls of one
    staged run can overlap with no read-then-write window.
    """
    t = validate_ticker(ticker)
    if mode not in ("staged", "court"):
        raise ValueError(f"unknown run mode: {mode!r}")

    with _lock:
        c = _connect()
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute(
                "SELECT * FROM guest_keys WHERE id = ? AND role = 'hr'", (key_id,)
            ).fetchone()
            if row is None:
                result = "missing"
            elif row["revoked_at"]:
                result = "revoked"
            elif _expired(row["expires_at"]):
                result = "expired"
            else:
                already = c.execute(
                    "SELECT 1 FROM key_run_units WHERE key_id = ? AND ticker = ? "
                    "AND mode = ? LIMIT 1",
                    (key_id, t, mode),
                ).fetchone()
                n_slots = c.execute(
                    "SELECT COUNT(*) AS n FROM "
                    "(SELECT DISTINCT ticker, mode FROM key_run_units WHERE key_id = ?)",
                    (key_id,),
                ).fetchone()["n"]
                if already is None and n_slots >= HR_RUN_BUDGET:
                    result = "exhausted"
                else:
                    try:
                        c.execute(
                            "INSERT INTO key_run_units (key_id, ticker, mode, unit, used_at) "
                            "VALUES (?,?,?,?,?)",
                            (key_id, t, mode, unit, _now()),
                        )
                        result = "ok"
                    except sqlite3.IntegrityError:
                        result = "used"
        except Exception:
            c.rollback()
            logger.error("consume_run_unit failed (key_id=%s ticker=%s mode=%s unit=%s)",
                         key_id, t, mode, unit, exc_info=True)
            raise

        c.commit()
        return result


def refund_run_unit(key_id: int, ticker: str, mode: str, unit: str) -> None:
    """Give an HR stage back when it provably cost nothing.

    Same rule and same caller (_refund_if_free in api.py) as
    refund_guest_unit(): only reached when the layer that would have made
    the network call raised before it did, so no money moved.
    """
    t = validate_ticker(ticker)
    _exec("DELETE FROM key_run_units WHERE key_id = ? AND ticker = ? AND mode = ? AND unit = ?",
          (key_id, t, mode, unit))


def reset_hr_budget(key_id: int) -> bool:
    """Admin action: wipe an HR key's run ledger, restoring a full 5 runs, and
    lift a revocation — reset is the owner choosing to hand the key out again.

    Returns False for anything that is not an 'hr'-role row, so an id mix-up
    can never revive a revoked guest key.
    """
    with _lock, _connect() as c:
        cur = c.execute("UPDATE guest_keys SET revoked_at = NULL WHERE id = ? AND role = 'hr'",
                        (key_id,))
        if cur.rowcount == 0:
            return False
        c.execute("DELETE FROM key_run_units WHERE key_id = ?", (key_id,))
        return True


# ── Access requests ───────────────────────────────────────────────────────

_MAX_PENDING = 200
_MAX_REQUESTS = 1000


def create_access_request(email: str, email_norm: str, note: str,
                          via: str = "form") -> tuple[str, bool]:
    """Record a request. Returns (outcome, is_new); outcome is 'ok' or 'closed'.

    The caller must map BOTH outcomes onto responses that do not reveal
    anything about a specific address — a new email, a duplicate, an already
    approved one and a previously denied one must be indistinguishable from
    outside, or this becomes an oracle for who has asked.

    A resubmission refreshes the note of a still-pending row and otherwise
    changes nothing. Note that a denied row is therefore inert: see
    reopen_access_request(), which is the operator's way back from a misclick.

    `is_new` is True only when the address had no row at all — never for a
    note-refresh on a pending row, and never for a no-op hit against an
    approved/denied one. The caller uses it to gate the owner's Telegram
    notification: without this, a denied address retried on a timer would
    page the owner's phone forever for a submission that changes nothing.

    `via` is 'google' for a sign-in Google has vouched for. It sticks: a later
    post of the public form, which anyone can fill in with any address, must
    not turn a verified request back into one that mints a guest key.
    """
    with _lock, _connect() as c:
        # Each way in has its own queue and its own limits.
        pending = c.execute(
            "SELECT COUNT(*) FROM access_requests WHERE status = 'pending' AND via = ?", (via,)
        ).fetchone()[0]
        total = c.execute(
            "SELECT COUNT(*) FROM access_requests WHERE via = ?", (via,)
        ).fetchone()[0]
        existing = c.execute(
            "SELECT id FROM access_requests WHERE email_norm = ?", (email_norm,)
        ).fetchone()
        is_new = existing is None

        # Caps apply to genuinely new rows; an existing requester updating their
        # note must not be turned away because the queue is long.
        if is_new and (pending >= _MAX_PENDING or total >= _MAX_REQUESTS):
            return "closed", False

        c.execute(
            """INSERT INTO access_requests (email, email_norm, note, status, created_at, via)
               VALUES (?,?,?, 'pending', ?,?)
               ON CONFLICT(email_norm) DO UPDATE SET
                 note = CASE WHEN excluded.via = 'google' THEN access_requests.note ELSE excluded.note END,
                 via  = CASE WHEN excluded.via = 'google' THEN 'google' ELSE access_requests.via END
                 WHERE access_requests.status = 'pending'""",
            (email[:254], email_norm, (note or "")[:280], _now(), via),
        )
        return "ok", is_new


def list_access_requests(status: str | None = None) -> list[dict]:
    if status:
        rows = _rows("SELECT * FROM access_requests WHERE status = ? ORDER BY created_at DESC",
                     (status,))
    else:
        rows = _rows("SELECT * FROM access_requests ORDER BY created_at DESC")
    return [dict(r) for r in rows]


def get_access_request(req_id: int) -> dict | None:
    rows = _rows("SELECT * FROM access_requests WHERE id = ?", (req_id,))
    return dict(rows[0]) if rows else None


def decide_access_request(req_id: int, status: str) -> bool:
    if status not in ("approved", "denied"):
        raise ValueError(f"unknown decision: {status!r}")
    with _lock, _connect() as c:
        cur = c.execute("UPDATE access_requests SET status = ?, decided_at = ? WHERE id = ?",
                        (status, _now(), req_id))
        return cur.rowcount > 0


def reopen_access_request(req_id: int) -> bool:
    """Put a denied request back in the queue.

    Without this a single misclick on DENY blackholes someone permanently and
    silently: their resubmissions match the UNIQUE email_norm, fail the
    pending-only conflict clause, and return the same cheerful response while
    the operator never sees them again.
    """
    with _lock, _connect() as c:
        cur = c.execute(
            "UPDATE access_requests SET status = 'pending', decided_at = NULL "
            "WHERE id = ? AND status = 'denied'",
            (req_id,),
        )
        return cur.rowcount > 0


def delete_access_request(req_id: int) -> bool:
    """Remove a request whatever its status, and its email from the label of any
    guest key made for it. The keys keep working. False when there was none."""
    try:
        with _lock, _connect() as c:
            c.execute("UPDATE guest_keys SET label = ? WHERE label = "
                      "(SELECT email FROM access_requests WHERE id = ?)", (accounts.REMOVED_LABEL, req_id))
            return c.execute("DELETE FROM access_requests WHERE id = ?", (req_id,)).rowcount > 0
    except OverflowError:       # too large for any row to have it
        return False


# ── Outlook cache ─────────────────────────────────────────────────────────

def save_outlook(payload: dict) -> None:
    _exec("""INSERT INTO outlook (id, payload, created_at) VALUES (1,?,?)
             ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,
                                           created_at=excluded.created_at""",
          (json.dumps(payload), _now()))


def get_outlook() -> dict | None:
    r = _rows("SELECT payload, created_at FROM outlook WHERE id = 1")
    if not r:
        return None
    data = _loads(r[0]["payload"], None)
    if data is None:
        return None
    data["cached_at"] = r[0]["created_at"]
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(r[0]["created_at"])
        data["age_days"] = age.days
    except ValueError:
        data["age_days"] = None
    return data


# ── Research history ─────────────────────────────────────────────────────
# Owner and guest only — see the research_runs schema comment for why
# anonymous/BYOK research never reaches this table. mode is one of
# "full" (legacy one-shot), "synthesis" (the staged pipeline's final
# verdict), or "model_court" — never the individual module fragments
# (report/context/policy/patterns) that feed a synthesis, which are
# building blocks rather than something worth recalling on their own.

def save_research_run(ticker: str, mode: str, tier: str,
                       guest_key_id: int | None, payload: dict) -> int:
    """Persist one completed research artifact and enforce the retention cap
    in the same transaction, so the bound holds from the very first write.

    `guest_key_id IS ?` (not `=`) is deliberate: SQL `=` never matches NULL
    against NULL, so an owner row (guest_key_id always NULL) would silently
    fail to scope against itself with `=`. `IS` is the NULL-safe comparison.

    `ORDER BY created_at DESC, id DESC` — found live while building this
    prune's Postgres sibling (store_postgres.py): `_now()`'s resolution can
    be coarser than a tight burst of saves lands within, so several rows can
    share one `created_at` string. `created_at DESC` alone has no tiebreaker
    then, and this DELETE's own ordering can disagree with
    list_research_runs()'s separate SELECT on which tied rows count as
    "newest" — silently pruning a row a caller was just shown as kept. `id`
    is monotonic by construction (AUTOINCREMENT) and immune to clock
    resolution, so it is the tiebreaker both this query and
    list_research_runs()'s use, identically.
    """
    ticker = validate_ticker(ticker)
    with _lock, _connect() as conn:
        cur = conn.execute(
            "INSERT INTO research_runs (ticker, mode, tier, guest_key_id, payload, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (ticker, mode, tier, guest_key_id, json.dumps(payload), _now()),
        )
        new_id = cur.lastrowid
        conn.execute(
            """DELETE FROM research_runs WHERE id IN (
                   SELECT id FROM research_runs
                   WHERE ticker = ? AND tier = ? AND guest_key_id IS ?
                   ORDER BY created_at DESC, id DESC
                   LIMIT -1 OFFSET ?
               )""",
            (ticker, tier, guest_key_id, RESEARCH_HISTORY_LIMIT),
        )
        if guest_key_id is not None:
            conn.execute(
                """DELETE FROM research_runs WHERE id IN (
                       SELECT id FROM research_runs
                       WHERE tier = ? AND guest_key_id = ?
                       ORDER BY created_at DESC, id DESC
                       LIMIT -1 OFFSET ?
                   )""",
                (tier, guest_key_id, RESEARCH_TOTAL_LIMIT),
            )
        return new_id


def list_research_runs(ticker: str, tier: str, guest_key_id: int | None,
                        limit: int = RESEARCH_HISTORY_LIMIT) -> list[dict]:
    """Saved runs for one ticker, newest first, scoped to the caller's own
    (tier, guest_key_id) — a guest can never see another guest's or the
    owner's history this way, even by guessing an id."""
    ticker = validate_ticker(ticker)
    rows = _rows(
        "SELECT id, ticker, mode, payload, created_at FROM research_runs "
        "WHERE ticker = ? AND tier = ? AND guest_key_id IS ? "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (ticker, tier, guest_key_id, limit),
    )
    return [
        {"id": r["id"], "ticker": r["ticker"], "mode": r["mode"],
         "created_at": r["created_at"], "payload": _loads(r["payload"], {})}
        for r in rows
    ]


# ── Helpers ───────────────────────────────────────────────────────────────

def parse_buy_date(s: str | None) -> date | None:
    """Accept YYYY-MM-DD only. Returns None rather than raising."""
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None
