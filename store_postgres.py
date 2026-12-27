"""
store_postgres.py — Postgres (Cloud SQL) persistence, same public surface as
store.py.

This is NOT a shared-SQL layer with SQLite — it is a full sibling
implementation, deliberately. Two idiomatic files, each reviewable on its
own, beat one file full of `if postgres: ... else: ...` branches (the same
"swap the thing behind one seam" shape this codebase already uses for
`_get_provider()`'s override argument and `GeminiNativeClient`).

Only ever imported when `DATABASE_URL` is set — see the `sys.modules`
pre-registration in api.py's bootstrap block, which is what makes every
`import store` elsewhere in the process (tools/perplexity_research.py,
tools/stock_data.py) transparently resolve to THIS module in production,
without those files needing to know or care. `store.py` (SQLite) stays the
default, untouched, and every existing test that pokes its internals
(`store._conn`, `store.DB_PATH`, `store._lock`, `store._exec()`) keeps
working exactly as before, because this file is purely additive.

Design notes carried over unchanged from store.py:
  * config.MY_PORTFOLIO / WATCHLIST are SEED DATA, copied in once by
    bootstrap(); after that this database is authoritative.
  * Every query is parameterised (%s placeholders here, ? there) — no
    f-string SQL anywhere in this file either.
  * Every ticker write goes through validate_ticker().
  * Session tokens are stored only as hashes.

Where this file genuinely differs, and why:
  * No _migrate(). There is no existing Postgres data to migrate — the
    schema below ships in its final shape from CREATE TABLE day one.
  * No connection pool. This app's own concurrency model is already "one
    instance, one connection, one lock" (--workers 1, no horizontal scaling
    — CLAUDE.md's own stated hard constraint), so a pool would be new
    complexity solving a problem this app has already ruled out having.
  * A failed statement poisons a Postgres transaction ("current transaction
    is aborted") until it is rolled back — sqlite3 is more forgiving here.
    _txn() below is the one seam every multi-statement write goes through
    so a partial failure can never wedge the single shared connection for
    the next unrelated request.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import psycopg2
import psycopg2.extras

import accounts
import db_power
from config import MY_PORTFOLIO, WATCHLIST
from db_power import DatabaseUnavailable, DatabaseUnreachable
from tools.validator import validate_ticker

logger = logging.getLogger(__name__)

# Read once at import time, like store.py's own DB_PATH — tests that need a
# different target (scratch Postgres) monkeypatch this attribute and reset
# _conn to None, exactly the pattern verify_access.py already uses for
# store.DB_PATH.
DATABASE_URL = os.getenv("DATABASE_URL", "")

SESSION_DAYS = 30

_lock = threading.Lock()
_conn: "psycopg2.extensions.connection | None" = None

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
    shares     DOUBLE PRECISION,
    avg_cost   DOUBLE PRECISION,
    buy_date   TEXT,
    stop_loss  DOUBLE PRECISION,
    trim_at    DOUBLE PRECISION,
    tranches   TEXT NOT NULL DEFAULT '[]',
    thesis     TEXT NOT NULL DEFAULT '',
    sector     TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS watchlist (
    ticker      TEXT PRIMARY KEY,
    note        TEXT NOT NULL DEFAULT '',
    tranches    TEXT NOT NULL DEFAULT '[]',
    brent_gated BOOLEAN NOT NULL DEFAULT FALSE,
    exchange    TEXT NOT NULL DEFAULT '',
    sector      TEXT NOT NULL DEFAULT '',
    added_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash   TEXT PRIMARY KEY,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    tier         TEXT NOT NULL DEFAULT 'owner' CHECK (tier IN ('owner','guest')),
    guest_key_id INTEGER
);
-- Guest keys: time-boxed credentials the operator issues to other people.
-- Only the SHA-256 of the key is stored — a database read must not yield a
-- usable credential. key_prefix is kept in the clear purely so the admin
-- list can identify a row; far too short to be guessed back into a key.
CREATE TABLE IF NOT EXISTS guest_keys (
    id          SERIAL PRIMARY KEY,
    key_hash    TEXT NOT NULL UNIQUE,
    key_prefix  TEXT NOT NULL DEFAULT '',
    label       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    revoked_at  TEXT,
    dive_ticker TEXT,
    -- 'guest' | 'hr' — see the identical comment in store.py's schema for
    -- why this is its own column rather than a third sessions.tier/
    -- research_runs.tier value. This file ships fresh (no _migrate()), but
    -- the column is still added defensively via ALTER TABLE IF NOT EXISTS
    -- in _connect() below for any Cloud SQL database that was created
    -- before this column existed.
    role        TEXT NOT NULL DEFAULT 'guest' CHECK (role IN ('guest','hr'))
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
-- Run-unit ledger for role='hr' keys — see the identical comment in
-- store.py's schema for the full "why a separate table" reasoning. A run is
-- a (ticker, mode) pair; `unit` is the specific stage claimed within it.
CREATE TABLE IF NOT EXISTS key_run_units (
    key_id  INTEGER NOT NULL,
    ticker  TEXT NOT NULL,
    mode    TEXT NOT NULL,
    unit    TEXT NOT NULL,
    used_at TEXT NOT NULL,
    PRIMARY KEY (key_id, ticker, mode, unit)
);
-- Access requests from people who want a key. Deliberately no IP column —
-- see store.py's identical comment; the reasoning is unchanged here.
CREATE TABLE IF NOT EXISTS access_requests (
    id         SERIAL PRIMARY KEY,
    email      TEXT NOT NULL,
    email_norm TEXT NOT NULL UNIQUE,
    note       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending','approved','denied')),
    created_at TEXT NOT NULL,
    decided_at TEXT,
    via        TEXT NOT NULL DEFAULT 'form'   -- see store.py
);
CREATE TABLE IF NOT EXISTS outlook (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- Saved research artifacts — owner and guest only. See the identical
-- comment in store.py for why anonymous/BYOK research never lands here.
CREATE TABLE IF NOT EXISTS research_runs (
    id           SERIAL PRIMARY KEY,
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

# Same bound as store.py's RESEARCH_HISTORY_LIMIT, kept as its own constant
# rather than importing store's (importing store.py here would defeat the
# whole point of this being an independent sibling, and would also risk
# reintroducing the sys.modules split-brain this file exists to avoid).
RESEARCH_HISTORY_LIMIT = 20
# And a total for one guest or preview key.
RESEARCH_TOTAL_LIMIT = 100

_now = lambda: datetime.now(timezone.utc).isoformat()


# ── Connection lifecycle ──────────────────────────────────────────────────
# One connection, shared by every request and guarded by _lock. The server can
# go away between two requests: Neon closes the connection when it puts an
# unused database to sleep, after 5 minutes, and Cloud SQL does when
# DB_AUTOSLEEP stops it. So a connection that has been idle for a while is
# checked before it is used, on every host.
#
# What DB_AUTOSLEEP alone changes: a database that cannot be reached raises
# DatabaseUnavailable, which the browser retries, and activity is recorded.
#
# What DB_LAZY_START alone changes: start-up makes no connection, a database
# that cannot be reached or used raises DatabaseUnreachable, and a failed attempt
# to connect answers everybody for the next _RETRY_AFTER_FAILURE seconds.

_last_ok = 0.0        # monotonic time _conn was last confirmed usable
_last_touch = 0.0     # monotonic time the last_active marker was last written
_seed_done = False    # config seed data applied on THIS process's first connect
_PING_AFTER = 20.0    # re-check a connection that has been idle this long
_TOUCH_EVERY = 60.0   # write the last_active marker at most this often
_down_until = 0.0     # monotonic time before which connecting is not tried again
_RETRY_AFTER_FAILURE = 10.0

# Whoever waits here holds _lock, and so does everyone behind them.
_LIMITS = {
    "connect_timeout": 5,        # seconds
    # Milliseconds without an answer before a connection counts as dead. Without
    # it, one that was dropped in silence (no goodbye from the other side) holds
    # a request for about 15 minutes. Has no effect on a Unix socket.
    "tcp_user_timeout": 3000,
}


def lazy_start() -> bool:
    """DB_LAZY_START mode: connect when something needs the database, not at
    start-up. DB_AUTOSLEEP has its own answer to a missing database and wins."""
    return (os.getenv("DB_LAZY_START") == "1" and bool(DATABASE_URL)
            and not db_power.enabled())


def _bad_address() -> RuntimeError:
    # Raise it `from None`: psycopg2 quotes the whole address, password included,
    # and api.py writes a failed start-up to the log.
    return RuntimeError("DATABASE_URL is not a valid Postgres address (postgresql://...)")


_SSL_MODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}


def _check_address() -> None:
    """Refuse a malformed DATABASE_URL without using the network."""
    try:
        parts = psycopg2.extensions.parse_dsn(DATABASE_URL)
    except psycopg2.ProgrammingError:
        raise _bad_address() from None
    host, database = parts.get("host", ""), parts.get("dbname", "")
    is_url = DATABASE_URL.startswith(("postgresql://", "postgres://"))
    if (
        # Pasted along with it. An address of the key=value kind has spaces of its
        # own, and both kinds can hold one in a password that is encoded or quoted.
        DATABASE_URL != DATABASE_URL.strip()
        or (is_url and re.search(r"\s", DATABASE_URL))
        or any(re.search(r"\s", parts.get(k, "")) for k in ("host", "port", "user", "dbname"))
        or any(re.search(r"[\r\n]", value) for value in parts.values())
        # Without a host libpq looks for a database on this machine.
        or not (all(host.split(",")) or parts.get("hostaddr"))
        # Part of a password that has a / or an @ in it is read as one of these.
        or "@" in host + database
        or not all(re.fullmatch(r"[0-9]{1,5}", p) and 0 < int(p) < 65536
                   for p in parts.get("port", "").split(",") if p)
        or parts.get("sslmode", "require") not in _SSL_MODES
    ):
        raise _bad_address()


def reason(exc: Exception) -> str:
    """`exc` in words that are safe to log. Never psycopg2's own: those name the
    address, and can hold part of the password."""
    if isinstance(exc, RuntimeError):        # raised in this file
        return str(exc)
    refused = "password authentication failed" in str(exc)
    return type(exc).__name__ + (
        ": the database refused the user name or password" if refused else "")


def _refuse_while_down() -> None:
    if time.monotonic() < _down_until:
        raise DatabaseUnreachable()


def _not_usable(message: str, exc: Exception) -> DatabaseUnreachable:
    """An attempt to connect has failed in DB_LAZY_START mode. Raise it `from None`,
    so that nothing prints `exc`; see reason()."""
    global _down_until
    _down_until = time.monotonic() + _RETRY_AFTER_FAILURE
    logger.warning(message, reason(exc))
    return DatabaseUnreachable()


def _open():
    """A new connection. Tried twice, because Neon can refuse one while it is
    waking the database. Once in DB_AUTOSLEEP mode: there a failure means
    "stopped", and asking Cloud SQL to start it comes next."""
    attempts = 1 if db_power.enabled() else 2
    while True:
        attempts -= 1
        try:
            return psycopg2.connect(
                DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor, **_LIMITS
            )
        except psycopg2.OperationalError:
            if not attempts:
                raise
            time.sleep(0.5)
        except psycopg2.ProgrammingError:
            raise _bad_address() from None


def _reset_conn() -> None:
    """Drop the shared connection so the next _connect() builds a fresh one.
    Caller holds _lock (or is the single-threaded startup path)."""
    global _conn, _last_touch
    old, _conn = _conn, None
    _last_touch = 0.0   # a brand-new connection always records activity at once
    if old is not None:
        try:
            old.close()
        except Exception:  # noqa: BLE001 — already broken; nothing to salvage
            pass


def _safe_rollback(conn) -> None:
    try:
        conn.rollback()
    except psycopg2.Error:
        pass  # dead connection — the next _connect() replaces it


def _connect():
    global _conn, _last_ok, _seed_done
    if _conn is not None:
        if _conn.closed:
            _reset_conn()
        elif time.monotonic() - _last_ok > _PING_AFTER:
            # A database that slept or restarted leaves this connection dead
            # without Python noticing. One cheap round trip here means the
            # first request afterwards reconnects instead of failing.
            try:
                with _conn.cursor() as cur:
                    cur.execute("SELECT 1")
                _conn.rollback()
            except psycopg2.Error:
                _reset_conn()
    if _conn is None:
        if not DATABASE_URL:
            raise RuntimeError(
                "store_postgres imported but DATABASE_URL is not set — "
                "this module should only ever be reached via the "
                "sys.modules seam in api.py, which only fires when it is."
            )
        _refuse_while_down()     # for those who waited for _lock during a failed attempt
        try:
            conn = _open()
        except psycopg2.Error as exc:
            if lazy_start():
                raise _not_usable("the database could not be reached (%s) — check it, "
                                  "and DATABASE_URL", exc) from None
            if db_power.enabled() and isinstance(exc, psycopg2.OperationalError):
                raise DatabaseUnavailable() from exc
            raise
        conn.autocommit = False
        try:
            with conn.cursor() as cur:
                cur.execute(_SCHEMA + accounts.SCHEMA)
                # This file has no _migrate() — CREATE TABLE IF NOT EXISTS ships
                # every table in its final shape on a fresh database, per this
                # module's own docstring. But guest_keys.role is a column added
                # to a table that may already exist on a live Cloud SQL instance
                # from before this change, and IF NOT EXISTS on CREATE TABLE is a
                # no-op against an existing table — the one gap that comment
                # doesn't cover. ADD COLUMN IF NOT EXISTS is native Postgres
                # syntax (no try/except needed, unlike SQLite's ALTER TABLE),
                # but the CHECK constraint that binds a value set has to be
                # added separately and IS NOT idempotent, so it is wrapped in a
                # SAVEPOINT and any "already exists" failure is swallowed —
                # exactly the store.py migration's own "duplicate column name
                # only ever means it's already there" reasoning, one guard
                # later in the DDL.
                cur.execute("ALTER TABLE guest_keys ADD COLUMN IF NOT EXISTS "
                            "role TEXT NOT NULL DEFAULT 'guest'")
                cur.execute("ALTER TABLE access_requests ADD COLUMN IF NOT EXISTS "
                            "via TEXT NOT NULL DEFAULT 'form'")
                cur.execute("SAVEPOINT add_role_check")
                try:
                    cur.execute("ALTER TABLE guest_keys ADD CONSTRAINT "
                                "guest_keys_role_check CHECK (role IN ('guest','hr'))")
                    cur.execute("RELEASE SAVEPOINT add_role_check")
                except psycopg2.Error:
                    cur.execute("ROLLBACK TO SAVEPOINT add_role_check")
                # Seeding lives here, not only in bootstrap(): with the
                # database allowed to sleep, process start-up can happen while
                # it is down, and the first connection that DOES succeed must
                # still seed. A no-op on every database that is already seeded.
                if not _seed_done:
                    _seed(cur)
            conn.commit()
            _seed_done = True
        except psycopg2.Error as exc:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            if lazy_start():
                raise _not_usable("the database answered but cannot be used (%s) — ARGUS has "
                                  "to be allowed to write to it and to create its tables",
                                  exc) from None
            if db_power.enabled() and isinstance(
                    exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
                raise DatabaseUnavailable() from exc
            raise
        _conn = conn
    _last_ok = time.monotonic()
    return _conn


def _touch(conn) -> None:
    """Record 'the database was just used' so the idle check can tell. Rides
    inside the caller's transaction, at most once a minute."""
    global _last_touch
    if not db_power.enabled():
        return
    now = time.monotonic()
    if _last_touch and now - _last_touch < _TOUCH_EVERY:
        return
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO meta (key, value) VALUES (%s,%s) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            ("last_active", repr(time.time())),
        )
    _last_touch = now


