"""
accounts.py — customers who sign in with Google, and their own books.

Everything here lives in its own tables, keyed by a random user id. The
owner's tables (store.py) are never read or written for a customer, so a
forgotten filter returns nothing instead of the owner's holdings.

One file serves both databases: the SQL is the portable subset, `?`
placeholders included, and store.txn() translates where needed. `store` is
imported inside functions because both backends import SCHEMA from here.
"""

import hashlib
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone

from tools.validator import validate_ticker

logger = logging.getLogger(__name__)

SESSION_DAYS = 30
MAX_USERS = 1000
MAX_POSITIONS = 50        # /api/portfolio makes one Yahoo call per holding
MAX_WATCH = 50
RUNS_PER_TICKER = 20
RUNS_TOTAL = 100

# What the owner's key list shows for a guest key whose request was removed. Its
# label was that person's email.
REMOVED_LABEL = "someone (request removed)"

# Marks a customer's session token, so the lookup goes to user_sessions. The
# owner's tokens come from token_urlsafe(), which never produces a dot.
_TOKEN_PREFIX = "u."

# Every table that names a user must cascade: delete_account() removes the
# users row and relies on it. verify_accounts.py checks each table here.
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    google_sub    TEXT NOT NULL UNIQUE,   -- Google's id for the person; an email can change hands
    email         TEXT NOT NULL,          -- as of the latest sign-in
    email_norm    TEXT NOT NULL,          -- the address that was approved
    name          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    last_login_at TEXT NOT NULL,
    suspended_at  TEXT
);
CREATE TABLE IF NOT EXISTS user_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_positions (
    user_id   TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticker    TEXT NOT NULL,
    shares    DOUBLE PRECISION,
    avg_cost  DOUBLE PRECISION,
    buy_date  TEXT,
    stop_loss DOUBLE PRECISION,
    trim_at   DOUBLE PRECISION,
    thesis    TEXT NOT NULL DEFAULT '',
    sector    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, ticker)
);
CREATE TABLE IF NOT EXISTS user_watchlist (
    user_id  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticker   TEXT NOT NULL,
    note     TEXT NOT NULL DEFAULT '',
    sector   TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    PRIMARY KEY (user_id, ticker)
);
CREATE TABLE IF NOT EXISTS user_profiles (
    user_id    TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    name       TEXT NOT NULL DEFAULT '',
    experience TEXT NOT NULL DEFAULT '',
    risk       TEXT NOT NULL DEFAULT '',
    horizon    TEXT NOT NULL DEFAULT '',
    sectors    TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_research_runs (
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    id         INTEGER NOT NULL,          -- counts up per user; also the sort order
    ticker     TEXT NOT NULL,
    mode       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, id)
);
"""


def _txn():
    import store
    return store.txn()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ── Who gets in ───────────────────────────────────────────────────────────

def admit(sub: str, email: str, name: str = "",
          open_to_all: bool = False) -> tuple[str, str | None]:
    """Decide on a person Google has just vouched for: (outcome, user_id).

      ok         — signed in; the account is created on the first visit
      pending    — not approved yet, or denied. Deliberately not told apart.
      suspended  — the owner closed this account
      closed     — no room for another account
    """
    norm = email.strip().lower()
    now = _now()
    with _txn() as run:
        rows, _ = run("SELECT id, suspended_at FROM users WHERE google_sub = ?", (sub,))
        if rows:
            if rows[0]["suspended_at"]:
                return "suspended", None
            run("UPDATE users SET email = ?, name = ?, last_login_at = ? WHERE id = ?",
                (email[:254], name[:120], now, rows[0]["id"]))
            return "ok", rows[0]["id"]

        # Otherwise a suspended person walks back in on a new Google account
        # carrying the same, still approved, address.
        if run("SELECT 1 AS hit FROM users WHERE email_norm = ? AND suspended_at IS NOT NULL",
               (norm,))[0]:
            return "suspended", None

        rows, _ = run("SELECT status FROM access_requests WHERE email_norm = ?", (norm,))
        status = rows[0]["status"] if rows else None
        if status != "approved" and not (open_to_all and status != "denied"):
            return "pending", None
        if run("SELECT COUNT(*) AS n FROM users")[0][0]["n"] >= MAX_USERS:
            logger.warning("accounts: at the %d account limit — sign-up refused", MAX_USERS)
            return "closed", None

        user_id = secrets.token_hex(16)
        run("INSERT INTO users (id, google_sub, email, email_norm, name, created_at, last_login_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (user_id, sub, email[:254], norm, name[:120], now, now))
        return "ok", user_id


# ── Sessions ──────────────────────────────────────────────────────────────

def is_customer_token(token: str | None) -> bool:
    return bool(token) and token.startswith(_TOKEN_PREFIX)


def create_session(user_id: str) -> tuple[str, datetime]:
    """(raw_token, expires_at). Only the hash is stored."""
    token = _TOKEN_PREFIX + secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
    with _txn() as run:
        run("DELETE FROM user_sessions WHERE expires_at < ?", (_now(),))
        run("INSERT INTO user_sessions (token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
            (_hash(token), user_id, _now(), expires.isoformat()))
    return token, expires


def session_user(token: str) -> dict | None:
    """The signed-in customer {id, email, name}, or None.

    Reads the account on every request, so a suspension or deletion bites on
    the very next one rather than when the cookie runs out.
    """
    if not is_customer_token(token):
        return None
    with _txn() as run:
        rows, _ = run(
            "SELECT u.id, u.email, u.name FROM user_sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ? AND u.suspended_at IS NULL",
            (_hash(token), _now()))
    return dict(rows[0]) if rows else None


def destroy_session(token: str) -> None:
    with _txn() as run:
        run("DELETE FROM user_sessions WHERE token_hash = ?", (_hash(token),))


# ── Account management ────────────────────────────────────────────────────

def list_accounts() -> list[dict]:
    """For the owner's admin view. Who has an account, never what is in it."""
    with _txn() as run:
        rows, _ = run("SELECT id, email, name, created_at, last_login_at, suspended_at "
                      "FROM users ORDER BY created_at DESC")
    out = []
    for r in rows:
        r = dict(r)
        r["suspended"] = bool(r.pop("suspended_at"))
        out.append(r)
    return out


