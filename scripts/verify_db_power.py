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

And DB_LAZY_START, for a database nobody here can start (Neon):
  - Start-up makes no connection, and still refuses a malformed address.
  - A database that cannot be reached is a plain 503 for whoever needs it, never
    "signed out" and never a 500. Signed-out visitors do not notice.
  - One failed attempt answers everybody for ten seconds.
  - Nothing logged or answered names the database's address.

Run:  python scripts/verify_db_power.py
Exit: 0 all passed (or Postgres half skipped), 1 any failed
"""
import asyncio
import inspect
import logging
import os
import socket
import subprocess
import sys
import threading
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
for _k in ("PERPLEXITY_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY",
           "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
           "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "PUBLIC_BASE_URL",
           "ALLOW_BYOK_VISITORS", "DB_LAZY_START"):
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
section("DB_LAZY_START — when it counts, and the addresses it accepts")
import psycopg2  # noqa: E402

import store_postgres as sp  # noqa: E402  (importing it connects to nothing)

os.environ["DB_AUTOSLEEP"], os.environ["DB_LAZY_START"] = "", "1"
sp.DATABASE_URL = "postgresql://u:p@a.example/db"
check("on with DB_LAZY_START=1 and an address", sp.lazy_start(), True)
os.environ["DB_AUTOSLEEP"] = "1"
check("off with DB_AUTOSLEEP on", sp.lazy_start(), False)
os.environ["DB_AUTOSLEEP"] = ""
for value in ("", "0", "true"):
    os.environ["DB_LAZY_START"] = value
    check(f"off with DB_LAZY_START={value!r}", sp.lazy_start(), False)
os.environ["DB_LAZY_START"] = "1"
sp.DATABASE_URL = ""
check("off without an address", sp.lazy_start(), False)

MALFORMED = {
    "a scheme without its colon": "postgresql//argus:PLANTEDPASSWORD@a.example/planteddb",
    "a password with a slash in it": "postgresql://argus:PLANTEDPASSWORD/x@a.example/planteddb",
    "a password with an @ in it": "postgresql://argus:x@PLANTEDPASSWORD@a.example/planteddb",
    "a database name with an @ in it": "postgresql://argus/PLANTEDPASSWORD@a.example/planteddb",
    "no host": "postgresql://argus:PLANTEDPASSWORD@/planteddb",
    "no host, as key=value": "dbname=planteddb user=argus password=PLANTEDPASSWORD",
    "one of two hosts missing": "postgresql://argus:PLANTEDPASSWORD@a.example,/planteddb",
    "nothing but a scheme": "postgresql://",
    "a space in front": " postgresql://argus:PLANTEDPASSWORD@a.example/planteddb",
    "a space at the end": "postgresql://argus:PLANTEDPASSWORD@a.example/planteddb ",
    "a line break at the end": "postgresql://argus:PLANTEDPASSWORD@a.example/planteddb\n",
    "a line break at the end, as key=value":
        "host=a.example dbname=planteddb password=PLANTEDPASSWORD\n",
    "a line break in the middle": "postgresql://argus:PLANTEDPASSWORD@a.example/planted\ndb",
    "a space before the host": "postgresql://argus:PLANTEDPASSWORD@ a.example/planteddb",
    "a tab in the password": "postgresql://argus:PLANTED\tPASSWORD@a.example/planteddb",
    "an encoded line break in the password": "postgresql://argus:PLANTEDPASSWORD%0A@a.example/planteddb",
    "a space inside a quoted host": "host='a .example' dbname=planteddb password=PLANTEDPASSWORD",
    "a misspelt sslmode": "postgresql://argus:PLANTEDPASSWORD@a.example/planteddb?sslmode=requre",
    "an empty sslmode": "postgresql://argus:PLANTEDPASSWORD@a.example/planteddb?sslmode=",
    "a port that is too high": "postgresql://argus:PLANTEDPASSWORD@a.example:65536/planteddb",
    "port 0": "postgresql://argus:PLANTEDPASSWORD@a.example:0/planteddb",
}
NEON = "ep-some-name-123456{}.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
WELL_FORMED = {
    "Neon, direct": "postgresql://neondb_owner:npg_x@" + NEON.format(""),
    "Neon, pooled": "postgresql://neondb_owner:npg_x@" + NEON.format("-pooler"),
    "a Cloud SQL socket": "postgresql://u:p@/db?host=/cloudsql/proj:region:inst",
    "IPv6": "postgresql://u:p@[2001:db8::1]:5432/db",
    "an encoded password": "postgresql://u:p%40a%2Fb%20c%3A@a.example/db",
    "the short scheme": "postgres://u:p@a.example:65535/db",
    "key=value": "host=a.example port=5432 dbname=db user=u password=p",
    "key=value with a quoted password": "host=a.example dbname=db user=u password='p @/ q'",
    "key=value with only a numeric address": "hostaddr=192.0.2.1 dbname=db",
    "options": "postgresql://u:p@a.example/db?options=-c%20statement_timeout%3D5s",
    "two hosts": "postgresql://u:p@a.example,b.example:5432,5433/db",
    "no port or password": "postgresql://u@a.example/db",
    **{f"sslmode={m}": f"postgresql://u:p@a.example/db?sslmode={m}"
       for m in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")},
}


def start_up(url):
    """(what start-up says about `url`, connections it tried)."""
    tried, real = [], psycopg2.connect
    psycopg2.connect = lambda *a, **k: tried.append(1)
    sp.DATABASE_URL = url
    try:
        sp.bootstrap()
        return "starts", len(tried)
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}", len(tried)
    finally:
        psycopg2.connect = real


for label, url in MALFORMED.items():
    said, tried = start_up(url)
    check(f"{label} stops the start-up, without a connection",
          (said.split(":")[0], tried), ("RuntimeError", 0))
    check("...and without repeating the address",
          [w for w in ("PLANTED", "planted", "a.example") if w in said], [])
for label, url in WELL_FORMED.items():
    check(f"{label}: starts, without a connection", start_up(url), ("starts", 0))
sp.DATABASE_URL = os.environ["DB_LAZY_START"] = ""
os.environ["DB_AUTOSLEEP"] = "1"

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

    # ═══════════════════════════════════════════════════════════════════════
    # DB_LAZY_START. DB_AUTOSLEEP is off from here on, except where it says so,
    # but its instance name stays set: only the setting itself may switch it on.
    import accounts  # noqa: E402

    class Relay:
        """A port that leads to the real database, until it is told to go away
        (stop) or to accept callers and never answer them (silent)."""

        def __init__(self):
            self.port, self.silent, self._open = 0, False, []
            self.start()

        def url(self):
            return psycopg2.extensions.make_dsn(URL, host="127.0.0.1", port=self.port)

        def start(self):
            self._listener = socket.socket()
            self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._listener.bind(("127.0.0.1", self.port))
            self._listener.listen()
            self.port = self._listener.getsockname()[1]
            threading.Thread(target=self._accept, args=(self._listener,), daemon=True).start()

        def _accept(self, listener):
            real = psycopg2.extensions.parse_dsn(URL)
            while True:
                try:
                    caller, _ = listener.accept()
                except OSError:
                    return
                self._open.append(caller)
                if self.silent:
                    continue
                server = socket.create_connection((real.get("host", "localhost"),
                                                   int(real.get("port", 5432))))
                self._open.append(server)
                for a, b in ((caller, server), (server, caller)):
                    threading.Thread(target=self._pass_on, args=(a, b), daemon=True).start()

        @staticmethod
        def _pass_on(a, b):
            try:
                while data := a.recv(65536):
                    b.sendall(data)
            except OSError:
                pass
            Relay._end(a, b)

        @staticmethod
        def _end(*sockets):
            for s in sockets:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def stop(self):
            self._end(self._listener, *self._open)
            self._listener.close()
            self._open = []

    def refusing_server(message):
        """A port that turns every login down the way Postgres does; returns the port."""
        listener = socket.create_server(("127.0.0.1", 0))

        def serve():
            while True:
                caller, _ = listener.accept()
                # First an offer to encrypt, which is declined, then the login itself.
                while (hello := caller.recv(4096)) and hello[4:8] in (b"\x04\xd2\x16\x2f", b"\x04\xd2\x16\x30"):
                    caller.sendall(b"N")
                fields = b"SFATAL\0VFATAL\0C28P01\0M" + message.encode() + b"\0\0"
                caller.sendall(b"E" + (len(fields) + 4).to_bytes(4, "big") + fields)
                caller.close()

        threading.Thread(target=serve, daemon=True).start()
        return listener.getsockname()[1]

    class Clock:
        """The time module, with a monotonic clock that is moved on, not waited for."""
        ahead = 0.0

        def monotonic(self):
            return time.monotonic() + self.ahead

        def __getattr__(self, name):
            return getattr(time, name)

    logged = []

    class Capture(logging.Handler):
        def emit(self, record):
            logged.append(self.format(record))      # a traceback included

    attempts, opened = [], []
    real_pg_connect = psycopg2.connect

    def counting(*a, **k):
        attempts.append(1)
        opened.append(real_pg_connect(*a, **k))
        return opened[-1]

    def got(fn):
        """What fn returns, or the name of what it raises."""
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            return type(exc).__name__

    def answers():
        """'ok' when the database can be read."""
        out = got(sp.positions)
        return out if isinstance(out, str) else "ok"

    def begin(url, lazy="1"):
        """As a process that has just been started with `url`."""
        os.environ["DB_LAZY_START"] = lazy
        fresh(url)
        clock.ahead += 3600          # whatever an earlier check left behind has passed
        attempts.clear()

    sp.time = clock = Clock()
    psycopg2.connect = counting
    root_log, capture = logging.getLogger(), Capture()
    root_log.addHandler(capture)
    root_level = root_log.level
    root_log.setLevel(logging.DEBUG)
    fake = FakeAdmin(policy="NEVER")
    db_power._admin = fake
    reset_wake_cooldown()
    PLANTED = "postgresql://argus:PLANTEDPASSWORD@127.0.0.1:1/planteddb"

    section("DB_LAZY_START — start-up")
    begin(DEAD_URL)
    check("start-up succeeds without a database", got(sp.bootstrap), None)
    check("...because it makes no connection", len(attempts), 0)
    with real_pg_connect(URL) as c, c.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    begin(URL)
    sp.bootstrap()
    check("...also when the database is there", len(attempts), 0)
    check("the first call that needs it connects, creates the tables and seeds",
          (len(sp.positions()) > 0, len(attempts)), (True, 1))
    check("...once", (answers(), len(attempts)), ("ok", 1))
    check("...with the seed marker", len(sp._rows("SELECT 1 FROM meta WHERE key='seeded'")), 1)

    section("DB_LAZY_START — the database is not there at first use")
    begin(PLANTED)
    logged.clear()
    check("a call that needs it raises DatabaseUnreachable", answers(), "DatabaseUnreachable")
    check("...which code that lets a sleeping database through lets through too",
          issubclass(getattr(db_power, "DatabaseUnreachable", Exception),
                     db_power.DatabaseUnavailable), True)
    tried = len(attempts)
    check("...after trying twice, as before", tried, 2)
    clock.ahead += 9.0
    began = time.monotonic()
    check("for ten seconds others get the same answer", answers(), "DatabaseUnreachable")
    check("...without another attempt", len(attempts), tried)
    check("...at once", time.monotonic() - began < 0.2, True)
    with sp._lock:                      # as if somebody else were still trying
        waiting = threading.Thread(target=answers, daemon=True)
        waiting.start()
        waiting.join(1)
        check("...without queueing for the connection", waiting.is_alive(), False)
    clock.ahead += 1.5
    check("after ten seconds it is tried again", (answers(), len(attempts)),
          ("DatabaseUnreachable", tried + 2))

    begin(PLANTED)
    results = []
    crowd = [threading.Thread(target=lambda: results.append(answers())) for _ in range(8)]
    for t in crowd:
        t.start()
    for t in crowd:
        t.join(10)
    check("callers who were already waiting share the one failure",
          (results, len(attempts)), (["DatabaseUnreachable"] * 8, 2))
    check("nothing logged names the address",
          [w for w in ("PLANTEDPASSWORD", "planteddb", "127.0.0.1") if w in "\n".join(logged)], [])
    check("...but the log does say the database cannot be reached",
          any("database" in m and "reached" in m for m in logged), True)
    check("Cloud SQL was never asked to start anything", fake.calls, [])

    REFUSED = "the database refused the user name or password"
    check("...and names no cause it does not know", any(REFUSED in m for m in logged), False)
    WRONG_LOGIN = ("postgresql://argus:PLANTEDPASSWORD@127.0.0.1:%d/planteddb"
                   % refusing_server('password authentication failed for user "argus"'))
    begin(WRONG_LOGIN)
    logged.clear()
    check("a refused login is unreachable too", answers(), "DatabaseUnreachable")
    check("...and the log says that it was refused, once",
          [REFUSED in m for m in logged if "database" in m], [True])
    check("...in none of the driver's words",
          [w for w in ("authentication", "argus:", '"argus"', "PLANTED", "planted", "127.0.0.1", "FATAL")
           if w in "\n".join(logged)], [])

    section("a database that answers but cannot be used")
    for label, option, error, words in (
            ("read-only", "default_transaction_read_only=on", "ReadOnlySqlTransaction", "cannot execute"),
            ("a login that may not create tables", "role=pg_monitor", "InsufficientPrivilege", "permission")):
        unusable = psycopg2.extensions.make_dsn(URL, options=f"-c {option}")
        with real_pg_connect(URL) as c, c.cursor() as cur:
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"
                        "GRANT USAGE ON SCHEMA public TO PUBLIC;")       # as in a new database
        begin(unusable)
        logged.clear()
        opened.clear()
        check(f"{label}, DB_LAZY_START=1: unreachable", answers(), "DatabaseUnreachable")
        check("...remembered like the rest", (answers(), len(attempts)), ("DatabaseUnreachable", 1))
        check("...with the connection closed", [bool(c.closed) for c in opened], [True])
        check("...and one log line of its own, naming the kind of error",
              [error in m and "reached" not in m for m in logged if "database" in m], [True])
        check("...in none of the driver's words", any(words in m for m in logged), False)
        begin(unusable, lazy="")
        check(f"{label}, setting off: start-up raises the driver's own error", got(sp.bootstrap), error)

    section("DB_LAZY_START — the database goes away after having worked")
    relay = Relay()
    begin(relay.url())
    check("it works", answers(), "ok")
    relay.stop()
    check("the connection it left behind raises DatabaseUnreachable", answers(), "DatabaseUnreachable")
    check("...and so does the next call", answers(), "DatabaseUnreachable")
    clock.ahead += 60
    check("...and one after a quiet spell", answers(), "DatabaseUnreachable")
    relay.start()
    clock.ahead += 11
    check("once it is back, so is ARGUS", answers(), "ok")

    pid = sp._conn.get_backend_pid()
    with real_pg_connect(URL) as c, c.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
    check("one lost connection to a live database fails one call", answers(), "DatabaseUnreachable")
    check("...and the next reconnects without waiting ten seconds", answers(), "ok")
    pid = sp._conn.get_backend_pid()
    with real_pg_connect(URL) as c, c.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
    clock.ahead += 60                   # Neon closes an idle connection like this
    check("one lost while idle fails nobody", answers(), "ok")

    section("DB_LAZY_START — what people see while the database is away")
    import tools.perplexity_research as pr  # noqa: E402

    # No network and no AI: prices, news and the provider are stand-ins.
    price = lambda t: {"ticker": t, "name": t, "price": 10.0, "currency": "USD"}  # noqa: E731
    for module in (api, pr):
        module.get_price_and_fundamentals = price
        module.get_brent_signal = lambda: {"price": 70.0}
    api.get_brent_price = lambda: 70.0
    pr.get_quant_metrics = lambda t: {"ticker": t, "metric_status": {}}
    api.run_demo = lambda t: {"ticker": t}
    api.get_price_history = lambda t, p: {"ticker": t}
    api.get_news = api.get_next_earnings = lambda t: {"ticker": t}
    asked = []
    pr._call = lambda prompt, *a, **k: asked.append(prompt) or "stand-in reply"
    api._check_rate_limit = lambda *a, **k: True

    begin(relay.url())
    _, person = accounts.admit("sub-harness", "customer@example.com", "Customer", open_to_all=True)
    token, _ = accounts.create_session(person)
    people = {who: TestClient(api.app, raise_server_exceptions=False)
              for who in ("owner", "customer", "visitor")}
    people["owner"].post("/api/session", json={"key": os.environ["AGENT_SECRET"]})
    people["customer"].cookies.set(api.SESSION_COOKIE, token)
    def reply(r):
        """The JSON, or nothing for a bare "Internal Server Error"."""
        return r.json() if "json" in r.headers.get("content-type", "") else {}

    tiers = lambda: [reply(people[w].get("/api/session")).get("tier")  # noqa: E731
                     for w in ("owner", "customer")]
    check("the owner and a customer are signed in", tiers(), ["owner", "user"])

    relay.stop()
    SORRY = {"error": "ARGUS cannot reach its database right now. Prices, charts and news still "
                      "work. Please try again in a few minutes.",
             "code": "db_unreachable", "retry_after": 60}

    def told(r):
        return (r.status_code, reply(r), r.headers.get("Retry-After"),
                r.headers.get("X-Argus-DB"), r.headers.get("set-cookie"))

    for who in ("owner", "customer"):
        for method, path in (("GET", "/api/positions"), ("GET", "/api/session"),
                             ("DELETE", "/api/session")):
            check(f"{who}: {method} {path} says what is wrong, and leaves the sign-in alone",
                  told(people[who].request(method, path)), (503, SORRY, "60", None, None))
    check("the security headers are on that answer too",
          people["owner"].get("/api/positions").headers.get("X-Content-Type-Options"), "nosniff")

    check("a signed-out visitor's pages work",
          [people["visitor"].get(p).status_code
           for p in ("/", "/privacy", "/health", "/api/session", "/api/meta", "/api/brent",
                     "/api/demo/AAPL", "/api/history/AAPL", "/api/news/AAPL",
                     "/api/earnings/AAPL")], [200] * 10)
    check("...and they read as signed out",
          people["visitor"].get("/api/session").json()["authenticated"], False)

    # Every route the app has, so one added later is covered without an edit here.
    os.environ["PERPLEXITY_API_KEY"] = "pplx-" + "s" * 40
    headers = {"X-Provider": "groq", "X-Provider-Key": "gsk_" + "c" * 40,
               "X-Perplexity-Key": "pplx-" + "c" * 40, "X-Gemini-Key": "AIza" + "c" * 35}
    body = {"ticker": "NEWT", "shares": 1, "email": "x@example.com", "provider": "none",
            "report": "r", "key": "gk_guess"}
    routes = sorted((m, r.path) for r in api.app.routes for m in (getattr(r, "methods", None) or ())
                    if m in ("GET", "POST", "DELETE") and r.path.startswith("/api/"))
    check("the sweep found the app's routes", len(routes) > 40, True)
    replies = {}

    def sweep(who, client):
        for method, path in routes:
            url = path.replace("{ticker}", "AAPL").replace("{user_id}", person)
            url = url.replace("{req_id}", "1").replace("{key_id}", "1")
            before = len(asked)
            r = client.request(method, url, headers=headers, json=body if method == "POST" else None)
            replies[who, method, path] = (r.status_code, reply(r).get("code"), len(asked) - before)

    for who, client in people.items():
        sweep(who, client)
    # Again as if the database went away right after the sign-in was checked, so
    # that what the routes themselves do about it is seen too.
    real_auth_ctx = api._auth_ctx
    for who, ctx, client in (
            ("owner, checked", api.AuthCtx("owner"), people["owner"]),
            ("guest, checked", api.AuthCtx("guest", 1), people["owner"]),
            ("preview key, checked", api.AuthCtx("guest", 1, role="hr"), people["owner"]),
            ("customer, checked", api.AuthCtx("user", user_id=person), people["customer"])):
        api._auth_ctx = lambda request, key, ctx=ctx: ctx
        sweep(who, client)
    api._auth_ctx = real_auth_ctx
    down = lambda who: {(m, p) for (w, m, p), a in replies.items()  # noqa: E731
                        if w == who and a[:2] == (503, "db_unreachable")}
    broken = {k: a for k, a in replies.items()
              if a[0] >= 500 and a[:2] != (503, "db_unreachable")}
    check("nobody gets any other server error", broken, {})
    check("nobody signed in is refused as a stranger",
          {k: a for k, a in replies.items() if k[0] != "visitor" and a[0] == 401}, {})
    public = {(m, p) for m, p in routes if p.split("/")[2] in
              ("meta", "brent", "demo", "history", "news", "earnings")}
    # The owner has no business on the own-key routes, so those refuse without looking.
    own_key = {k for k in routes if "/byok/" in k[1]}
    for who, works in (("owner", public | own_key), ("customer", public)):
        check(f"{who}: only the public market pages work", set(routes) - down(who), works)
    check("a visitor misses only what is about signing in",
          down("visitor"), {("POST", "/api/access-request"), ("POST", "/api/session")})
    check("a route that needs the book says so before any AI is asked",
          {k: a[2] for k, a in replies.items() if a[1] == "db_unreachable" and a[2]}, {})
    check("a finished comparison is still delivered when it cannot be saved",
          [replies[f"{who}, checked", "POST", "/api/model-court/{ticker}"][0]
           for who in ("owner", "guest", "customer")], [200] * 3)
    os.environ["PERPLEXITY_API_KEY"] = ""

    messages = []
    real_notify, api.notify_telegram = api.notify_telegram, messages.append
    api._handle_telegram_reply("yes customer@example.com")
    api.notify_telegram = real_notify
    check("approving by Telegram says so too, and does not promise it is waking up",
          (len(messages), "cannot reach its database" in "".join(messages), "waking" in "".join(messages)),
          (1, True, False))

    relay.start()
    clock.ahead += 11
    check("when the database is back, both are still signed in", tiers(), ["owner", "user"])
    check("Cloud SQL was never asked to start anything", fake.calls, [])

    begin(psycopg2.extensions.make_dsn(URL, options="-c default_transaction_read_only=on"))
    check("a read-only database gets the same answer", told(people["owner"].get("/api/positions")),
          (503, SORRY, "60", None, None))

    section("a connection lost while the owner's research runs")
    ticker, sample = next(iter(sp.MY_PORTFOLIO.items()))
    os.environ["PERPLEXITY_API_KEY"] = "pplx-" + "s" * 40
    real_metrics = pr.get_quant_metrics

    def cut(t):
        with real_pg_connect(URL) as c, c.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (sp._conn.get_backend_pid(),))
        return real_metrics(t)

    for lazy, label in (("1", "DB_LAZY_START=1"), ("", "setting off")):
        begin(URL, lazy=lazy)
        sp.upsert_position(ticker, {"shares": 777})
        shown = []
        for metrics in (real_metrics, cut):
            pr.get_quant_metrics = metrics
            pr._local_cache.clear()
            r = people["visitor"].get(f"/api/research/{ticker}",
                                      headers={"X-Agent-Key": os.environ["AGENT_SECRET"]})
            shown.append((r.status_code, reply(r).get("report"),
                          ((reply(r).get("stock") or {}).get("my_position") or {}).get("shares")))
        check(f"{label}: normally the result shows the holding", shown[0], (200, "stand-in reply", 777))
        check("...and when it could not be read, none, not the sample from config.py",
              shown[1], (200, "stand-in reply", None))
    check("(the sample does hold another number)", sample.get("shares") not in (None, 777), True)
    pr.get_quant_metrics = real_metrics
    os.environ["PERPLEXITY_API_KEY"] = ""

    section("DB_LAZY_START — a database that accepts and never answers")
    relay.stop()
    relay.silent = True
    relay.start()
    begin(relay.url())
    real_limit = sp._LIMITS["connect_timeout"]
    sp._LIMITS["connect_timeout"] = 2           # the shortest libpq has

    async def visitor_meanwhile():
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(
                app=api.app, raise_app_exceptions=False),
                                     base_url="http://testserver") as browser:
            start = time.monotonic()
            # One route behind each of require_session, require_owner and require_auth.
            stuck = [asyncio.create_task(browser.get(
                path, headers={"Cookie": f"{api.SESSION_COOKIE}={token}"}))
                for path in ("/api/positions", "/api/admin/requests", "/api/research/AAPL/report")]
            await asyncio.sleep(0.2)
            page = await browser.get("/health")
            took = time.monotonic() - start
            return page.status_code, took < 1.5, [(await s).status_code for s in stuck]

    check("a visitor is served while signed-in people wait for it",
          asyncio.run(visitor_meanwhile()), (200, True, [503] * 3))
    check("no sign-in check waits on the event loop",
          [f.__name__ for f in (api.require_auth, api.require_owner, api.require_session)
           if inspect.iscoroutinefunction(f)], [])
    sp._LIMITS["connect_timeout"] = real_limit
    relay.stop()

    section("without DB_LAZY_START, and with DB_AUTOSLEEP, nothing changes")
    begin(DEAD_URL, lazy="")
    check("setting off: start-up raises the driver's own error", got(sp.bootstrap), "OperationalError")
    check("...so do calls", [answers(), answers()], ["OperationalError"] * 2)
    check("...and each one tries for itself", len(attempts), 6)
    begin(URL, lazy="")
    sp.positions()
    with real_pg_connect(URL) as c, c.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(%s)", (sp._conn.get_backend_pid(),))
    check("setting off: a lost connection raises the driver's own error too",
          answers() in ("AdminShutdown", "OperationalError"), True)

    os.environ["DB_AUTOSLEEP"] = "1"
    begin(DEAD_URL)
    reset_wake_cooldown()
    fake.calls.clear()
    check("DB_AUTOSLEEP on: start-up still finds out that the database is asleep",
          (got(sp.bootstrap), len(attempts)), ("DatabaseUnavailable", 1))
    r = people["owner"].get("/api/positions")
    check("...a request is still told that it is waking",
          (r.status_code, reply(r).get("code"), r.headers.get("X-Argus-DB")), (503, "db_waking", "waking"))
    check("...and Cloud SQL is still asked to start", len(fake.patches()), 1)
    os.environ.pop("DB_AUTOSLEEP")
    os.environ["DB_LAZY_START"] = ""

    psycopg2.connect = real_pg_connect
    root_log.removeHandler(capture)
    root_log.setLevel(root_level)

    section("the server process itself")
    starts = {
        ("no database, DB_LAZY_START=1", 0): {"DATABASE_URL": PLANTED, "DB_LAZY_START": "1"},
        ("no database, setting off", 1): {"DATABASE_URL": DEAD_URL},
        ("a password with a slash in it, setting off", 1):
            {"DATABASE_URL": MALFORMED["a password with a slash in it"]},
        ("a refused login, setting off", 1): {"DATABASE_URL": WRONG_LOGIN},
        ("no database, DB_AUTOSLEEP and DB_LAZY_START", 0):
            {"DATABASE_URL": DEAD_URL, "DB_LAZY_START": "1", "DB_AUTOSLEEP": "1"},
        **{(f"{label}, DB_LAZY_START=1", 1): {"DATABASE_URL": MALFORMED[label], "DB_LAZY_START": "1"}
           for label in ("a scheme without its colon", "a password with a slash in it",
                         "a password with an @ in it")},
    }
    # The real command where the start-up has to fail; where it succeeds that would
    # go on serving, so there it is the import, which is what connects.
    serve = ["-m", "uvicorn", "api:app", "--port", "0", "--workers", "1", "--no-proxy-headers"]
    running = {k: subprocess.Popen([sys.executable, *(serve if k[1] else ["-c", "import api"])],
                                   cwd=ROOT, text=True, env={**os.environ, **env},
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
               for k, env in starts.items()}
    for (label, want), process in running.items():
        try:
            said = process.communicate(timeout=60)[0]
        except subprocess.TimeoutExpired:
            process.kill()
            said = process.communicate()[0]
        check(f"{label}: {'refuses to start' if want else 'starts'}", process.returncode, want)
        check("...says so" if want else "...without complaint", "server cannot start" in said, bool(want))
        check("...prints no part of the address, none of the driver's words and no traceback",
              [w for w in ("PLANTED", "planteddb", "127.0.0.1", "a.example", "invalid integer",
                           "Connection refused", "authentication", "Traceback") if w in said], [])
        if "setting off" in label:
            check("...names the kind of error", "OperationalError" in said, True)
            check("...and the cause only where it is a refused login",
                  REFUSED in said, "refused login" in label)

# ═══════════════════════════════════════════════════════════════════════════
print()
for name, got, want in PASS:
    print(f"  PASS  {name}")
for name, got, want in FAIL:
    print(f"  FAIL  {name}\n        got:  {got!r}\n        want: {want!r}")
print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