@contextmanager
def _txn_locked():
    _refuse_while_down()
    with _lock:
        conn = _connect()
        try:
            yield conn
            _touch(conn)
            conn.commit()
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            if conn.closed:
                # The connection itself is gone (database stopped or restarted
                # mid-flight) — as opposed to a statement-level error such as
                # a cancelled query, which is an OperationalError too but
                # leaves the connection perfectly usable.
                _reset_conn()
                if db_power.enabled():
                    raise DatabaseUnavailable() from exc
                if lazy_start():
                    # Not held against the next caller: one lost connection does
                    # not mean that a new one would fail.
                    raise DatabaseUnreachable() from None
                raise
            _safe_rollback(conn)
            raise
        except Exception:
            _safe_rollback(conn)
            raise


@contextmanager
def _txn():
    """Yield the shared connection inside `_lock`; commit on success, roll
    back on any exception.

    Every function below that needs more than one statement in one
    transaction (or an INSERT ... RETURNING id) goes through this instead of
    hand-rolling commit/rollback, so a partial failure can never leave the
    one shared connection wedged in Postgres's "current transaction is
    aborted" state for the next, unrelated request. `_rows`/`_exec` are
    themselves built on this.

    When the database is asleep (DB_AUTOSLEEP mode), the request that needed
    it raises DatabaseUnavailable AFTER `_lock` is released, having asked
    Cloud SQL to start. api.py turns that into a 503 the browser retries.

    THREADING NOTE, same as store.py's: _lock is a plain, non-reentrant
    threading.Lock. Nothing here may nest a second `with _txn():` or a raw
    `with _lock:` inside a block already holding one — that deadlocks the
    first request that reaches it.
    """
    try:
        with _txn_locked() as conn:
            yield conn
    except DatabaseUnavailable:
        db_power.request_wake()   # outside _lock: this makes an HTTP call
        raise


