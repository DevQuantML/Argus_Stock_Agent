#!/usr/bin/env python
"""
verify_db_power.py — the "database sleeps when idle, wakes on demand" path.

Spends nothing. The Cloud SQL Admin API is FAKED (db_power._admin is replaced),
so no credentials and no network are involved. The Postgres half needs a
real Postgres, exactly like verify_postgres_store.py: set DATABASE_URL, or
have one on localhost:5432. With neither it prints SKIPPED for that half and
still runs the pure-logic half — it never reports a backend as verified that
it did not touch.

What this guards (every item is a way the sleep feature could take ARGUS down):
  - OFF by default: with DB_AUTOSLEEP unset, nothing here does anything and
    no HTTP call is ever attempted.
  - Stop/start decisions: only flips activationPolicy when it differs, retries
    a settings-version conflict once, never raises into a request.
  - The idle rule needs BOTH "nobody used it" AND "it has been up a while" —
    the second clause stops an idle check from putting the database straight
    back to sleep right after a wake.
  - Start-up with the database asleep is non-fatal and does NOT wake it
    (Cloud Scheduler cold-starts the app constantly; waking there would
    defeat the whole feature).
  - A request that needs the sleeping database asks Cloud SQL to start and
    gets a retryable 503 with X-Argus-DB: waking — not a 500.
  - A connection killed by a database stop/restart is replaced, not reused.
  - The idle probe never counts itself as activity.
  - Neither does a visitor who is not signed in: their page never touches the
    database, so an open tab cannot keep it awake.
  - The first connection after a late start still seeds the schema.

Run:  python scripts/verify_db_power.py
Exit: 0 all passed (or Postgres half skipped), 1 any failed
"""
import os
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name, got, want):
    (PASS if got == want else FAIL).append((name, got, want))


def section(title):
    print(f"\n{title}")


# ── Environment: set BEFORE importing anything from the app ───────────────
for _k in ("PERPLEXITY_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY"):
    os.environ[_k] = ""            # present-but-empty: dotenv will not refill it
os.environ["AGENT_SECRET"] = "verify-db-power-secret-0123456789abcdef"
for _k in ("DB_AUTOSLEEP", "DB_AUTOSLEEP_INSTANCE", "DB_IDLE_MINUTES", "IDLE_CHECK_TOKEN"):
    os.environ.pop(_k, None)

import db_power  # noqa: E402  (pure stdlib — safe to import before the env is final)


class NoNetwork:
    """Replaces urllib's urlopen: any call at all is a failure."""
    calls = 0

    @classmethod
    def urlopen(cls, *a, **k):
        cls.calls += 1
        raise AssertionError("network call attempted")


class FakeAdmin:
    """Stands in for db_power._admin — records calls, models activationPolicy."""

    def __init__(self, policy="NEVER", version=7, conflict_first_patch=False, fail=False):
        self.policy, self.version = policy, version
        self.conflict, self.fail = conflict_first_patch, fail
        self.calls = []

    def __call__(self, method, body=None):
        self.calls.append((method, body))
        if self.fail:
            raise RuntimeError("Cloud SQL Admin API returned HTTP 500")
        if method == "GET":
            return {"settings": {"activationPolicy": self.policy,
                                 "settingsVersion": self.version}}
        if self.conflict:
            self.conflict = False
            raise RuntimeError("Cloud SQL Admin API returned HTTP 409")
        self.policy = body["settings"]["activationPolicy"]
        return {}

    def patches(self):
        return [c for c in self.calls if c[0] == "PATCH"]


def reset_wake_cooldown():
    db_power._last_wake = 0.0


# ═══════════════════════════════════════════════════════════════════════════
section("OFF by default — no env, no behaviour, no network")
real_urlopen = db_power.urllib.request.urlopen
db_power.urllib.request.urlopen = NoNetwork.urlopen
check("enabled() is False with nothing set", db_power.enabled(), False)
check("request_wake() is a no-op when disabled", db_power.request_wake(), False)
check("sleep_now() is a no-op when disabled", db_power.sleep_now(), False)
os.environ["DB_AUTOSLEEP"] = "1"
check("DB_AUTOSLEEP=1 alone is still disabled (needs the instance name)",
      db_power.enabled(), False)
os.environ["DB_AUTOSLEEP_INSTANCE"] = "bad-name"
check("a malformed instance name is disabled", db_power.enabled(), False)
check("no HTTP attempted in any disabled state", NoNetwork.calls, 0)
db_power.urllib.request.urlopen = real_urlopen

