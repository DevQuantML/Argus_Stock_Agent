#!/usr/bin/env python
"""
verify_backup.py — ops/backup/argus-backup.sh stores a backup that restores, or
says that it did not.

Spends nothing. Needs a real Postgres it may create scratch databases on, like
verify_postgres_store.py: set DATABASE_URL, or have one on localhost:5432. Also
needs bash, curl, gpg and the Postgres 16 tools on this machine. With anything
missing it prints SKIPPED and says what.

What this guards:
  - every row comes back, and nobody is still signed in
  - a file that cannot be restored is never stored, and never reported as good
  - a restore never writes into a database that already holds something
  - every failure exits non-zero and sends one /fail signal
  - the unencrypted copy, and the throwaway server, are gone after every run
  - no address, password, passphrase or customer's data is ever printed

Run:  python scripts/verify_backup.py
Exit: 0 all passed (or skipped), 1 any failed
"""
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SCRIPT = str(ROOT / "ops" / "backup" / "argus-backup.sh")

PASS, FAIL = [], []


def check(name, got, want):
    (PASS if got == want else FAIL).append((name, got, want))


def skip(why):
    print(f"SKIPPED — {why}.")
    sys.exit(0)


SERVER = os.getenv("DATABASE_URL") or "postgresql://postgres:test@localhost:5432/postgres"
_at = urlparse(SERVER)
try:
    socket.create_connection((_at.hostname or "localhost", _at.port or 5432), timeout=2).close()
except OSError:
    skip("no Postgres reachable (set DATABASE_URL)")

# Where Debian and Ubuntu keep the Postgres tools; the script looks there too.
_PATH = "/usr/lib/postgresql/16/bin" + os.pathsep + os.environ["PATH"]
for _tool in ("bash", "curl", "gpg", "ps", "initdb", "pg_ctl", "pg_dump", "pg_restore", "psql"):
    if not shutil.which(_tool, path=_PATH):
        skip(f"{_tool} is not on this machine")
_version = subprocess.run([shutil.which("pg_dump", path=_PATH), "--version"],
                          capture_output=True, text=True).stdout
if not re.search(r"\) 16\.", _version):
    skip(f"this needs the Postgres 16 tools, and here is {_version.strip()}")

for _name in ("PERPLEXITY_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "TELEGRAM_BOT_TOKEN",
              "TELEGRAM_CHAT_ID", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"):
    os.environ[_name] = ""          # present but empty: dotenv will not refill it
os.environ.pop("DB_AUTOSLEEP", None)
os.environ["DATABASE_URL"] = SERVER

import psycopg2  # noqa: E402

import accounts  # noqa: E402
import store_postgres as store  # noqa: E402

sys.modules["store"] = store        # what api.py does when DATABASE_URL is set

# PLANTED marks everything that must never be printed.
PASSPHRASE = "correct PLANTED-PASSPHRASE $HOME `id` \"battery\" 'staple' \\ é"
EMAIL = "asha-PLANTED@example.com"
AWKWARD = "PLANTED tab\there, new\nline, \\N, \\., back\\slash, \"quotes\", ' , ₹ 日本 \u2028 end"

FROM_DB, TO_DB, EMPTY_DB = "bk_verify_from", "bk_verify_to", "bk_verify_empty"
FROM, TO, EMPTY = (
    _at._replace(path=f"/{name}", query="&".join(filter(None, [_at.query, "application_name=PLANTED"]))).geturl()
    for name in (FROM_DB, TO_DB, EMPTY_DB))
NOWHERE = "postgresql://someone:PLANTED-PASSWORD@localhost:1/nothing"

BOX = Path(tempfile.mkdtemp(prefix="verify-backup-"))
BOX.chmod(0o711)                    # run as root, the throwaway server is another user
TMP, STORED, BLANK = BOX / "tmp", BOX / "stored", BOX / "blank"
for _folder in (TMP, STORED, BLANK):
    _folder.mkdir()
TMP.chmod(0o711)

SIGNALS, OUTPUTS, LEFT_BEHIND, STILL_RUNNING = [], [], [], []


class Listener(BaseHTTPRequestHandler):
    """Stands in for the Healthchecks address."""

    def do_GET(self):
        SIGNALS.append(self.path)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_):
        pass


LISTENER = ThreadingHTTPServer(("127.0.0.1", 0), Listener)
threading.Thread(target=LISTENER.serve_forever, daemon=True).start()
PING = f"http://127.0.0.1:{LISTENER.server_port}/ping"