def close_connection() -> None:
    """Close the shared connection — called just before the database is put
    to sleep, so this process does not hold a socket to a stopped instance."""
    with _lock:
        _reset_conn()


def idle_probe() -> dict:
    """Read-only look at how idle the database is, for POST /internal/idle-check.

    Deliberately NOT built on _txn(): it must never write the last_active
    marker (that would make every check count as activity) and must never
    ask for a wake. Raises DatabaseUnavailable if the database is unreachable.
    Returns {"last_active": epoch seconds | None, "uptime": seconds}.
    """
    with _lock:
        conn = _connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM meta WHERE key = %s", ("last_active",))
                row = cur.fetchone()
                cur.execute("SELECT EXTRACT(EPOCH FROM (now() - pg_postmaster_start_time())) AS up")
                uptime = float(cur.fetchone()["up"])
            conn.rollback()
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            _reset_conn()
            raise DatabaseUnavailable() from exc
    try:
        last = float(row["value"]) if row else None
    except (TypeError, ValueError):
        last = None
    return {"last_active": last, "uptime": uptime}


def _rows(sql: str, args: tuple = ()) -> list[dict]:
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()


def _exec(sql: str, args: tuple = ()) -> None:
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)


@contextmanager
def txn():
    """Same contract as store.txn(). accounts.py writes portable SQL with `?`
    placeholders and no literal `%`; this is where they become psycopg2's."""
    with _txn() as conn:
        with conn.cursor() as cur:
            def run(sql: str, args: tuple = ()):
                cur.execute(sql.replace("?", "%s"), args)
                return (cur.fetchall() if cur.description else []), cur.rowcount

            yield run


