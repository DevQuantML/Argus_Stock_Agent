#!/usr/bin/env python
"""
verify_backup.py — ops/backup/argus-backup.sh stores a backup that restores, or
says that it did not.

Spends nothing. Needs a real Postgres it may create scratch databases on, like
verify_postgres_store.py: set DATABASE_URL, or have one on localhost:5432. Also
needs bash, curl, gpg and the Postgres 16 tools on this machine. With anything
missing it prints SKIPPED and says what. REQUIRE_BACKUP_TOOLS=1 makes that a
failure, so that CI cannot stop testing backups without anybody noticing.

What this guards:
  - every row, key and counter comes back, and nobody is still signed in
  - a file that cannot be restored is never stored, and never reported as good
  - a restore never writes into a database that already holds something
  - a good file is never overwritten or deleted by another run
  - every failure exits non-zero and sends one /fail signal, and so does a tool
    that hangs or a run that is told to stop
  - the unencrypted copy, and the throwaway server, are gone after every run
  - no address, password, passphrase or customer's data is ever printed
  - the SQL in docs/BACKUPS.md and docs/ACCOUNTS.md removes who left, and nobody else

Run:  python scripts/verify_backup.py
Exit: 0 all passed (or skipped), 1 any failed (or skipped with REQUIRE_BACKUP_TOOLS=1)
"""
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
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
    if os.getenv("REQUIRE_BACKUP_TOOLS") == "1":
        print(f"FAILED — nothing was tested: {why}.")
        sys.exit(1)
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
MOVED = "asha-moved-PLANTED@example.com"
AWKWARD = "PLANTED tab\there, new\nline, \\N, \\., back\\slash, \"quotes\", ' , ₹ 日本 \u2028 end"

DATABASES = ("bk_verify_from", "bk_verify_to", "bk_verify_empty", "bk_verify_older")
FROM, TO, EMPTY, OLDER = (
    _at._replace(path=f"/{name}", query="&".join(filter(None, [_at.query, "application_name=PLANTED"]))).geturl()
    for name in DATABASES)
NOWHERE = "postgresql://someone:PLANTED-PASSWORD@localhost:1/nothing"

BOX = Path(tempfile.mkdtemp(prefix="verify-backup-"))
BOX.chmod(0o711)                    # run as root, the throwaway server is another user
TMP, STORED, BLANK, TWICE = BOX / "tmp", BOX / "stored", BOX / "blank", BOX / "twice"
for _folder in (TMP, STORED, BLANK, TWICE):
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


def script(*args, tools=None, override="", **env):
    """Run the script; return (exit code, output).

    `tools` replaces tools by shell code, to break one step on purpose. In that
    code `real` is the tool itself and $SCRIPT the process id of the script.
    `override` is shell code that runs after the script has defined its functions.
    """
    if tools:
        folder = Path(tempfile.mkdtemp(dir=BOX))
        folder.chmod(0o755)
        for name, code in tools.items():
            (folder / name).write_text(
                f'#!/bin/bash\nreal() {{ {shutil.which(name, path=_PATH)} "$@"; }}\n{code}\n')
            (folder / name).chmod(0o755)
        override = f'export PATH="{folder}:$PATH" SCRIPT=$$\n{override}'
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


def own_folder():
    """A new folder for a backup that should succeed. Names go down to the second, and the
    script refuses a name that is taken, so two quick runs cannot share a folder."""
    return tempfile.mkdtemp(dir=BOX)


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


def structure(url):
    """Indexes, constraints and counters: what a copy can lose without losing a row."""
    return [sql(url, query) for query in (
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1",
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
        "SELECT sequencename, start_value, increment_by, last_value FROM pg_sequences "
        "WHERE schemaname = 'public' ORDER BY 1")]


def guide(page):
    return (ROOT / "docs" / page).read_text(encoding="utf-8")


def guide_sql(marker, page="BACKUPS.md"):
    """The SQL box in a guide that contains this, without the guide's indentation."""
    boxes = [textwrap.dedent(box) for box in re.findall(r"```sql\n(.*?)```", guide(page), re.S)]
    return next((box for box in boxes if marker in box), "SELECT NULL, NULL, NULL, NULL")