def script(*args, override="", **env):
    """Run the script; return (exit code, output). `override` is shell code that
    replaces a tool, to break one step on purpose."""
    command = ["bash", SCRIPT, *args]
    if override:
        command = ["bash", "-c", f'source "$1"; shift\n{override}\nmain "$@"', "verify", SCRIPT, *args]
    run = subprocess.run(
        command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        env={"PATH": os.environ["PATH"], "TZ": "Asia/Kolkata", "TMPDIR": str(TMP),
             "DATABASE_URL": FROM, "TARGET_DATABASE_URL": TO, "BACKUP_PASSPHRASE": PASSPHRASE,
             "BACKUP_DIR": str(BLANK), "HEALTHCHECK_URL": PING, **env})
    out = run.stdout + run.stderr
    OUTPUTS.append(out)
    LEFT_BEHIND.extend(p.name for p in TMP.iterdir())
    processes = subprocess.run(["ps", "-ewwo", "args"], capture_output=True, text=True).stdout
    STILL_RUNNING.extend(line for line in processes.splitlines() if str(TMP) in line)
    return run.returncode, out


def signals():
    """The signals since the last time this was asked."""
    seen = SIGNALS[:]
    SIGNALS.clear()
    return seen


def printed_counts(out):
    return {t: int(n) for t, n in re.findall(r"^ +(\w+) +(\d+) rows?$", out, re.M)}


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


def contents(url):
    names = [t for (t,) in sql(url, "SELECT table_name FROM information_schema.tables "
                                    "WHERE table_schema = 'public' ORDER BY 1")]
    return {t: sorted(map(repr, sql(url, f'SELECT * FROM "{t}"'))) for t in names}


def fill():
    """A book, keys, history and two customers, made by the app's own code."""
    use(FROM)
    store.upsert_position("AAPL", {"shares": 0.1 + 0.2, "avg_cost": 1e-7, "thesis": AWKWARD})
    store.upsert_position("MSFT", {"shares": 3})               # the rest stays NULL
    store.add_watch("NVDA", note=AWKWARD)
    store.save_profile({"name": "Owner PLANTED"})
    for label in ("first", "second", "deleted"):
        last_key, _, _ = store.create_guest_key(label)
    sql(FROM, f"DELETE FROM guest_keys WHERE id = {last_key}")
    store.save_research_run("AAPL", "full", "owner", None, {"report": AWKWARD})
    store.create_access_request("one@example.com", "one@example.com", AWKWARD)
    owner, _ = store.create_session()
    for sub, email in (("sub-1", EMAIL), ("sub-2", "two@example.com")):
        outcome, user_id = accounts.admit(sub, email, "Asha PLANTED", open_to_all=True)
        assert outcome == "ok"
        customer, _ = accounts.create_session(user_id)
        book = accounts.UserBook(user_id)
        book.upsert_position("TSLA", {"shares": 5, "thesis": AWKWARD})
        book.save_run("TSLA", "full", {"report": AWKWARD})
    store._reset_conn()
    return last_key, owner, user_id, customer