def _loads(s: str, fallback):
    try:
        v = json.loads(s)
        return v if v is not None else fallback
    except (json.JSONDecodeError, TypeError):
        return fallback


# ── Bootstrap ─────────────────────────────────────────────────────────────

def _seed(cur) -> None:
    """Seed positions/watchlist from config on first run only (see
    bootstrap()). Runs on the caller's cursor so it can be used from inside
    _connect(), which already holds _lock — going through _exec() there would
    deadlock on the non-reentrant lock."""
    cur.execute("SELECT value FROM meta WHERE key = %s", ("seeded",))
    if cur.fetchone():
        return

    for ticker, cfg in MY_PORTFOLIO.items():
        try:
            t = validate_ticker(ticker)
        except ValueError:
            logger.warning("bootstrap: skipping invalid portfolio ticker %r", ticker)
            continue
        cur.execute(
            """INSERT INTO positions
               (ticker, shares, avg_cost, buy_date, stop_loss, trim_at, tranches, thesis, sector)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (ticker) DO NOTHING""",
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
        cur.execute(
            """INSERT INTO watchlist
               (ticker, note, tranches, brent_gated, exchange, sector, added_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (ticker) DO NOTHING""",
            (t, cfg.get("thesis") or "", json.dumps(cfg.get("tranches") or []),
             bool(cfg.get("brent_gated")), cfg.get("exchange") or "",
             cfg.get("sector") or "", _now()),
        )

    cur.execute(
        """INSERT INTO meta (key, value) VALUES (%s,%s)
           ON CONFLICT (key) DO UPDATE SET value = excluded.value""",
        ("seeded", _now()),
    )
    logger.info("store_postgres: seeded %d positions, %d watchlist entries from config",
                len(MY_PORTFOLIO), len(WATCHLIST))


def bootstrap() -> None:
    """Connect, ensure the schema, and seed positions/watchlist from config on
    first run only. See store.py's identical docstring — behaviour is
    unchanged, only the SQL dialect is. (The seed itself now runs inside
    _connect(), so it also happens on the first connection after a start-up
    that found the database asleep.)

    In DB_AUTOSLEEP mode this raises DatabaseUnavailable when the database is
    stopped; api.py treats that as non-fatal at start-up. In DB_LAZY_START mode
    it only checks the form of the address, and the first call that needs the
    database does the rest."""
    if lazy_start():
        _check_address()
        return
    with _lock:
        _connect()


# ── Positions ─────────────────────────────────────────────────────────────

def positions() -> dict[str, dict]:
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
    """Partial update — see store.py's identical docstring for why the read
    and the write must share one transaction rather than two independent
    positions()/_exec() calls (each takes _txn()/_lock separately, leaving
    a lost-update window between them). Same fix here, in this file's own
    idiom: one _txn() block, not a bare-connection BEGIN IMMEDIATE."""
    t = validate_ticker(ticker)
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM positions WHERE ticker = %s", (t,))
            row = cur.fetchone()
            existing = {} if row is None else {
                "shares": row["shares"], "avg_cost": row["avg_cost"], "buy_date": row["buy_date"],
                "stop_loss": row["stop_loss"], "trim_at": row["trim_at"],
                "tranches": _loads(row["tranches"], []),
                "thesis": row["thesis"], "sector": row["sector"],
            }
            merged = {**existing, **data}
            cur.execute(
                """INSERT INTO positions
                     (ticker, shares, avg_cost, buy_date, stop_loss, trim_at, tranches, thesis, sector)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (ticker) DO UPDATE SET
                     shares=excluded.shares, avg_cost=excluded.avg_cost, buy_date=excluded.buy_date,
                     stop_loss=excluded.stop_loss, trim_at=excluded.trim_at,
                     tranches=excluded.tranches, thesis=excluded.thesis, sector=excluded.sector""",
                (t, merged.get("shares"), merged.get("avg_cost"), merged.get("buy_date"),
                 merged.get("stop_loss"), merged.get("trim_at"),
                 json.dumps(merged.get("tranches") or []),
                 merged.get("thesis") or "", merged.get("sector") or ""),
            )
    return t


def delete_position(ticker: str) -> bool:
    t = validate_ticker(ticker)
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM positions WHERE ticker = %s", (t,))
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
           VALUES (%s,%s,'[]',FALSE,'',%s,%s)
           ON CONFLICT (ticker) DO UPDATE SET
               note=excluded.note,
               sector=CASE WHEN excluded.sector != '' THEN excluded.sector
                           ELSE watchlist.sector END""",
        (t, (note or "")[:500], (sector or "")[:80], _now()),
    )
    return t


def delete_watch(ticker: str) -> bool:
    t = validate_ticker(ticker)
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM watchlist WHERE ticker = %s", (t,))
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
    name = str(data.get("name") or "").strip()[:60]
    exp  = data.get("experience") if data.get("experience") in _EXPERIENCE else "intermediate"
    risk = data.get("risk")       if data.get("risk")       in _RISK       else "balanced"
    hor  = data.get("horizon")    if data.get("horizon")    in _HORIZON    else "1to3y"
    sectors = [str(s)[:40] for s in (data.get("sectors") or [])][:12]

    now = _now()
    existing = profile()
    _exec(
        """INSERT INTO profile (id, name, experience, risk, horizon, sectors, created_at, updated_at)
           VALUES (1,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (id) DO UPDATE SET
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
    if tier not in ("owner", "guest"):
        raise ValueError(f"unknown session tier: {tier!r}")
    token = secrets.token_urlsafe(32)
    expires = expires_at or (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS))
    _exec("INSERT INTO sessions (token_hash, created_at, expires_at, tier, guest_key_id) "
          "VALUES (%s,%s,%s,%s,%s)",
          (_session_hash(token), _now(), expires.isoformat(), tier, guest_key_id))
    return token, expires


def session_info(token: str) -> dict | None:
    if not token:
        return None
    rows = _rows(
        """SELECT s.expires_at, s.tier, s.guest_key_id, g.role AS key_role,
                  g.revoked_at AS key_revoked, g.expires_at AS key_expires
             FROM sessions s
             LEFT JOIN guest_keys g ON g.id = s.guest_key_id
            WHERE s.token_hash = %s""",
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

    # See store.py's identical comment: role distinguishes an ordinary guest
    # key from the HR preview key within the same tier='guest' storage row.
    role = r["key_role"] if r["tier"] == "guest" else "owner"
    return {"tier": r["tier"], "guest_key_id": r["guest_key_id"],
            "expires_at": r["expires_at"], "role": role}


def destroy_session(token: str) -> None:
    if token:
        _exec("DELETE FROM sessions WHERE token_hash = %s", (_session_hash(token),))


def purge_expired_sessions() -> None:
    _exec("DELETE FROM sessions WHERE expires_at < %s", (_now(),))


# ── Guest keys ────────────────────────────────────────────────────────────

GUEST_HOURS = 24


def _expired(iso: str) -> bool:
    try:
        return datetime.fromisoformat(iso) < datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return True


GUEST_MODULES = ("report", "context", "policy", "patterns", "synthesis")


def create_guest_key(label: str = "", hours: int = GUEST_HOURS) -> tuple[int, str, datetime]:
    raw = "gk_" + secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=hours)
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO guest_keys (key_hash, key_prefix, label, created_at, expires_at) "
                "VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (_hash_token(raw), raw[:6], (label or "")[:254], _now(), expires.isoformat()),
            )
            new_id = cur.fetchone()["id"]
        return new_id, raw, expires