def set_suspended(user_id: str, suspended: bool) -> bool:
    with _txn() as run:
        _, changed = run("UPDATE users SET suspended_at = ? WHERE id = ?",
                         (_now() if suspended else None, user_id))
        if suspended:
            run("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
    return changed > 0


def delete_account(user_id: str) -> bool:
    """Erase the account and everything keyed to it, approval included, so a
    later sign-in starts from a fresh request. False if it was already gone."""
    with _txn() as run:
        rows, _ = run("SELECT email, email_norm FROM users WHERE id = ?", (user_id,))
        if not rows:
            return False
        emails = rows[0]["email_norm"], rows[0]["email"].strip().lower()
        # By address too, because a key can outlive its request. By the request as
        # well, because LOWER() in SQLite knows only the letters A to Z.
        run("UPDATE guest_keys SET label = ? WHERE LOWER(label) IN (?,?) OR label IN "
            "(SELECT email FROM access_requests WHERE email_norm IN (?,?))", (REMOVED_LABEL, *emails, *emails))
        run("DELETE FROM access_requests WHERE email_norm IN (?,?)", emails)
        _, gone = run("DELETE FROM users WHERE id = ?", (user_id,))
    return gone > 0


# ── Books ─────────────────────────────────────────────────────────────────
# api.py reaches every holding, watchlist, profile and saved run through one of
# these two classes. They answer the same calls in the same shapes, so a route
# cannot tell — and cannot get wrong — whose book it is serving.

class OwnerBook:
    """The operator's book. Saved runs are still split by who ran them."""

    def __init__(self, tier: str, guest_key_id: int | None):
        self._tier, self._key = tier, guest_key_id

    def positions(self):                  return _store().positions()
    def upsert_position(self, t, data):   return _store().upsert_position(t, data)
    def delete_position(self, t):         return _store().delete_position(t)
    def watchlist(self):                  return _store().watchlist()
    def add_watch(self, t, note="", sector=""): return _store().add_watch(t, note, sector)
    def delete_watch(self, t):            return _store().delete_watch(t)
    def profile(self):                    return _store().profile()
    def save_profile(self, data):         return _store().save_profile(data)
    def outlook(self):                    return _store().get_outlook()
    def save_run(self, t, mode, payload): _store().save_research_run(t, mode, self._tier, self._key, payload)
    def runs(self, t):                    return _store().list_research_runs(t, self._tier, self._key)


def _store():
    import store
    return store


_POSITION_FIELDS = ("shares", "avg_cost", "buy_date", "stop_loss", "trim_at", "thesis", "sector")


class UserBook:
    """One customer's book."""

    def __init__(self, user_id: str):
        if not user_id:
            raise ValueError("a customer's book needs a user id")
        self._id = user_id

    # ── Positions ──
    def positions(self) -> dict[str, dict]:
        with _txn() as run:
            rows, _ = run("SELECT * FROM user_positions WHERE user_id = ? ORDER BY ticker", (self._id,))
        # Buy tranches are the owner's config-file feature; customers have none.
        return {r["ticker"]: {**{f: r[f] for f in _POSITION_FIELDS}, "tranches": []} for r in rows}

    def upsert_position(self, ticker: str, data: dict) -> str:
        """Partial update, like store.upsert_position(): only the keys in `data`
        change. Read and write share a transaction so two tabs cannot undo
        each other."""
        t = validate_ticker(ticker)
        with _txn() as run:
            rows, _ = run("SELECT * FROM user_positions WHERE user_id = ? AND ticker = ?", (self._id, t))
            if not rows:
                self._room(run, "user_positions", MAX_POSITIONS, "portfolio")
            old = {f: rows[0][f] for f in _POSITION_FIELDS} if rows else {}
            new = {**old, **{k: v for k, v in data.items() if k in _POSITION_FIELDS}}
            run("DELETE FROM user_positions WHERE user_id = ? AND ticker = ?", (self._id, t))
            run("INSERT INTO user_positions (user_id, ticker, shares, avg_cost, buy_date, "
                "stop_loss, trim_at, thesis, sector) VALUES (?,?,?,?,?,?,?,?,?)",
                (self._id, t, new.get("shares"), new.get("avg_cost"), new.get("buy_date"),
                 new.get("stop_loss"), new.get("trim_at"),
                 new.get("thesis") or "", new.get("sector") or ""))
        return t

    def delete_position(self, ticker: str) -> bool:
        return self._delete("user_positions", ticker)

    # ── Watchlist ──
    def watchlist(self) -> dict[str, dict]:
        with _txn() as run:
            rows, _ = run("SELECT * FROM user_watchlist WHERE user_id = ? ORDER BY ticker", (self._id,))
        return {r["ticker"]: {"thesis": r["note"], "note": r["note"], "tranches": None,
                              "brent_gated": False, "exchange": None, "sector": r["sector"] or None}
                for r in rows}

    def add_watch(self, ticker: str, note: str = "", sector: str = "") -> str:
        t = validate_ticker(ticker)
        with _txn() as run:
            rows, _ = run("SELECT sector FROM user_watchlist WHERE user_id = ? AND ticker = ?", (self._id, t))
            if rows:
                run("UPDATE user_watchlist SET note = ?, sector = ? WHERE user_id = ? AND ticker = ?",
                    ((note or "")[:500], (sector or rows[0]["sector"])[:80], self._id, t))
            else:
                self._room(run, "user_watchlist", MAX_WATCH, "watchlist")
                run("INSERT INTO user_watchlist (user_id, ticker, note, sector, added_at) VALUES (?,?,?,?,?)",
                    (self._id, t, (note or "")[:500], (sector or "")[:80], _now()))
        return t

    def delete_watch(self, ticker: str) -> bool:
        return self._delete("user_watchlist", ticker)

    # ── Profile ──
    def profile(self) -> dict | None:
        with _txn() as run:
            rows, _ = run("SELECT * FROM user_profiles WHERE user_id = ?", (self._id,))
        if not rows:
            return None
        p = dict(rows[0])
        p.pop("user_id")
        p["sectors"] = json.loads(p["sectors"])
        return p

    def save_profile(self, data: dict) -> dict:
        """Same whitelist as store.save_profile(), from the same value sets."""
        s = _store()

        def pick(field, allowed, default):
            return data.get(field) if data.get(field) in allowed else default

        with _txn() as run:
            rows, _ = run("SELECT created_at FROM user_profiles WHERE user_id = ?", (self._id,))
            run("DELETE FROM user_profiles WHERE user_id = ?", (self._id,))
            run("INSERT INTO user_profiles (user_id, name, experience, risk, horizon, sectors, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (self._id, str(data.get("name") or "").strip()[:60],
                 pick("experience", s._EXPERIENCE, "intermediate"),
                 pick("risk", s._RISK, "balanced"),
                 pick("horizon", s._HORIZON, "1to3y"),
                 json.dumps([str(x)[:40] for x in (data.get("sectors") or [])][:12]),
                 rows[0]["created_at"] if rows else _now(), _now()))
        return self.profile()

    def outlook(self) -> None:
        return None          # a paid run on the owner's key; not offered to customers

    # ── Saved research ──
    def save_run(self, ticker: str, mode: str, payload: dict) -> None:
        t = validate_ticker(ticker)
        with _txn() as run:
            last = run("SELECT MAX(id) AS n FROM user_research_runs WHERE user_id = ?", (self._id,))[0][0]["n"]
            run("INSERT INTO user_research_runs (user_id, id, ticker, mode, payload, created_at) "
                "VALUES (?,?,?,?,?,?)", (self._id, (last or 0) + 1, t, mode, json.dumps(payload), _now()))
            run("DELETE FROM user_research_runs WHERE user_id = ? AND ticker = ? AND id NOT IN "
                "(SELECT id FROM user_research_runs WHERE user_id = ? AND ticker = ? ORDER BY id DESC LIMIT ?)",
                (self._id, t, self._id, t, RUNS_PER_TICKER))
            run("DELETE FROM user_research_runs WHERE user_id = ? AND id NOT IN "
                "(SELECT id FROM user_research_runs WHERE user_id = ? ORDER BY id DESC LIMIT ?)",
                (self._id, self._id, RUNS_TOTAL))

    def runs(self, ticker: str) -> list[dict]:
        t = validate_ticker(ticker)
        with _txn() as run:
            rows, _ = run("SELECT id, ticker, mode, payload, created_at FROM user_research_runs "
                          "WHERE user_id = ? AND ticker = ? ORDER BY id DESC", (self._id, t))
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    # ── Shared ──
    def _room(self, run, table: str, limit: int, label: str) -> None:
        n = run(f"SELECT COUNT(*) AS n FROM {table} WHERE user_id = ?", (self._id,))[0][0]["n"]
        if n >= limit:
            raise ValueError(f"your {label} is full ({limit} tickers) — remove one first")

    def _delete(self, table: str, ticker: str) -> bool:
        t = validate_ticker(ticker)
        with _txn() as run:
            _, gone = run(f"DELETE FROM {table} WHERE user_id = ? AND ticker = ?", (self._id, t))
        return gone > 0
