#!/usr/bin/env python
"""
verify_copy_database.py — copy_database.py moves everything, or nothing.

Spends nothing. Needs a real Postgres it may create two scratch databases on,
exactly like verify_postgres_store.py: set DATABASE_URL, or have one on
localhost:5432. With neither it prints SKIPPED.

What this guards:
  - every row arrives, including text that looks like COPY's own markup, and
    people stay signed in
  - new ids carry on where the old ones stopped, so a new guest key can never
    take the number of a deleted one
  - a database from before customer accounts can be copied too
  - a new database that already holds something is refused, never written over
  - a table that is not ARGUS's, or a copy that differs from the original,
    leaves nothing behind
  - the old database is not changed, and no address or password is printed

Run:  python scripts/verify_copy_database.py
Exit: 0 all passed (or skipped), 1 any failed
"""
import os
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name, got, want):
    (PASS if got == want else FAIL).append((name, got, want))


SERVER = os.getenv("DATABASE_URL") or "postgresql://postgres:test@localhost:5432/postgres"
_at = urlparse(SERVER)
try:
    socket.create_connection((_at.hostname or "localhost", _at.port or 5432), timeout=2).close()
except OSError:
    print("SKIPPED — no Postgres reachable (set DATABASE_URL).")
    sys.exit(0)

os.environ.pop("DB_AUTOSLEEP", None)
os.environ["DATABASE_URL"] = SERVER

import psycopg2  # noqa: E402

import accounts  # noqa: E402
import store_postgres as store  # noqa: E402

sys.modules["store"] = store        # what api.py does when DATABASE_URL is set

OLD_DB, NEW_DB = "argus_verify_copy_old", "argus_verify_copy_new"
OLD, NEW = (_at._replace(path=f"/{name}").geturl() for name in (OLD_DB, NEW_DB))


def sql(url, *statements):
    """Run statements, return the last one's rows."""
    conn = psycopg2.connect(url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for s in statements:
                cur.execute(s)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


def drop(*names):
    store._reset_conn()
    for name in names:
        sql(SERVER, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def fresh(*names):
    drop(*names)
    for name in names:
        sql(SERVER, f"CREATE DATABASE {name}")


def use(url):
    """Point the store at a database."""
    store._reset_conn()
    store.DATABASE_URL, store._seed_done = url, False


def copy(**env):
    run = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "copy_database.py")],
        env={**os.environ, "OLD_DATABASE_URL": OLD, "NEW_DATABASE_URL": NEW, **env},
        capture_output=True, text=True, timeout=60)
    return run.returncode, run.stdout + run.stderr


def tables(url):
    return [t for (t,) in sql(url, "SELECT table_name FROM information_schema.tables "
                                   "WHERE table_schema = 'public' ORDER BY 1")]


def contents(url):
    return {t: sorted(map(repr, sql(url, f'SELECT * FROM "{t}"'))) for t in tables(url)}


AWKWARD = "tab\there, new\nline, \\N, \\., back\\slash, \"quotes\", ' , ₹ 日本 \u2028 end"


def fill():
    """A book, keys, history and one customer, made by the app's own code."""
    use(OLD)
    store.upsert_position("AAPL", {"shares": 0.1 + 0.2, "avg_cost": 1e-7, "thesis": AWKWARD})
    store.upsert_position("MSFT", {"shares": 3})               # the rest stays NULL
    store.add_watch("NVDA", note=AWKWARD)
    store.save_profile({"name": "Owner"})
    for label in ("first", "second", "deleted"):
        last_key, _, _ = store.create_guest_key(label)
    sql(OLD, f"DELETE FROM guest_keys WHERE id = {last_key}")
    store.save_research_run("AAPL", "full", "owner", None, {"report": AWKWARD})
    store.create_access_request("one@example.com", "one@example.com", "hello")
    owner, _ = store.create_session()
    outcome, user_id = accounts.admit("sub-1", "two@example.com", "Two", open_to_all=True)
    assert outcome == "ok"
    customer, _ = accounts.create_session(user_id)
    accounts.UserBook(user_id).upsert_position("TSLA", {"shares": 5})
    store._reset_conn()
    return last_key, owner, user_id, customer