def guest_key_for(raw_key: str) -> dict | None:
    """See store.py's identical function for why this is scoped to
    role='guest' — a stale HR row from a rotated AGENT_SECRET must never be
    redeemable through this fallthrough lookup as an ordinary guest key."""
    if not raw_key:
        return None
    rows = _rows("SELECT * FROM guest_keys WHERE key_hash = %s AND role = 'guest'",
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
    rows = _rows("SELECT * FROM guest_keys WHERE id = %s", (key_id,))
    if not rows:
        return {"expires_at": None, "dive_ticker": None, "modules_total": len(GUEST_MODULES),
                "modules_used": 0, "exhausted": True, "revoked": True}
    r = rows[0]
    used = _rows("SELECT module FROM guest_key_uses WHERE key_id = %s", (key_id,))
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
    """Admin listing of ordinary guest keys. Scoped to role='guest' — see the
    identical comment in store.py for why the HR preview key gets its own
    admin-panel surface rather than a row here."""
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
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE guest_keys SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL",
                (_now(), key_id),
            )
            changed = cur.rowcount > 0
            cur.execute("DELETE FROM sessions WHERE guest_key_id = %s", (key_id,))
        return changed


def revoke_all_guest_access() -> int:
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE guest_keys SET revoked_at = %s WHERE revoked_at IS NULL", (_now(),)
            )
            n = cur.rowcount
            cur.execute("DELETE FROM sessions WHERE tier = 'guest'")
        return n