def still_running(pids):
    """Those of these processes that have not ended (one that has, has no command line)."""
    return [pid for pid in pids.split() if (p := Path("/proc", pid, "cmdline")).exists() and p.read_bytes()]


def fill():
    """A book, keys, history and three customers, made by the app's own code."""
    use(FROM)
    store.upsert_position("AAPL", {"shares": 0.1 + 0.2, "avg_cost": 1e-7, "thesis": AWKWARD})
    store.upsert_position("MSFT", {"shares": 3})               # the rest stays NULL
    store.add_watch("NVDA", note=AWKWARD)
    store.save_profile({"name": "Owner PLANTED"})
    # Three had a guest key before they had an account. EMAIL has since moved to MOVED.
    for label in (EMAIL, EMAIL.upper(), MOVED.title(), "Three@Example.com", "two@example.com",
                  "first", "second", "deleted"):
        last_key, _, _ = store.create_guest_key(label)
    sql(FROM, f"DELETE FROM guest_keys WHERE id = {last_key}")
    store.save_research_run("AAPL", "full", "owner", None, {"report": AWKWARD})
    for email in ("one@example.com", EMAIL, MOVED, "Three@Example.com", "two@example.com"):
        store.create_access_request(email, email.lower(), AWKWARD)
    owner, _ = store.create_session()
    for sub, email in (("sub-1", EMAIL), ("sub-3", "three@example.com"), ("sub-2", "two@example.com")):
        outcome, user_id = accounts.admit(sub, email, "Asha PLANTED", open_to_all=True)
        assert outcome == "ok"
        customer, _ = accounts.create_session(user_id)
        book = accounts.UserBook(user_id)
        book.upsert_position("TSLA", {"shares": 5, "thesis": AWKWARD})
        book.save_run("TSLA", "full", {"report": AWKWARD})
    accounts.admit("sub-1", MOVED, "Asha PLANTED")
    store._reset_conn()
    return last_key, owner, user_id, customer


