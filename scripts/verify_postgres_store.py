#!/usr/bin/env python
"""
verify_postgres_store.py — store_postgres.py against a REAL local Postgres.

Not free-as-in-zero-setup like every other harness in this repo — it needs
Docker (or any reachable Postgres) and is flagged as such deliberately,
matching how verify_quant.py is already the one harness that hits live
yfinance. Costs no money either way; "not free" here means "needs a service
running," not "spends."

Run against a scratch Postgres:
    docker run --rm -e POSTGRES_PASSWORD=test -p 5432:5432 postgres:16
    python scripts/verify_postgres_store.py

Or point DATABASE_URL at any reachable Postgres 13+ before running — CI does
this via a GitHub Actions `postgres:16` service container (see
.github/workflows/verify.yml). If DATABASE_URL is not set and localhost:5432
is not reachable, this exits 0 with a single SKIPPED line rather than
failing the whole suite for lack of a local Postgres — it does not silently
report the backend as verified either way.

What this mirrors from verify_access.py, translated to the Postgres backend
directly (imports store_postgres, never store — see api.py's sys.modules
seam for why the two are never mixed in one running process):
  - sessions: create/resolve/expire/destroy, guest tier tied to its key
  - guest budget atomicity: concurrent claims of the same stage race safely
    (the SAVEPOINT-wrapped INSERT in consume_guest_unit is the thing this
    proves — a bug here would show up as either a double-charge or a wedged
    transaction, not a clean 500)
  - research-run retention cap and (tier, guest_key_id) scoping, including
    the IS NOT DISTINCT FROM NULL-safety for owner rows
  - access-request anti-enumeration (new vs resubmission vs closed)

And one thing store.py cannot have, a server that goes away between requests:
  - a host that puts the database to sleep by itself (Neon: after 5 minutes)
    closes the connection, and the next visitor must not see an error
  - one failed connection attempt is tried again, a second is reported
  - neither connecting nor a silent network can hold the one lock for long

`store.py` (SQLite) needs none of this re-tested here — it already has its
own harness and is untouched by this migration.

Exit: 0 all passed (or skipped), 1 any failed.
"""
import os
import secrets
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name, got, want):
    (PASS if got == want else FAIL).append((name, got, want))


def section(title):
    print(f"\n{title}")


def _postgres_reachable(url: str) -> bool:
    """A cheap TCP probe, not a real connection attempt — good enough to
    decide 'skip' vs 'try and let a real failure show a real error'."""
    try:
        from urllib.parse import urlparse
        p = urlparse(url)
        host, port = p.hostname or "localhost", p.port or 5432
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


_DEFAULT_LOCAL = "postgresql://postgres:test@localhost:5432/postgres"
_DB_URL = os.getenv("DATABASE_URL") or _DEFAULT_LOCAL

if not _postgres_reachable(_DB_URL):
    print(f"SKIPPED — no Postgres reachable at {_DB_URL!r}.")
    print("Run: docker run --rm -e POSTGRES_PASSWORD=test -p 5432:5432 postgres:16")
    print("...then re-run this script, or set DATABASE_URL yourself.")
    sys.exit(0)

# A dedicated schema-per-run would be cleaner isolation, but this backend has
# no schema/search_path concept exposed anywhere else in the app — matching
# store_postgres.py's own "don't invent structure the app doesn't already
# have" bias. Each table is dropped and recreated instead, same effect.
os.environ["DATABASE_URL"] = _DB_URL
# This harness covers a host that needs no help to sleep or wake. The Cloud SQL
# sleep has its own, verify_db_power.py.
os.environ.pop("DB_AUTOSLEEP", None)

import psycopg2  # noqa: E402

import store_postgres as store  # noqa: E402  (see ROOT insert above)


def _reset_schema():
    """Drop every table this app owns and let bootstrap()/_connect() recreate
    them clean — the Postgres equivalent of verify_access.py's scratch
    SQLite file, since there is no throwaway-file option here."""
    store._conn = None
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute(
            "DROP TABLE IF EXISTS research_runs, guest_key_uses, key_run_units, guest_keys, "
            "sessions, access_requests, watchlist, positions, profile, "
            "outlook, meta CASCADE"
        )
    conn.commit()
    store._conn = None
    store._connect()  # recreate the schema from _SCHEMA