def revoke_other_owner_sessions(current_token: str) -> int:
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM sessions WHERE tier = 'owner' AND token_hash != %s",
                (_session_hash(current_token),),
            )
            return cur.rowcount


# ── Guest budget ──────────────────────────────────────────────────────────

def consume_guest_unit(key_id: int, ticker: str, module: str) -> str:
    """Claim one stage of the guest's dive.

    Returns 'ok' | 'used' | 'other_ticker' | 'expired' | 'revoked' | 'missing'.

    Postgres-specific subtlety store.py's SQLite version doesn't have: a
    failed statement aborts the WHOLE surrounding transaction, not just
    itself. The INSERT below is expected to fail on a genuine race (two
    concurrent claims of the same stage) — without a SAVEPOINT around it,
    catching that failure in Python would still leave the transaction
    aborted, and the dive_ticker UPDATE a few lines above (already
    genuinely committed-worthy) would be silently discarded when this
    function's _txn() wrapper commits at the end. The SAVEPOINT scopes the
    abort to just the conflicting INSERT.
    """
    t = validate_ticker(ticker)
    if module not in GUEST_MODULES:
        raise ValueError(f"unknown guest module: {module!r}")

    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM guest_keys WHERE id = %s", (key_id,))
            row = cur.fetchone()
            if row is None:
                return "missing"
            if row["revoked_at"]:
                return "revoked"
            if _expired(row["expires_at"]):
                return "expired"

            cur.execute(
                "UPDATE guest_keys SET dive_ticker = %s WHERE id = %s AND dive_ticker IS NULL",
                (t, key_id),
            )
            cur.execute("SELECT dive_ticker FROM guest_keys WHERE id = %s", (key_id,))
            bound = cur.fetchone()["dive_ticker"]
            if bound != t:
                return "other_ticker"

            cur.execute("SAVEPOINT claim_module")
            try:
                cur.execute(
                    "INSERT INTO guest_key_uses (key_id, module, used_at) VALUES (%s,%s,%s)",
                    (key_id, module, _now()),
                )
                cur.execute("RELEASE SAVEPOINT claim_module")
                return "ok"
            except psycopg2.IntegrityError:
                cur.execute("ROLLBACK TO SAVEPOINT claim_module")
                return "used"


def refund_guest_unit(key_id: int, module: str) -> None:
    _exec("DELETE FROM guest_key_uses WHERE key_id = %s AND module = %s", (key_id, module))


# ── HR preview key ────────────────────────────────────────────────────────
# Same feature, same semantics as store.py's identical section — see that
# file for the full design rationale. Only the SQL dialect and the
# SAVEPOINT-around-the-racing-INSERT (Postgres aborts the whole transaction
# on a failed statement; SQLite does not) differ.

HR_RUN_BUDGET = 5
HR_KEY_LABEL = "HR preview key"
HR_KEY_LIFETIME_DAYS = 365