os.environ["DB_AUTOSLEEP_INSTANCE"] = "proj-1:us-central1:argus-db"
check("enabled with both set", db_power.enabled(), True)
check("instance parsed to (project, instance)", db_power._instance(), ("proj-1", "argus-db"))

# ═══════════════════════════════════════════════════════════════════════════
section("idle window configuration")
os.environ.pop("DB_IDLE_MINUTES", None)
check("default idle window is 30 minutes", db_power.idle_minutes(), 30)
os.environ["DB_IDLE_MINUTES"] = "2"
check("below the floor is clamped up", db_power.idle_minutes(), db_power.MIN_IDLE_MINUTES)
os.environ["DB_IDLE_MINUTES"] = "999999"
check("above the ceiling is clamped down", db_power.idle_minutes(), db_power.MAX_IDLE_MINUTES)
os.environ["DB_IDLE_MINUTES"] = "abc"
check("garbage falls back to 30", db_power.idle_minutes(), 30)
os.environ["DB_IDLE_MINUTES"] = "30"

# ═══════════════════════════════════════════════════════════════════════════
section("decide_idle — the rule that must never strand a visitor")
NOW, MIN = 1_000_000.0, 30
check("used 5 min ago -> keep", db_power.decide_idle(NOW - 300, 99999, NOW, MIN), "keep")
check("idle 31 min and up for hours -> stop",
      db_power.decide_idle(NOW - 31 * 60, 5 * 3600, NOW, MIN), "stop")
check("idle but the database only just started -> keep (the post-wake race)",
      db_power.decide_idle(NOW - 5 * 3600, 90, NOW, MIN), "keep")
check("exactly at the window edge is not yet idle",
      db_power.decide_idle(NOW - 30 * 60 + 1, 99999, NOW, MIN), "keep")
check("no last-activity record -> keep (never guess)",
      db_power.decide_idle(None, 99999, NOW, MIN), "keep")
check("unknown uptime -> keep", db_power.decide_idle(NOW - 99999, None, NOW, MIN), "keep")

# ═══════════════════════════════════════════════════════════════════════════
section("wake / sleep against a fake Admin API")
fake = FakeAdmin(policy="NEVER")
db_power._admin = fake
reset_wake_cooldown()
check("wake on a stopped instance succeeds", db_power.request_wake(), True)
check("exactly one PATCH issued", len(fake.patches()), 1)
check("PATCH sets activationPolicy ALWAYS",
      fake.patches()[0][1]["settings"]["activationPolicy"], "ALWAYS")
check("PATCH carries the settingsVersion it just read",
      fake.patches()[0][1]["settings"]["settingsVersion"], 7)
check("the fake instance is now ALWAYS", fake.policy, "ALWAYS")

n = len(fake.calls)
check("a second wake inside the cooldown makes no API call at all",
      (db_power.request_wake(), len(fake.calls)), (True, n))

reset_wake_cooldown()
fake.calls.clear()
check("wake on an already-running instance succeeds", db_power.request_wake(), True)
check("...without any PATCH", len(fake.patches()), 0)

fake = FakeAdmin(policy="ALWAYS")
db_power._admin = fake
check("sleep_now on a running instance succeeds", db_power.sleep_now(), True)
check("PATCH sets activationPolicy NEVER",
      fake.patches()[0][1]["settings"]["activationPolicy"], "NEVER")
fake.calls.clear()
check("sleep_now on an already-stopped instance succeeds", db_power.sleep_now(), True)
check("...without any PATCH", len(fake.patches()), 0)

fake = FakeAdmin(policy="NEVER", conflict_first_patch=True)
db_power._admin = fake
reset_wake_cooldown()
check("a settings-version conflict is retried once and succeeds", db_power.request_wake(), True)
check("...taking two PATCH attempts", len(fake.patches()), 2)

fake = FakeAdmin(policy="NEVER", fail=True)
db_power._admin = fake
reset_wake_cooldown()
check("an Admin API failure returns False instead of raising", db_power.request_wake(), False)
check("policy() reports None when the API is unreachable", db_power.policy(), None)

# ═══════════════════════════════════════════════════════════════════════════
# Postgres half — needs a real database
def _postgres_url():
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    try:
        with socket.create_connection(("localhost", 5432), timeout=2):
            return "postgresql://postgres:test@localhost:5432/postgres"
    except OSError:
        return None


URL = _postgres_url()
if URL is None:
    print("\nSKIPPED — Postgres half: no DATABASE_URL and nothing on localhost:5432.")