def main():
    fresh(*DATABASES)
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

    unwatched = own_folder()
    code, _ = script("backup", BACKUP_DIR=unwatched, HEALTHCHECK_URL="")
    check("the signal address is optional", (code, signals(), len(os.listdir(unwatched))), (0, [], 1))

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
    check("...with every index, constraint and counter", structure(TO), structure(FROM))
    check("...and it was not a test of nothing",
          (counts["sessions"], counts["user_sessions"], counts["users"], [len(x) > 2 for x in structure(FROM)]),
          (1, 3, 3, [True] * 3))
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

    # ── The guides' SQL, for what happened after the backup ──
    # In the live database one customer left, one left and came back, and one
    # stayed, was suspended, and has a new email address since the last sign-in.
    use(FROM)
    ids = {sub: accounts.admit(sub, email)[1] for sub, email in
           (("sub-1", MOVED), ("sub-2", "two-has-a-new-one@example.com"), ("sub-3", "three@example.com"))}
    for sub in ("sub-1", "sub-3"):
        accounts.delete_account(ids[sub])
    accounts.admit("sub-3", "three@example.com", open_to_all=True)
    pages = {page: guide_sql("DELETE FROM users", page) for page in ("BACKUPS.md", "ACCOUNTS.md")}
    check("both guides delete a person with the same SQL", pages["BACKUPS.md"], pages["ACCOUNTS.md"])
    note = "A customer deleted their account: "
    check("the guide starts from the note that ARGUS leaves, in the words ARGUS uses",
          [note in text for text in ((ROOT / "api.py").read_text(encoding="utf-8"), guide("BACKUPS.md"))],
          [True, True])
    check("the two guides point at each other",
          ("(ACCOUNTS.md#4-before-you-open-it-to-everyone)" in guide("BACKUPS.md"),
           "(BACKUPS.md#restoring)" in guide("ACCOUNTS.md")), (True, True))
    look = guide_sql("SELECT id")
    live, back = ({row[0] for row in sql(url, look)} for url in (FROM, TO))
    check("the comparison finds who left, also the one who came back, and not who has a new email",
          sorted(map(str, back - live)), sorted([ids["sub-1"], ids["sub-3"]]))
    for page, sub, emails, their_keys in (("BACKUPS.md", "sub-1", (EMAIL, MOVED), 3),
                                          ("ACCOUNTS.md", "sub-3", ("three@example.com",), 1)):
        def theirs(row):
            return any(mark.lower() in row.lower() for mark in (ids[sub], *emails))
        was = contents(TO)
        check(f"docs/{page}: that person is in the restored database (control)",
              sorted(t for t, rows in was.items() if any(map(theirs, rows))),
              ["access_requests", "guest_keys", "user_positions", "user_research_runs", "users"])
        sql(TO, pages[page].replace("ACCOUNT-NUMBER", ids[sub]))
        now = contents(TO)
        check(f"docs/{page}: its SQL leaves no trace of who left",
              [(t, row) for t, rows in now.items() for row in rows if theirs(row)], [])
        check("...and changes nothing about anybody else",
              {t: [row for row in rows if not theirs(row) and row not in now[t]] for t, rows in was.items()},
              {t: [] for t in was})
        new = [(t, "someone (request removed)" in row) for t, rows in now.items()
               for row in rows if row not in was[t]]
        check("...but the keys that person was given stay, under a neutral name",
              new, [("guest_keys", True)] * their_keys)
        sql(TO, pages[page].replace("ACCOUNT-NUMBER", ids[sub]))
        check("...and running it once more does no harm", contents(TO), now)
    use(TO)
    check("who stayed is still there, with the holdings", list(accounts.UserBook(user_id).positions()), ["TSLA"])
    sql(TO, guide_sql("SET suspended_at").replace("ACCOUNT-NUMBER", ids["sub-2"]))
    check("the guide's SQL suspends", accounts.admit("sub-2", "two@example.com")[0], "suspended")
    sql(TO, guide_sql("SET revoked_at"))
    check("the guide's SQL revokes every key", sql(TO, "SELECT count(*) FROM guest_keys WHERE revoked_at IS NULL"), [(0,)])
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
    fresh("bk_verify_empty")
    code, out = script("restore", str(good), TARGET_DATABASE_URL=EMPTY, tools={
        "psql": 'sql=$(cat); [[ $sql != *gexec* ]] || exit 3; real "$@" <<<"$sql"'})
    check("when only the count fails, it says that the data is restored",
          (code, "data IS restored" in out, "Nothing was written" in out, "suspen" in out, contents(EMPTY)),
          (1, True, False, True, restored))
    fresh("bk_verify_empty")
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
    use(OLDER)
    store.bootstrap()
    store._reset_conn()
    sql(OLDER, "DROP TABLE user_sessions")
    a_file = BOX / "a-file"
    a_file.touch()
    for name, word, env in (
        ("an unreachable database", "DATABASE_URL", {"DATABASE_URL": NOWHERE}),
        ("a missing address", "DATABASE_URL", {"DATABASE_URL": ""}),
        ("an address in quotes", "DATABASE_URL", {"DATABASE_URL": f"'{FROM}'"}),
        ("a database without ARGUS in it", "users", {"DATABASE_URL": EMPTY}),
        ("a database that a restore would refuse", "user_sessions", {"DATABASE_URL": OLDER}),
        ("a missing passphrase", "BACKUP_PASSPHRASE", {"BACKUP_PASSPHRASE": ""}),
        ("a passphrase with an empty first line", "BACKUP_PASSPHRASE", {"BACKUP_PASSPHRASE": "\nPLANTED"}),
        ("a folder that is not there", "BACKUP_DIR", {"BACKUP_DIR": str(BOX / "missing")}),
        ("a file in place of the folder", "BACKUP_DIR", {"BACKUP_DIR": str(a_file)}),
        ("a folder that cannot be written", "/proc", {"BACKUP_DIR": "/proc"}),      # not even by root
    ):
        code, out = script("backup", **env)
        check(f"{name} fails, by name", (code, word in out), (1, True))
        check(f"{name}: one /fail signal", signals(), ["/ping/fail"])
    for name, tools in {
        "a file damaged while it was encrypted": {
            "gpg": 'real "$@" || exit; while (($#)); do [[ $1 == --output && $2 == *.gpg ]] '
                   '&& truncate -s -20 "$2"; shift; done; exit 0'},
        "a file damaged on its way to the folder": {"cp": 'real "$@"; truncate -s -20 "${@: -1}"'},
    }.items():
        code, out = script("backup", tools=tools)
        check(f"{name} is not a backup", (code, signals()), (1, ["/ping/fail"]))

    # ── A tool that hangs, and a run that is told to stop ──
    seen = BOX / "seen"
    for tool in ("pg_dump", "gpg", "pg_restore", "cp"):
        seen.write_text("")
        began = time.monotonic()
        code, out = script("backup", SEEN=str(seen), tools={
            tool: 'echo half >"${@: -1}"; echo $$ >>"$SEEN"; kill -TERM $SCRIPT; exec sleep 20'})
        check(f"a stop request during {tool} takes effect at once",
              (code, time.monotonic() - began < 8, signals(), out.count("stopped before it finished")),
              (1, True, ["/ping/fail"], 1))
        check(f"...and ends {tool}", (seen.read_text() != "", still_running(seen.read_text())), (True, []))
    limits = 'eval "real_$(declare -f limited)"; limited() { echo "$1" >>"$SEEN"; real_limited "${LIMIT:-$1}" "${@:2}"; }'
    began = time.monotonic()
    code, out = script("backup", SEEN=str(seen), LIMIT="1", override=limits, tools={"pg_dump": "exec sleep 20"})
    check("a tool that hangs is ended by its time limit",
          (code, time.monotonic() - began < 8, signals()), (1, True, ["/ping/fail"]))
    check("nothing is stored by any of them", list(BLANK.iterdir()), [])
    check("...and no folder is made up", (BOX / "missing").exists(), False)
    check("a command that does not exist is refused", script("backpu")[0] != 0, True)

    # ── Two runs in the same second ──
    clock = {"date": "echo 2026-01-02T030405Z"}
    code, _ = script("backup", BACKUP_DIR=str(TWICE), tools=clock)
    first = [(p.name, p.read_bytes()) for p in TWICE.iterdir()]
    check("a run stores its file", (code, [name for name, _ in first]), (0, ["argus-2026-01-02T030405Z.dump.gpg"]))
    for name, tools in (("a second run", clock),
                        ("a second run that fails", {**clock, "cp": 'real "$@"; truncate -s -20 "${@: -1}"'})):
        code, _ = script("backup", BACKUP_DIR=str(TWICE), tools=tools)
        check(f"{name} in the same second leaves the first one's file alone",
              (code, [(p.name, p.read_bytes()) for p in TWICE.iterdir()] == first), (1, True))
    signals()

    # A signal address that accepts the call and never answers.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        code, _ = script("backup", HEALTHCHECK_URL=f"http://127.0.0.1:{silent.getsockname()[1]}/ping")
    check("a signal that cannot be sent does not fail the backup",
          (code, len(list(BLANK.iterdir()))), (0, 1))

    # ── What reaches the tools ──
    seen.write_text("")
    code, _ = script("backup", SEEN=str(seen), BACKUP_DIR=own_folder(),
                     tools={"gpg": 'printf "%s\\n" "$@" >>"$SEEN"; env >>"$SEEN"; real "$@"'})
    check("the passphrase is on no command line and in no tool's environment",
          (code, "--symmetric" in seen.read_text(), "PLANTED" in seen.read_text()), (0, True, False))
    seen.write_text("")
    code, _ = script("backup", SEEN=str(seen), BACKUP_DIR=own_folder(), override=limits)
    seconds = [int(n) for n in seen.read_text().split()]
    seconds += [int(n) for n in re.findall(r"pg_ctl [^|]*?--timeout=(\d+)", Path(SCRIPT).read_text(encoding="utf-8"))]
    check("all time limits of a night together stay under the job's 10 minutes",
          (code, len(seconds) > 10, sum(seconds) < 570), (0, True, True))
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
        script(*args, SEEN=str(seen), tools={tool: 'printf "%s\\n" "$@" >>"$SEEN"; exit 1'}, **env)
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
    drop(*DATABASES)
    shutil.rmtree(BOX, ignore_errors=True)

for n, got, want in PASS:
    print(f"  PASS  {n}")
for n, got, want in FAIL:
    print(f"  FAIL  {n}\n          got={got!r}\n          want={want!r}")
print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