def find_or_create_derived_key(raw_key: str) -> dict:
    """Look up the HR row by the raw key, creating it on first redemption.
    See store.py's identical function for the full docstring — behaviour
    here is the same, only the dialect (RETURNING id, %s placeholders, an
    explicit SAVEPOINT rather than a bare sqlite3.IntegrityError catch)
    differs."""
    key_hash = _hash_token(raw_key)
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM guest_keys WHERE key_hash = %s AND role = 'hr'",
                        (key_hash,))
            row = cur.fetchone()
            if row is not None:
                return dict(row)

            expires = datetime.now(timezone.utc) + timedelta(days=HR_KEY_LIFETIME_DAYS)
            cur.execute("SAVEPOINT create_hr_key")
            try:
                cur.execute(
                    "INSERT INTO guest_keys (key_hash, key_prefix, label, created_at, "
                    "expires_at, role) VALUES (%s,%s,%s,%s,%s,'hr') RETURNING id",
                    (key_hash, raw_key[:6], HR_KEY_LABEL, _now(), expires.isoformat()),
                )
                new_id = cur.fetchone()["id"]
                cur.execute("RELEASE SAVEPOINT create_hr_key")
            except psycopg2.IntegrityError:
                # Lost the race to a concurrent first redemption of the same
                # key — without the SAVEPOINT, this exception would abort the
                # whole surrounding transaction and the SELECT below would
                # fail too.
                cur.execute("ROLLBACK TO SAVEPOINT create_hr_key")
                cur.execute("SELECT * FROM guest_keys WHERE key_hash = %s", (key_hash,))
                return dict(cur.fetchone())

            cur.execute("SELECT * FROM guest_keys WHERE id = %s", (new_id,))
            return dict(cur.fetchone())


def hr_key_row(raw_key: str) -> dict | None:
    """Look up the HR row by the raw key WITHOUT creating it — see store.py's
    identical function; used by the admin panel to show 'no runs yet'
    pre-redemption."""
    rows = _rows("SELECT * FROM guest_keys WHERE key_hash = %s AND role = 'hr'",
                 (_hash_token(raw_key),))
    return dict(rows[0]) if rows else None


def hr_usage(key_id: int) -> dict:
    """See store.py's identical function for the full docstring."""
    rows = _rows("SELECT revoked_at, expires_at FROM guest_keys WHERE id = %s AND role = 'hr'",
                 (key_id,))
    if not rows:
        return {"runs_total": HR_RUN_BUDGET, "runs_used": 0, "runs_left": 0,
                "exhausted": True, "revoked": True, "slots": []}
    r = rows[0]
    slots = _rows("SELECT DISTINCT ticker, mode FROM key_run_units WHERE key_id = %s", (key_id,))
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
    """Claim one stage of an HR key's run budget. See store.py's identical
    function for the full docstring — the budget rule (5 distinct
    (ticker, mode) runs; every stage within an already-started run stays
    claimable) is unchanged here. Only the racing INSERT needs a SAVEPOINT,
    for the same Postgres-abort reason consume_guest_unit() documents above.
    """
    t = validate_ticker(ticker)
    if mode not in ("staged", "court"):
        raise ValueError(f"unknown run mode: {mode!r}")

    with _txn() as conn:
        with conn.cursor() as cur:
            # Lock the key's row so claims from two server copies take turns.
            cur.execute("SELECT * FROM guest_keys WHERE id = %s AND role = 'hr' FOR UPDATE",
                        (key_id,))
            row = cur.fetchone()
            if row is None:
                return "missing"
            if row["revoked_at"]:
                return "revoked"
            if _expired(row["expires_at"]):
                return "expired"

            cur.execute(
                "SELECT 1 FROM key_run_units WHERE key_id = %s AND ticker = %s "
                "AND mode = %s LIMIT 1",
                (key_id, t, mode),
            )
            already = cur.fetchone()
            cur.execute(
                "SELECT COUNT(*) AS n FROM "
                "(SELECT DISTINCT ticker, mode FROM key_run_units WHERE key_id = %s) s",
                (key_id,),
            )
            n_slots = cur.fetchone()["n"]
            if already is None and n_slots >= HR_RUN_BUDGET:
                return "exhausted"

            cur.execute("SAVEPOINT claim_run_unit")
            try:
                cur.execute(
                    "INSERT INTO key_run_units (key_id, ticker, mode, unit, used_at) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (key_id, t, mode, unit, _now()),
                )
                cur.execute("RELEASE SAVEPOINT claim_run_unit")
                return "ok"
            except psycopg2.IntegrityError:
                cur.execute("ROLLBACK TO SAVEPOINT claim_run_unit")
                return "used"


def refund_run_unit(key_id: int, ticker: str, mode: str, unit: str) -> None:
    """See store.py's identical function."""
    t = validate_ticker(ticker)
    _exec("DELETE FROM key_run_units WHERE key_id = %s AND ticker = %s AND mode = %s "
          "AND unit = %s", (key_id, t, mode, unit))


def reset_hr_budget(key_id: int) -> bool:
    """Admin action: wipe an HR key's run ledger and lift a revocation. See
    store.py's identical function."""
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE guest_keys SET revoked_at = NULL "
                        "WHERE id = %s AND role = 'hr'", (key_id,))
            if cur.rowcount == 0:
                return False
            cur.execute("DELETE FROM key_run_units WHERE key_id = %s", (key_id,))
        return True


# ── Access requests ───────────────────────────────────────────────────────

_MAX_PENDING = 200
_MAX_REQUESTS = 1000