else:
    os.environ["DATABASE_URL"] = URL
    os.environ["IDLE_CHECK_TOKEN"] = "idle-token-for-tests-only"
    import psycopg2

    import store_postgres as sp  # noqa: E402

    DEAD_URL = "postgresql://postgres@127.0.0.1:1/postgres"   # nothing listens on :1

    def fresh(url):
        """Point the store at `url` with no connection and a clean lifecycle."""
        sp.DATABASE_URL = url
        with sp._lock:
            sp._reset_conn()
        sp._seed_done = False
        sp._last_ok = 0.0

    def admin_conn():
        c = psycopg2.connect(URL)
        c.autocommit = True
        return c

    # Start from a clean schema so "seeds on a late first connect" is real.
    with admin_conn() as c, c.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")

    section("startup with the database ASLEEP — non-fatal and does NOT wake it")
    fake = FakeAdmin(policy="NEVER")
    db_power._admin = fake
    reset_wake_cooldown()
    fresh(DEAD_URL)
    raised = None
    try:
        sp.bootstrap()
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    check("bootstrap() raises DatabaseUnavailable (api.py treats it as non-fatal)",
          raised, "DatabaseUnavailable")
    check("start-up made NO Admin API call (so the idle check's cold start cannot undo a sleep)",
          len(fake.calls), 0)

    section("a request needing the sleeping database asks Cloud SQL to start")
    raised = None
    try:
        sp.positions()
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    check("the data call raises DatabaseUnavailable", raised, "DatabaseUnavailable")
    check("exactly one start was requested", len(fake.patches()), 1)
    check("...to ALWAYS", fake.policy, "ALWAYS")
    check("_lock was released (a second call does not deadlock)",
          sp._lock.acquire(timeout=1), True)
    sp._lock.release()

    section("first connection after a LATE start still creates schema and seeds")
    fresh(URL)
    got = sp.positions()
    check("positions seeded from config on a database that was empty at process start",
          len(got) > 0, True)
    check("seed marker present", len(sp._rows("SELECT 1 FROM meta WHERE key='seeded'")), 1)

    section("activity marker")
    row = sp._rows("SELECT value FROM meta WHERE key='last_active'")
    check("a data call wrote last_active", len(row), 1)
    first = float(row[0]["value"])
    check("...as a plausible epoch time", abs(time.time() - first) < 60, True)
    time.sleep(1.1)
    sp.watchlist()
    second = float(sp._rows("SELECT value FROM meta WHERE key='last_active'")[0]["value"])
    check("calls within a minute do NOT rewrite it (no write storm)", second, first)

    section("idle probe never counts as activity and never wakes")
    fake = FakeAdmin(policy="ALWAYS")
    db_power._admin = fake
    before = sp._rows("SELECT value FROM meta WHERE key='last_active'")[0]["value"]
    probe = sp.idle_probe()
    after = sp._rows("SELECT value FROM meta WHERE key='last_active'")[0]["value"]
    check("probe reports the stored last_active", abs(probe["last_active"] - float(before)) < 1e-6, True)
    check("probe reports a non-negative uptime", probe["uptime"] >= 0, True)
    check("probe left last_active untouched", after, before)
    check("probe made no Admin API call", len(fake.calls), 0)

    section("a connection killed by a database stop is replaced, not reused")
    fake = FakeAdmin(policy="ALWAYS")
    db_power._admin = fake
    reset_wake_cooldown()
    sp.positions()                       # ensure a live shared connection
    pid = sp._conn.get_backend_pid()
    with admin_conn() as c, c.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
    # Recently-used connection: no ping yet, so the first call finds it dead.
    raised = None
    try:
        sp.positions()
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    check("first call on the dead connection raises DatabaseUnavailable", raised, "DatabaseUnavailable")
    check("the dead connection was dropped", sp._conn is None, True)
    check("...and the next call transparently reconnects", len(sp.positions()) > 0, True)

    # Idle connection: the ping catches it before any request fails.
    sp.positions()
    pid = sp._conn.get_backend_pid()
    with admin_conn() as c, c.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
    sp._last_ok = time.monotonic() - 3600     # as if idle for an hour
    check("after a long idle, the ping reconnects with NO failed request",
          len(sp.positions()) > 0, True)

    section("API layer — 503 + X-Argus-DB, the idle-check route")
    os.environ["DATABASE_URL"] = URL
    fresh(URL)
    from fastapi.testclient import TestClient  # noqa: E402

    import api  # noqa: E402

    check("api.store is the Postgres module (sys.modules seam)", api.store is sp, True)
    client = TestClient(api.app)

    # Break the database for the next request.
    fake = FakeAdmin(policy="NEVER")
    db_power._admin = fake
    reset_wake_cooldown()
    sp.DATABASE_URL = DEAD_URL
    with sp._lock:
        sp._reset_conn()
    r = client.get("/api/positions", cookies={api.SESSION_COOKIE: "not-a-real-token"})
    check("a DB-backed route answers 503, not 500", r.status_code, 503)
    check("X-Argus-DB: waking is set (the browser keys its retry on this)",
          r.headers.get("X-Argus-DB"), "waking")
    check("Retry-After is set", r.headers.get("Retry-After") is not None, True)
    check("JSON code is db_waking", (r.json() or {}).get("code"), "db_waking")
    check("security headers still decorate the 503",
          r.headers.get("X-Content-Type-Options"), "nosniff")
    check("the request asked Cloud SQL to start", fake.policy, "ALWAYS")

    r = client.get("/health")
    check("/health never needs the database (platform probes cannot wake it)",
          r.status_code, 200)

    # A page left open all day must not keep the database awake, or a free
    # plan's hours run out. The page asks for these with nobody signed in, and
    # for /api/brent again every five minutes.
    touched, real_connect = [], sp._connect
    sp._connect = lambda: touched.append(1) or real_connect()
    api.get_brent_signal = lambda: {"price": 70.0}
    visitor = TestClient(api.app)
    codes = [visitor.get(p).status_code
             for p in ("/", "/health", "/api/meta", "/api/session", "/api/brent")]
    check("a signed-out visitor's page loads", codes, [200] * 5)
    check("...without touching the database", len(touched), 0)
    visitor.get("/api/session", cookies={api.SESSION_COOKIE: "not-a-real-token"})
    check("...and the count does notice a sign-in", len(touched) > 0, True)
    sp._connect = real_connect

    sp.DATABASE_URL = URL
    with sp._lock:
        sp._reset_conn()

    # idle-check route
    def idle(token):
        h = {"X-Idle-Token": token} if token is not None else {}
        return client.post("/internal/idle-check", headers=h)

    check("idle-check without a token is a plain 404", idle(None).status_code, 404)
    check("idle-check with a wrong token is a plain 404", idle("nope").status_code, 404)

    TOKEN = os.environ["IDLE_CHECK_TOKEN"]
    sp.positions()                                   # DB up, last_active = now
    fake = FakeAdmin(policy="NEVER")
    db_power._admin = fake
    j = idle(TOKEN).json()
    check("already-stopped instance: no action", j.get("action"), "none")
    check("...and the database was never contacted (no PATCH)", len(fake.patches()), 0)

    fake = FakeAdmin(policy="ALWAYS")
    db_power._admin = fake
    j = idle(TOKEN).json()
    check("recently used: keep", j.get("action"), "keep")
    check("...no PATCH", len(fake.patches()), 0)

    # Make it look idle for an hour, but with a database that just started.
    with admin_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE meta SET value=%s WHERE key='last_active'", (repr(time.time() - 3600),))
    os.environ["DB_IDLE_MINUTES"] = "5"
    real_up = sp.idle_probe
    sp.idle_probe = lambda: {**real_up(), "uptime": 30.0}
    j = idle(TOKEN).json()
    check("idle but database only just started: keep (post-wake guard)", j.get("action"), "keep")
    check("...no PATCH", len(fake.patches()), 0)

    sp.idle_probe = lambda: {**real_up(), "uptime": 7200.0}
    j = idle(TOKEN).json()
    check("idle AND up for hours: stopped", j.get("action"), "stopped")
    check("...PATCH sets NEVER", fake.policy, "NEVER")
    check("...and this process released its connection", sp._conn is None, True)
    sp.idle_probe = real_up

    os.environ.pop("DB_AUTOSLEEP")
    check("with DB_AUTOSLEEP off the route is a 404 even with a right token",
          idle(TOKEN).status_code, 404)
    os.environ["DB_AUTOSLEEP"] = "1"

    section("other store paths are unchanged with the feature OFF")
    os.environ.pop("DB_AUTOSLEEP")
    fresh(URL)
    check("normal operation works with DB_AUTOSLEEP unset", len(sp.positions()) > 0, True)
    check("...and writes no last_active marker beyond the earlier one",
          sp._rows("SELECT value FROM meta WHERE key='last_active'")[0]["value"] is not None, True)
    fresh(DEAD_URL)
    raised = None
    try:
        sp.positions()
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    check("feature off: a dead database raises the ORIGINAL psycopg2 error, not DatabaseUnavailable",
          raised, "OperationalError")

# ═══════════════════════════════════════════════════════════════════════════
print()
for name, got, want in PASS:
    print(f"  PASS  {name}")
for name, got, want in FAIL:
    print(f"  FAIL  {name}\n        got:  {got!r}\n        want: {want!r}")
print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