def main():
    _reset_schema()

    # ── Bootstrap ────────────────────────────────────────────────────────
    section("bootstrap — seeds once, ON CONFLICT DO NOTHING on a re-run")
    store.bootstrap()
    n_positions_first = len(store.positions())
    store.bootstrap()  # must be a no-op the second time
    check("bootstrap is idempotent (position count unchanged on re-run)",
          len(store.positions()), n_positions_first)

    # ── Sessions ─────────────────────────────────────────────────────────
    section("sessions — create, resolve, expire, destroy")
    token, expires = store.create_session("owner")
    info = store.session_info(token)
    check("a fresh owner session resolves", info is not None, True)
    check("...with tier owner", info["tier"] if info else None, "owner")

    store.destroy_session(token)
    check("a destroyed session no longer resolves", store.session_info(token), None)

    old_secret = os.environ.get("AGENT_SECRET")
    try:
        os.environ["AGENT_SECRET"] = "harness-secret-one"
        token, _ = store.create_session("owner")
        os.environ["AGENT_SECRET"] = "harness-secret-two"
        check("a session is not found under a changed AGENT_SECRET",
              store.session_info(token), None)
        os.environ["AGENT_SECRET"] = "harness-secret-one"
        check("...and is found again with the old one back",
              store.session_info(token) is not None, True)
        store.destroy_session(token)
    finally:
        if old_secret is None:
            os.environ.pop("AGENT_SECRET", None)
        else:
            os.environ["AGENT_SECRET"] = old_secret

    mine, _ = store.create_session("owner")
    other, _ = store.create_session("owner")
    check("revoking other owner sessions removes at least the other",
          store.revoke_other_owner_sessions(mine) >= 1, True)
    check("...the other is gone", store.session_info(other), None)
    check("...and the caller's is kept", store.session_info(mine) is not None, True)
    store.destroy_session(mine)

    past = datetime.now(timezone.utc) - timedelta(days=1)
    expired_token, _ = store.create_session("owner", expires_at=past)
    check("an already-expired session resolves to None",
          store.session_info(expired_token), None)

    # ── Guest keys + budget atomicity ───────────────────────────────────
    section("guest keys — mint, redeem, one dive one ticker")
    key_id, raw_key, gexp = store.create_guest_key("pg-harness")
    looked_up = store.guest_key_for(raw_key)
    check("a minted key looks itself up", looked_up["id"] if looked_up else None, key_id)
    check("a fresh key is not dead", looked_up["dead"] if looked_up else "?", None)

    outcome = store.consume_guest_unit(key_id, "PLTR", "report")
    check("first claim of a stage succeeds", outcome, "ok")
    outcome2 = store.consume_guest_unit(key_id, "PLTR", "report")
    check("re-claiming the SAME stage is refused", outcome2, "used")
    outcome3 = store.consume_guest_unit(key_id, "AAPL", "context")
    check("a second ticker on the same key is refused (one dive, one ticker)",
          outcome3, "other_ticker")

    section("guest budget — concurrent claims of one stage race safely")
    key_id2, raw2, _ = store.create_guest_key("pg-race")
    results = []
    lock = threading.Lock()

    def _claim():
        r = store.consume_guest_unit(key_id2, "MSFT", "policy")
        with lock:
            results.append(r)

    threads = [threading.Thread(target=_claim) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("exactly one of 8 concurrent claims wins", results.count("ok"), 1)
    check("the other 7 are refused as already used", results.count("used"), 7)
    usage = store.guest_usage(key_id2)
    check("guest_usage reflects exactly one consumed stage", usage["modules_used"], 1)

    revoked = store.revoke_guest_key(key_id2)
    check("revoking a live key succeeds", revoked, True)
    check("a revoked key's claim is refused",
          store.consume_guest_unit(key_id2, "MSFT", "patterns"), "revoked")

    # ── Research history — retention cap + NULL-safe scoping ───────────
    section("research history — retention cap and (tier, guest_key_id) scoping")
    for i in range(store.RESEARCH_HISTORY_LIMIT + 5):
        store.save_research_run("NVDA", "synthesis", "owner", None, {"i": i})
    owner_runs = store.list_research_runs("NVDA", "owner", None, limit=100)
    check("owner history is capped at RESEARCH_HISTORY_LIMIT",
          len(owner_runs), store.RESEARCH_HISTORY_LIMIT)
    check("the newest run survives the prune",
          owner_runs[0]["payload"]["i"], store.RESEARCH_HISTORY_LIMIT + 4)

    store.save_research_run("NVDA", "synthesis", "guest", key_id, {"i": "guest-run"})
    check("a guest's saved run does not appear in the owner's history "
          "(guest_key_id IS NOT DISTINCT FROM NULL correctly excludes it)",
          any(r["payload"].get("i") == "guest-run" for r in
              store.list_research_runs("NVDA", "owner", None, limit=100)),
          False)
    guest_runs = store.list_research_runs("NVDA", "guest", key_id, limit=100)
    check("...but it appears in that guest's own scoped history",
          any(r["payload"].get("i") == "guest-run" for r in guest_runs), True)

    section("saved runs — a guest or preview key keeps at most 100 in total")

    def saved(tier, key):
        return [r["ticker"] for r in store._rows(
            "SELECT ticker FROM research_runs WHERE tier = %s "
            "AND guest_key_id IS NOT DISTINCT FROM %s ORDER BY id", (tier, key))]

    many_id, _, _ = store.create_guest_key("pg-many")
    for i in range(105):
        store.save_research_run(f"T{i}", "model_court", "guest", many_id, {})
    kept = saved("guest", many_id)
    check("the total is capped across tickers", len(kept), 100)
    check("...keeping the newest", (kept[:1], kept[-1:]), (["T5"], ["T104"]))
    before_owner = len(saved("owner", None))
    for i in range(105):
        store.save_research_run(f"OW{i}", "synthesis", "owner", None, {})
    check("the owner has no total limit", len(saved("owner", None)) - before_owner, 105)

    section("preview runs — two server copies share one allowance")
    import importlib.util
    spec = importlib.util.spec_from_file_location("store_second", store.__file__)
    second = importlib.util.module_from_spec(spec)     # own lock, own connection
    spec.loader.exec_module(second)
    second._connect()
    wrong, raised = [], []
    for n in range(20):
        hid = store.find_or_create_derived_key(f"hr_race_{n}")["id"]
        for t in "ABCD":
            store.consume_run_unit(hid, t, "court", "court")
        gate = threading.Barrier(2)

        def _race(copy, ticker):
            try:
                gate.wait(timeout=10)
                copy.consume_run_unit(hid, ticker, "court", "court")
            except Exception as exc:  # noqa: BLE001 — a thread would only print it
                raised.append(type(exc).__name__)

        pair = [threading.Thread(target=_race, args=a) for a in ((store, "E"), (second, "F"))]
        for t in pair:
            t.start()
        for t in pair:
            t.join()
        used = store.hr_usage(hid)["runs_used"]
        if used != 5:
            wrong.append(used)
    check("neither copy fails in 20 races", raised, [])
    check("the fifth run is claimed exactly once in each", wrong, [])
    second._reset_conn()

    section("preview key — reset makes a revoked key usable again")
    hid = store.find_or_create_derived_key("hr_revoked")["id"]
    store.revoke_all_guest_access()
    check("CONTROL: revoked", store.hr_usage(hid)["revoked"], True)
    check("reset succeeds", store.reset_hr_budget(hid), True)
    check("...and lifts the revocation", store.hr_usage(hid)["revoked"], False)
    gid, graw, _ = store.create_guest_key("pg-dead")
    store.revoke_guest_key(gid)
    check("reset refuses a guest key", store.reset_hr_budget(gid), False)
    check("...which stays revoked", store.guest_key_for(graw)["dead"], "revoked")

    section("access requests — the form and Google queues are counted separately")

    def ask(who, via):
        return store.create_access_request(f"{who}@q.example", f"{who}@q.example", "", via=via)[0]

    real_limits = store._MAX_PENDING, store._MAX_REQUESTS
    try:
        for limit, name in (("_MAX_PENDING", "waiting"), ("_MAX_REQUESTS", "total")):
            for full, free in (("form", "google"), ("google", "form")):
                store._exec("DELETE FROM access_requests")
                store._MAX_PENDING, store._MAX_REQUESTS = real_limits
                setattr(store, limit, 2)
                got = [ask(f"{full}{i}", full) for i in range(3)]
                check(f"the {full} queue closes at its {name} limit", got, ["ok", "ok", "closed"])
                check(f"...and the {free} queue stays open", ask(f"{free}0", free), "ok")
    finally:
        store._MAX_PENDING, store._MAX_REQUESTS = real_limits
        store._exec("DELETE FROM access_requests")

    # ── Access requests — anti-enumeration ──────────────────────────────
    section("a database that goes to sleep by itself — the next visitor sees no error")
    store.upsert_position("SLEEP", {"shares": 1, "avg_cost": 2})
    dead = store._conn
    with psycopg2.connect(_DB_URL) as other, other.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(%s)", (dead.get_backend_pid(),))
    other.close()
    store._last_ok = time.monotonic() - 3600     # as if nobody came for an hour
    try:
        seen = "SLEEP" in store.positions()
    except psycopg2.Error as exc:
        seen = type(exc).__name__
    check("the first read after the sleep works", seen, True)
    check("...on a new connection", store._conn is not dead, True)

    real_connect, attempts = psycopg2.connect, []

    def flaky(failures):
        def connect(*args, **kwargs):
            attempts.append(kwargs)
            if len(attempts) <= failures:
                raise psycopg2.OperationalError("couldn't connect to compute node")
            return real_connect(*args, **kwargs)
        return connect

    def read_with(failures):
        attempts.clear()
        store._reset_conn()
        psycopg2.connect = flaky(failures)
        try:
            return "SLEEP" in store.positions()
        except psycopg2.OperationalError as exc:
            return type(exc).__name__
        finally:
            psycopg2.connect = real_connect

    check("one failed connection attempt is tried again", read_with(1), True)
    check("...and that is the second attempt", len(attempts), 2)
    check("two failures in a row are reported", read_with(2), "OperationalError")
    check("...after two attempts, not an endless loop", len(attempts), 2)
    check("the store works again afterwards", read_with(0), True)
    limits = store._conn.get_dsn_parameters()
    check("connecting gives up after a few seconds",
          0 < int(limits.get("connect_timeout") or 0) <= 10, True)
    check("a silent network is given up on after a few seconds",
          0 < int(limits.get("tcp_user_timeout") or 0) <= 10_000, True)

    store._reset_conn()
    store.DATABASE_URL = "'postgresql://me:SECRET@host/db?sslmode=require'"
    try:
        store.positions()
        said = "no error"
    except Exception as exc:  # noqa: BLE001
        said = str(exc)
    store.DATABASE_URL = _DB_URL
    check("a mistyped address names the setting and hides the password",
          ("DATABASE_URL" in said, "SECRET" in said), (True, False))

    section("access requests — new vs resubmission vs decided-is-inert")
    outcome, is_new = store.create_access_request("a@example.com", "a@example.com", "hi")
    check("a fresh address is new", (outcome, is_new), ("ok", True))
    outcome, is_new = store.create_access_request("a@example.com", "a@example.com", "hi again")
    check("a resubmission of a pending address is not new", (outcome, is_new), ("ok", False))

    req = store.list_access_requests("pending")[0]
    store.decide_access_request(req["id"], "denied")
    outcome, is_new = store.create_access_request("a@example.com", "a@example.com", "please?")
    check("resubmitting a DENIED address changes nothing and is not new",
          (outcome, is_new), ("ok", False))
    check("...and the row is still denied, not reopened by the resubmission",
          store.get_access_request(req["id"])["status"], "denied")

    reopened = store.reopen_access_request(req["id"])
    check("the operator can explicitly reopen a denied request", reopened, True)
    check("...which puts it back in pending",
          store.get_access_request(req["id"])["status"], "pending")

    section("access requests — deleting")
    check("a request is deleted", store.delete_access_request(req["id"]), True)
    check("...and is gone", store.get_access_request(req["id"]), None)
    check("an unknown id says there was none", store.delete_access_request(req["id"]), False)
    check("so does an id no database can hold", store.delete_access_request(2 ** 70), False)
    check("the same address can ask again",
          store.create_access_request("a@example.com", "a@example.com", ""), ("ok", True))

    section("access requests — deleting one takes the email off the keys made for it")
    store.create_access_request("Named.Person@example.com", "named.person@example.com", "hello")
    req_id = next(r["id"] for r in store.list_access_requests()
                  if r["email_norm"] == "named.person@example.com")
    made = [store.create_guest_key("Named.Person@example.com") for _ in range(2)]
    other_id = store.create_guest_key("other.person@example.com")[0]
    token, _ = store.create_session("guest", made[0][0], expires_at=made[0][2])
    store.consume_guest_unit(made[0][0], "AAPL", "report")

    def listed():
        return {k["id"]: k for k in store.list_guest_keys()}

    def holding(email):
        """Every table with this address anywhere in it."""
        tables = [r["table_name"] for r in store._rows(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")]
        return sorted(t for t in tables if store._rows(
            f"SELECT 1 FROM {t} AS row_ WHERE LOWER(row_::text) LIKE %s LIMIT 1", (f"%{email}%",)))

    before = listed()
    ours = [key[0] for key in made]
    check("until then both keys show it (control)",
          ([before[i]["label"] for i in ours], holding("named.person@example.com")),
          (["Named.Person@example.com"] * 2, ["access_requests", "guest_keys"]))
    store._exec("CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'refused'; END $$")
    store._exec("CREATE TRIGGER refuse BEFORE DELETE ON access_requests FOR EACH ROW EXECUTE FUNCTION refuse()")
    try:
        store.delete_access_request(req_id)
        refused = False
    except psycopg2.Error:
        refused = True
    finally:
        store._exec("DROP FUNCTION refuse() CASCADE")
    check("a request that could not be deleted leaves its keys as they were",
          (refused, store.get_access_request(req_id) is not None, listed()), (True, True, before))
    check("the request is deleted", store.delete_access_request(req_id), True)
    after = listed()
    check("the key list shows a neutral text instead", [after[i]["label"] for i in ours],
          ["someone (request removed)"] * 2)
    check("...and the address is in no table any more", holding("named.person@example.com"), [])
    check("nothing else about any key changed",
          after, {i: {**k, "label": after[i]["label"] if i in ours else k["label"]} for i, k in before.items()})
    check("another person's key keeps its name", after[other_id]["label"], "other.person@example.com")
    check("the key in use still works, with its limits",
          (store.session_info(token) is not None, store.consume_guest_unit(ours[0], "AAPL", "report"),
           store.consume_guest_unit(ours[0], "MSFT", "context")), (True, "used", "other_ticker"))
    check("...and the unused one is still alive", store.guest_key_for(made[1][1])["dead"], None)
    real_pending = store._MAX_PENDING
    try:
        store._exec("DELETE FROM access_requests")
        store._MAX_PENDING = 1
        store.create_access_request("one@q.example", "one@q.example", "")
        full = store.create_access_request("two@q.example", "two@q.example", "")[0]
        store.delete_access_request(store.list_access_requests()[0]["id"])
        freed = store.create_access_request("two@q.example", "two@q.example", "")[0]
        check("deleting a waiting request frees its place in the queue", (full, freed), ("closed", "ok"))
    finally:
        store._MAX_PENDING = real_pending
        store._exec("DELETE FROM access_requests")


try:
    main()
finally:
    # Leave the scratch schema in place for inspection on failure; drop it
    # on a clean pass so repeated local runs start from the same state.
    if not FAIL:
        try:
            conn = store._connect()
            with conn.cursor() as cur:
                cur.execute(
                    "DROP TABLE IF EXISTS research_runs, guest_key_uses, key_run_units, guest_keys, "
                    "sessions, access_requests, watchlist, positions, profile, "
                    "outlook, meta CASCADE"
                )
            conn.commit()
        except Exception:
            pass

for n, got, want in PASS:
    print(f"  PASS  {n}")
for n, got, want in FAIL:
    print(f"  FAIL  {n}\n          got={got!r} want={want!r}")
print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