def create_access_request(email: str, email_norm: str, note: str,
                          via: str = "form") -> tuple[str, bool]:
    with _txn() as conn:
        with conn.cursor() as cur:
            # Each way in has its own queue and its own limits.
            cur.execute("SELECT COUNT(*) AS n FROM access_requests "
                        "WHERE status = 'pending' AND via = %s", (via,))
            pending = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(*) AS n FROM access_requests WHERE via = %s", (via,))
            total = cur.fetchone()["n"]
            cur.execute("SELECT id FROM access_requests WHERE email_norm = %s", (email_norm,))
            existing = cur.fetchone()
            is_new = existing is None

            if is_new and (pending >= _MAX_PENDING or total >= _MAX_REQUESTS):
                return "closed", False

            cur.execute(
                """INSERT INTO access_requests (email, email_norm, note, status, created_at, via)
                   VALUES (%s,%s,%s, 'pending', %s,%s)
                   ON CONFLICT (email_norm) DO UPDATE SET
                     note = CASE WHEN excluded.via = 'google' THEN access_requests.note ELSE excluded.note END,
                     via  = CASE WHEN excluded.via = 'google' THEN 'google' ELSE access_requests.via END
                     WHERE access_requests.status = 'pending'""",
                (email[:254], email_norm, (note or "")[:280], _now(), via),
            )
            return "ok", is_new


def list_access_requests(status: str | None = None) -> list[dict]:
    if status:
        rows = _rows("SELECT * FROM access_requests WHERE status = %s ORDER BY created_at DESC",
                     (status,))
    else:
        rows = _rows("SELECT * FROM access_requests ORDER BY created_at DESC")
    return [dict(r) for r in rows]


def get_access_request(req_id: int) -> dict | None:
    rows = _rows("SELECT * FROM access_requests WHERE id = %s", (req_id,))
    return dict(rows[0]) if rows else None


def decide_access_request(req_id: int, status: str) -> bool:
    if status not in ("approved", "denied"):
        raise ValueError(f"unknown decision: {status!r}")
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE access_requests SET status = %s, decided_at = %s WHERE id = %s",
                        (status, _now(), req_id))
            return cur.rowcount > 0


def reopen_access_request(req_id: int) -> bool:
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE access_requests SET status = 'pending', decided_at = NULL "
                "WHERE id = %s AND status = 'denied'",
                (req_id,),
            )
            return cur.rowcount > 0


def delete_access_request(req_id: int) -> bool:
    """Remove a request whatever its status, and its email from the label of any
    guest key made for it. The keys keep working. False when there was none."""
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE guest_keys SET label = %s WHERE label = "
                        "(SELECT email FROM access_requests WHERE id = %s)", (accounts.REMOVED_LABEL, req_id))
            cur.execute("DELETE FROM access_requests WHERE id = %s", (req_id,))
            return cur.rowcount > 0


# ── Outlook cache ─────────────────────────────────────────────────────────

def save_outlook(payload: dict) -> None:
    _exec("""INSERT INTO outlook (id, payload, created_at) VALUES (1,%s,%s)
             ON CONFLICT (id) DO UPDATE SET payload=excluded.payload,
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

def save_research_run(ticker: str, mode: str, tier: str,
                       guest_key_id: int | None, payload: dict) -> int:
    """Persist one completed research artifact and enforce the retention cap
    in the same transaction.

    `guest_key_id IS NOT DISTINCT FROM %s`, not `= %s`: standard SQL `=`
    never matches NULL against NULL, so an owner row (guest_key_id always
    NULL) would silently fail to scope against itself. This is Postgres's
    spelling of the same NULL-safe comparison store.py gets from SQLite's
    `IS ?` — Postgres does NOT accept a bound parameter on the right of a
    bare `IS` (only NULL/TRUE/FALSE/UNKNOWN are legal there), so `IS ?`
    itself does not translate; `IS NOT DISTINCT FROM` is the standard-SQL
    operator built for exactly this.
    """
    ticker = validate_ticker(ticker)
    with _txn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO research_runs (ticker, mode, tier, guest_key_id, payload, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                (ticker, mode, tier, guest_key_id, json.dumps(payload), _now()),
            )
            new_id = cur.fetchone()["id"]
            cur.execute(
                """DELETE FROM research_runs WHERE id IN (
                       SELECT id FROM research_runs
                       WHERE ticker = %s AND tier = %s
                         AND guest_key_id IS NOT DISTINCT FROM %s
                       ORDER BY created_at DESC, id DESC
                       OFFSET %s
                   )""",
                (ticker, tier, guest_key_id, RESEARCH_HISTORY_LIMIT),
            )
            if guest_key_id is not None:
                cur.execute(
                    """DELETE FROM research_runs WHERE id IN (
                           SELECT id FROM research_runs
                           WHERE tier = %s AND guest_key_id = %s
                           ORDER BY created_at DESC, id DESC
                           OFFSET %s
                       )""",
                    (tier, guest_key_id, RESEARCH_TOTAL_LIMIT),
                )
            return new_id


def list_research_runs(ticker: str, tier: str, guest_key_id: int | None,
                        limit: int = RESEARCH_HISTORY_LIMIT) -> list[dict]:
    ticker = validate_ticker(ticker)
    rows = _rows(
        "SELECT id, ticker, mode, payload, created_at FROM research_runs "
        "WHERE ticker = %s AND tier = %s AND guest_key_id IS NOT DISTINCT FROM %s "
        "ORDER BY created_at DESC, id DESC LIMIT %s",
        (ticker, tier, guest_key_id, limit),
    )
    return [
        {"id": r["id"], "ticker": r["ticker"], "mode": r["mode"],
         "created_at": r["created_at"], "payload": _loads(r["payload"], {})}
        for r in rows
    ]


# ── Helpers ───────────────────────────────────────────────────────────────

def parse_buy_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None