def main():
    fresh(FROM_DB, TO_DB, EMPTY_DB)
    last_key, owner, user_id, customer = fill()
    before = contents(FROM)
    counts = {table: len(rows) for table, rows in before.items()}

    # ── A good night ──
    started = datetime.now(timezone.utc).replace(microsecond=0)
    code, out = script("backup", BACKUP_DIR=str(STORED))
    check("the backup succeeds", (code, out if code else ""), (0, ""))
    check("...and sends one success signal", signals(), ["/ping"])
    check("...and lists what came back from its own file", printed_counts(out), counts)
    names = [p.name for p in STORED.iterdir()]
    check("exactly one file is stored", len(names), 1)
    if not names:
        return
    good = STORED / names[0]
    stamp = re.fullmatch(r"argus-(\d{4}-\d\d-\d\dT\d{6})Z\.dump\.gpg", good.name)
    check("...named by date", bool(stamp), True)
    made = datetime.strptime(stamp[1], "%Y-%m-%dT%H%M%S").replace(tzinfo=timezone.utc)
    check("...in UTC", timedelta(0) <= made - started < timedelta(minutes=2), True)
    check("...and named in the output, with its size",
          f"{good.name} ({good.stat().st_size} bytes)" in out, True)
    blob = good.read_bytes()
    check("...with nothing readable in it", (EMAIL.encode() in blob, b"PGDMP" in blob), (False, False))
    check("the live database is not changed", contents(FROM), before)

    code, _ = script("backup", BACKUP_DIR=str(STORED), HEALTHCHECK_URL="")
    check("the signal address is optional", (code, signals(), len(list(STORED.iterdir()))), (0, [], 2))

    # ── Rehearsing a file ──
    code, out = script("rehearse", str(good))
    check("a rehearsal prints the true number of rows", (code, printed_counts(out)), (0, counts))
    check("...and says that the file restores", "opens and restores" in out, True)
    code, out = script("rehearse", str(good), BACKUP_PASSPHRASE=PASSPHRASE + "\r\n")
    check("a line ending pasted after the passphrase does not matter", code, 0)
    plain = subprocess.run([shutil.which("pg_dump", path=_PATH), "--format=custom", FROM], capture_output=True).stdout
    never_encrypted = subprocess.run(["gpg", "--homedir", str(BOX), "--batch", "--store"],
                                     input=plain, capture_output=True).stdout
    middle = len(blob) // 2
    for name, damaged in {
        "a good dump that was never encrypted": never_encrypted,
        "a file cut in half": blob[:middle],
        "a file without its last byte": blob[:-1],
        "a file with one changed byte": blob[:middle] + bytes([blob[middle] ^ 1]) + blob[middle + 1:],
        "a file with its last byte changed": blob[:-1] + bytes([blob[-1] ^ 1]),
        "an empty file": b"",
    }.items():
        (BOX / "damaged").write_bytes(damaged)
        code, out = script("rehearse", str(BOX / "damaged"))
        check(f"{name} is refused", (code, printed_counts(out), "restores" in out), (1, {}, False))
    code, out = script("rehearse", str(good), BACKUP_PASSPHRASE="wrong")
    check("a wrong passphrase is refused, by name", (code, "passphrase" in out), (1, True))
    check("a file that is not there is refused", script("rehearse", str(BOX / "none"))[0], 1)
    check("an address pasted in place of the file is refused", script("restore", NOWHERE)[0], 1)
    check("a rehearsal sends no signal", signals(), [])

    # ── Restoring ──
    code, _ = script("restore", str(BOX / "damaged"))
    check("a damaged file restores nothing", (code, contents(TO)), (1, {}))
    code, out = script("restore", str(good))
    check("a restore into an empty database succeeds", (code, out if code else ""), (0, ""))
    restored = {**before, "sessions": [], "user_sessions": []}
    check("...every table is the same, and nobody is signed in", contents(TO), restored)
    check("...and it was not a test of nothing",
          (counts["sessions"], counts["user_sessions"], counts["users"]), (1, 2, 2))
    check("...and prints the number of rows", printed_counts(out),
          {table: len(rows) for table, rows in restored.items()})
    check("...and says what is left to do by hand",
          [word in out for word in ("deleted their account", "suspen", "revoke", "DATABASE_URL")], [True] * 4)

    use(TO)
    check("ARGUS reads the owner's book from it", store.positions().get("AAPL", {}).get("thesis"), AWKWARD)
    check("ARGUS reads a customer's book from it",
          accounts.UserBook(user_id).positions().get("TSLA", {}).get("thesis"), AWKWARD)
    check("an old sign-in no longer works",
          (store.session_info(owner), accounts.session_user(customer)), (None, None))
    check("a new guest key does not take a deleted one's number",
          store.create_guest_key("next")[0], last_key + 1)
    store._reset_conn()

    after = contents(TO)
    code, out = script("restore", str(good))
    check("a second restore is refused", (code, "not empty" in out), (1, True))
    check("...and changes nothing", contents(TO), after)
    sql(EMPTY, "CREATE SCHEMA other", "CREATE TABLE other.somebody_elses AS SELECT 1 AS x")
    code, out = script("restore", str(good), TARGET_DATABASE_URL=EMPTY)
    check("one table of somebody else's is enough to refuse", (code, "not empty" in out), (1, True))
    check("...and it is all there is afterwards",
          (contents(EMPTY), sql(EMPTY, "SELECT x FROM other.somebody_elses")), ({}, [(1,)]))
    fresh(EMPTY_DB)
    sql(EMPTY, "CREATE SEQUENCE watchlist")          # no table, but in the way of the last one
    code, out = script("restore", str(good), TARGET_DATABASE_URL=EMPTY)
    check("a restore that fails halfway writes nothing",
          (code, "Nothing was written" in out, contents(EMPTY)), (1, True, {}))
    code, out = script("restore", str(good), TARGET_DATABASE_URL="")
    check("a missing target is named", (code, "TARGET_DATABASE_URL" in out), (1, True))
    code, out = script("restore", str(good), TARGET_DATABASE_URL=NOWHERE)
    check("an unreachable target is named", (code, "TARGET_DATABASE_URL" in out), (1, True))
    check("a restore sends no signal", signals(), [])

    # ── Bad nights: nothing stored, one /fail signal, and the reason ──
    a_file = BOX / "a-file"
    a_file.touch()
    for name, word, env in (
        ("an unreachable database", "DATABASE_URL", {"DATABASE_URL": NOWHERE}),
        ("a missing address", "DATABASE_URL", {"DATABASE_URL": ""}),
        ("an address in quotes", "DATABASE_URL", {"DATABASE_URL": f"'{FROM}'"}),
        ("a database without ARGUS in it", "users", {"DATABASE_URL": EMPTY}),
        ("a missing passphrase", "BACKUP_PASSPHRASE", {"BACKUP_PASSPHRASE": ""}),
        ("a passphrase with an empty first line", "BACKUP_PASSPHRASE", {"BACKUP_PASSPHRASE": "\nPLANTED"}),
        ("a folder that is not there", "BACKUP_DIR", {"BACKUP_DIR": str(BOX / "missing")}),
        ("a file in place of the folder", "BACKUP_DIR", {"BACKUP_DIR": str(a_file)}),
        ("a folder that cannot be written", "/proc", {"BACKUP_DIR": "/proc"}),      # not even by root
    ):
        code, out = script("backup", **env)
        check(f"{name} fails, by name", (code, word in out), (1, True))
        check(f"{name}: one /fail signal", signals(), ["/ping/fail"])
    for name, override in {
        "a file damaged while it was encrypted":
            'gpg() { command gpg "$@" || return; while (($#)); do [[ $1 == --output && $2 == *.gpg ]] '
            '&& truncate -s -20 "$2"; shift; done; true; }',
        "a file damaged on its way to the folder":
            'cp() { command cp "$@"; truncate -s -20 "${@: -1}"; }',
        "a run that is told to stop halfway":
            'pg_restore() { kill -TERM $$; command pg_restore "$@"; }',
    }.items():
        code, out = script("backup", override=override)
        check(f"{name} is not a backup", (code, signals()), (1, ["/ping/fail"]))
    check("nothing is stored by any of them", list(BLANK.iterdir()), [])
    check("...and no folder is made up", (BOX / "missing").exists(), False)
    check("a command that does not exist is refused", script("backpu")[0] != 0, True)

    # A signal address that accepts the call and never answers.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        code, _ = script("backup", HEALTHCHECK_URL=f"http://127.0.0.1:{silent.getsockname()[1]}/ping")
    check("a signal that cannot be sent does not fail the backup",
          (code, len(list(BLANK.iterdir()))), (0, 1))

    # ── What reaches the tools ──
    seen = BOX / "seen"
    code, _ = script("backup", SEEN=str(seen), BACKUP_DIR=str(STORED), override=
                     'gpg() { printf "%s\\n" "$@" >>"$SEEN"; env >>"$SEEN"; command gpg "$@"; }')
    check("the passphrase is on no command line and in no tool's environment",
          (code, "--symmetric" in seen.read_text(), "PLANTED" in seen.read_text()), (0, True, False))
    pooled = "postgresql://me:a-pooler.b@ep-cool-lake-123-pooler.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"
    direct = "postgresql://me:a-pooler.b@ep-cool-lake-123.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"
    for name, url, want in (("a pooled address becomes the direct one", pooled, direct),
                            ("a direct address stays as it is", direct, direct),
                            ("...also without a user, and with a port",
                             "postgres://db-pooler.example:5432/x-pooler.y", "postgres://db.example:5432/x-pooler.y")):
        got = subprocess.run(["bash", "-c", 'source "$1"; direct_address "$2"', "verify", SCRIPT, url],
                             capture_output=True, text=True)
        check(name, got.stdout.strip(), want)
    for tool, args, env in (("pg_dump", ["backup"], {"DATABASE_URL": pooled}),
                            ("psql", ["restore", str(good)], {"TARGET_DATABASE_URL": pooled})):
        seen.write_text("")
        script(*args, SEEN=str(seen), override=f'{tool}() {{ printf "%s\\n" "$@" >>"$SEEN"; return 1; }}', **env)
        check(f"{tool} is given the direct address",
              (direct in seen.read_text(), pooled in seen.read_text()), (True, False))

    # ── After all of the above ──
    check("nothing is left in the temporary folder by any run", LEFT_BEHIND, [])
    check("...and no server or key agent is still running after one", STILL_RUNNING, [])
    check("no run prints an address, a password, the passphrase or anyone's data",
          [word for word in ("PLANTED", "@", _at.hostname, "bk_verify", "neon.tech")
           if any(word in out for out in OUTPUTS)], [])


try:
    main()
finally:
    LISTENER.shutdown()
    drop(FROM_DB, TO_DB, EMPTY_DB)
    shutil.rmtree(BOX, ignore_errors=True)

for n, got, want in PASS:
    print(f"  PASS  {n}")
for n, got, want in FAIL:
    print(f"  FAIL  {n}\n          got={got!r}\n          want={want!r}")
print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