def main():
    fresh(OLD_DB, NEW_DB)
    last_key, owner, user_id, customer = fill()
    before = contents(OLD)

    code, out = copy()
    check("the copy succeeds", (code, out if code else ""), (0, ""))
    check("every table holds exactly the same rows", contents(NEW), before)
    check("...and there was something in them", sum(map(len, before.values())) > 10, True)
    check("the old database is unchanged", contents(OLD), before)
    check("no address or password is printed", _at.netloc in out or "postgresql://" in out, False)

    use(NEW)
    check("awkward text survives", store.positions()["AAPL"]["thesis"], AWKWARD)
    check("numbers survive to the last digit", store.positions()["AAPL"]["shares"], 0.1 + 0.2)
    check("the owner is still signed in", (store.session_info(owner) or {}).get("tier"), "owner")
    check("the customer is still signed in",
          (accounts.session_user(customer) or {}).get("id"), user_id)
    check("a new guest key does not take a deleted one's number",
          store.create_guest_key("next")[0], last_key + 1)
    store._reset_conn()

    after = contents(NEW)
    code, out = copy()
    check("a second copy is refused", (code, "not empty" in out), (1, True))
    check("...and changes nothing", contents(NEW), after)

    # A database made before customer accounts existed.
    fresh(NEW_DB)
    sql(OLD, "DROP TABLE user_sessions, user_positions, user_watchlist, user_profiles, "
             "user_research_runs, users", "ALTER TABLE access_requests DROP COLUMN via")
    code, out = copy()
    check("an older database can be copied", (code, out if code else ""), (0, ""))
    check("...its requests get the new column's default",
          sql(NEW, "SELECT email, via FROM access_requests"), [("one@example.com", "form")])
    check("...and the new tables exist", "users" in tables(NEW), True)

    # A copy that does not match what was read.
    fresh(NEW_DB)
    use(NEW)
    store.bootstrap()
    store._reset_conn()
    sql(NEW, "DELETE FROM positions", "DELETE FROM watchlist", "DELETE FROM meta",
        "CREATE FUNCTION spoil() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN NEW.shares := 999; RETURN NEW; END $$",
        "CREATE TRIGGER spoil BEFORE INSERT ON positions FOR EACH ROW EXECUTE FUNCTION spoil()")
    code, out = copy()
    check("a copy that differs is refused, by name", (code, "positions" in out), (1, True))
    check("...and nothing of it stays", sum(map(len, contents(NEW).values())), 0)

    # Something in the old database that ARGUS does not know.
    fresh(NEW_DB)
    sql(OLD, "CREATE TABLE somebody_elses (x int)")
    code, out = copy()
    check("an unknown table stops the copy, by name",
          (code, "does not know: somebody_elses" in out), (1, True))
    check("...and the new database is left as it was", tables(NEW), [])

    fresh(OLD_DB)
    code, out = copy()
    check("an empty old database is refused", (code, "OLD_DATABASE_URL" in out), (1, True))
    check("...and the new database is left as it was", tables(NEW), [])
    code, out = copy(NEW_DATABASE_URL="")
    check("a missing address is named", (code, "NEW_DATABASE_URL" in out), (1, True))
    code, out = copy(NEW_DATABASE_URL="'postgresql://me:SECRET@host/db?sslmode=require'")
    check("a mistyped address is named, and its password is not shown",
          (code, "NEW_DATABASE_URL" in out, "SECRET" in out), (1, True, False))
    code, out = copy(OLD_DATABASE_URL=_at._replace(path="/argus_verify_no_such").geturl())
    check("an unreachable old database is named, without a traceback",
          (code, "OLD_DATABASE_URL" in out, "Traceback" in out), (1, True, False))


try:
    main()
finally:
    drop(OLD_DB, NEW_DB)

for n, got, want in PASS:
    print(f"  PASS  {n}")
for n, got, want in FAIL:
    print(f"  FAIL  {n}\n          got={got!r}\n          want={want!r}")
print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
