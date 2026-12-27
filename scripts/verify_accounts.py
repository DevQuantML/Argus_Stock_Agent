#!/usr/bin/env python
"""
verify_accounts.py — customers sign in with Google and see only their own data.

Spends nothing and contacts nobody: provider keys and Telegram are blanked,
Google's token endpoint is replaced by a fake, and price data by a stub.

The part that matters most is the sweep in section 5. It plants a marked
holding in the owner's book and in each customer's, then calls EVERY route the
app has as each of them and looks for a marker that crossed over. Routes are
read from the app itself, so one added later is swept without editing this
file.

Runs on SQLite by default, and on Postgres when DATABASE_URL is set (CI runs
both). Point DATABASE_URL at a scratch database: this empties its tables.

Run:  python scripts/verify_accounts.py
Exit: 0 all passed, 1 any failed
"""
import base64
import calendar
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Set before any project import, and to "" rather than removed: api.py's
# load_dotenv() refills a missing name from .env but leaves a present one alone.
for _name in ("PERPLEXITY_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY",
              "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ALLOW_BYOK_VISITORS",
              "ACCOUNTS_OPEN", "CONTACT_EMAIL", "DB_AUTOSLEEP", "DB_LAZY_START"):
    os.environ[_name] = ""
os.environ["ARGUS_DB"] = str(Path(tempfile.mkdtemp(prefix="argus-accounts-")) / "a.db")
os.environ["TRUST_PROXY"] = "0"
os.environ["AGENT_SECRET"] = "harness-only-secret"
os.environ["GOOGLE_CLIENT_ID"] = "harness-client"
os.environ["GOOGLE_CLIENT_SECRET"] = "harness-google-secret"
os.environ["PUBLIC_BASE_URL"] = "http://testserver"
os.environ.setdefault("DATABASE_URL", "")

PASS, FAIL = [], []


def check(name, got, want=True):
    (PASS if got == want else FAIL).append((name, got, want))


def section(title):
    print(title)


def main():
    import api                      # noqa: F401 — picks the database backend
    import accounts
    import store

    postgres = bool(os.environ["DATABASE_URL"])
    with store.txn() as run:
        for table in ("users", "access_requests", "sessions", "guest_keys",
                      "positions", "watchlist", "profile", "outlook", "research_runs"):
            run(f"DELETE FROM {table}")
        if postgres:        # left by the upgrade check of an earlier run
            run("ALTER TABLE access_requests DROP COLUMN IF EXISTS before_accounts")
    print(f"database: {'Postgres' if postgres else 'SQLite'}")

    storage(accounts, store)
    google(api, accounts, store)
    separation(api, accounts, store)
    account_routes(api, accounts, store)
    deletions(api, accounts, store)
    queues(api, store)
    unstorable(api, store)
    limits(api, store)
    pages(api, accounts, store)
    privacy(api, accounts, store)


def approve(store, email):
    store.create_access_request(email, email.lower(), "")
    row = next(r for r in store.list_access_requests() if r["email_norm"] == email.lower())
    store.decide_access_request(row["id"], "approved")


def storage(accounts, store):
    section("1. storage — who is admitted")
    check("an unknown person is held for approval",
          accounts.admit("sub-ann", "Ann@Example.com", "Ann"), ("pending", None))
    approve(store, "ann@example.com")
    outcome, ann = accounts.admit("sub-ann", "Ann@Example.com", "Ann")
    check("an approved email is admitted, whatever its letter case", outcome, "ok")
    check("signing in again returns the same account",
          accounts.admit("sub-ann", "ann@example.com", "Ann"), ("ok", ann))
    check("a changed email keeps the same account",
          accounts.admit("sub-ann", "ann@new.example", "Ann"), ("ok", ann))
    _, ann2 = accounts.admit("sub-ann-2", "ann@example.com", "Ann")
    check("the same email on a new Google account is a separate account",
          ann2 not in (None, ann))

    store.create_access_request("dee@example.com", "dee@example.com", "")
    dee = next(r for r in store.list_access_requests() if r["email_norm"] == "dee@example.com")
    store.decide_access_request(dee["id"], "denied")
    check("a denied person reads as pending",
          accounts.admit("sub-dee", "dee@example.com", "Dee"), ("pending", None))
    check("open sign-up still refuses a denied person",
          accounts.admit("sub-dee", "dee@example.com", "Dee", open_to_all=True)[0], "pending")
    check("open sign-up admits someone new",
          accounts.admit("sub-new", "new@example.com", "New", open_to_all=True)[0], "ok")

    store.create_access_request("gus@example.com", "gus@example.com", "hello", via="form")
    store.create_access_request("gus@example.com", "gus@example.com", "", via="google")
    gus = next(r for r in store.list_access_requests() if r["email_norm"] == "gus@example.com")
    check("a Google sign-in marks the pending request and keeps its note",
          (gus["via"], gus["note"]), ("google", "hello"))
    store.create_access_request("gus@example.com", "gus@example.com", "again", via="form")
    gus = store.get_access_request(gus["id"])
    check("a later form post cannot unmark it", gus["via"], "google")

    section("2. storage — separate books")
    approve(store, "bob@example.com")
    _, bob = accounts.admit("sub-bob", "bob@example.com", "Bob")
    store.upsert_position("OWNX", {"shares": 1, "avg_cost": 1.0, "thesis": "owner-secret"})
    store.add_watch("OWNW", "owner-note")
    a, b, own = accounts.UserBook(ann), accounts.UserBook(bob), accounts.OwnerBook("owner", None)
    a.upsert_position("AAPL", {"shares": 3, "avg_cost": 10.0, "thesis": "ann-secret"})
    a.add_watch("MSFT", "ann-note", "Software")
    a.save_profile({"name": "Ann", "risk": "aggressive", "experience": "<b>"})
    a.save_run("AAPL", "synthesis", {"synthesis": "ann-run"})

    check("a customer starts empty", (b.positions(), b.watchlist(), b.profile(), b.runs("AAPL")),
          ({}, {}, None, []))
    check("a customer's book has the owner's shape",
          (sorted(a.positions()["AAPL"]), sorted(a.watchlist()["MSFT"])),
          (sorted(own.positions()["OWNX"]), sorted(own.watchlist()["OWNW"])))
    a.upsert_position("AAPL", {"buy_date": "2026-01-02"})
    check("a partial edit keeps the other fields", a.positions()["AAPL"]["shares"], 3)
    check("profile values are limited to known ones",
          (a.profile()["experience"], a.profile()["risk"]), ("intermediate", "aggressive"))
    a.add_watch("MSFT", "changed")
    check("re-adding a watch keeps its sector", a.watchlist()["MSFT"]["sector"], "Software")
    check("the owner's book does not contain a customer's",
          "AAPL" in own.positions(), False)
    check("one customer cannot remove another's holding", b.delete_position("AAPL"), False)
    check("...and it is still there", "AAPL" in a.positions())
    check("a customer has no outlook", a.outlook(), None)
    check("saved runs come back to their owner", a.runs("AAPL")[0]["payload"], {"synthesis": "ann-run"})
    for n in range(accounts.RUNS_PER_TICKER + 3):
        a.save_run("AAPL", "synthesis", {"n": n})
    check("runs per ticker are capped, newest kept",
          (len(a.runs("AAPL")), a.runs("AAPL")[0]["payload"]["n"]),
          (accounts.RUNS_PER_TICKER, accounts.RUNS_PER_TICKER + 2))

    def refused(fn, *args):
        try:
            fn(*args)
        except ValueError:
            return True
        return False

    check("an invalid ticker is refused", refused(b.upsert_position, "../x", {}))
    for n in range(accounts.MAX_POSITIONS):
        b.upsert_position(f"T{n}", {"shares": 1})
    check("the holdings limit applies", refused(b.upsert_position, "EXTRA", {}))
    check("...but an existing holding can still be edited", b.upsert_position("T1", {"shares": 2}), "T1")
    for n in range(accounts.MAX_WATCH):
        b.add_watch(f"W{n}")
    check("the watchlist limit applies", refused(b.add_watch, "EXTRA"))

    section("3. storage — sessions, suspension, deletion")
    token, _ = accounts.create_session(ann)
    check("a customer token is recognisable", accounts.is_customer_token(token))
    owner_token, _ = store.create_session("owner")
    check("an owner token is not", accounts.is_customer_token(owner_token), False)
    check("a session resolves to its customer", accounts.session_user(token)["id"], ann)
    check("a made-up token resolves to nobody", accounts.session_user("u.nope"), None)
    with store.txn() as run:
        rows, _ = run("SELECT token_hash FROM user_sessions")
    check("only a hash of the token is stored", any(token in r["token_hash"] for r in rows), False)

    accounts.set_suspended(ann, True)
    check("suspending ends live sessions", accounts.session_user(token), None)
    late, _ = accounts.create_session(ann)
    check("...including one opened as the suspension landed", accounts.session_user(late), None)
    check("a suspended customer cannot sign in",
          accounts.admit("sub-ann", "ann@example.com", "Ann"), ("suspended", None))
    check("...nor with another Google account on that email",
          accounts.admit("sub-ann-3", "ann@example.com", "Ann"), ("suspended", None))
    accounts.set_suspended(ann, False)
    check("restoring lets them back in",
          accounts.admit("sub-ann", "ann@new.example", "Ann"), ("ok", ann))

    token, _ = accounts.create_session(ann)
    with store.txn() as run:
        run("UPDATE user_sessions SET expires_at = '2020-01-01T00:00:00+00:00' WHERE user_id = ?", (ann,))
    check("an expired session is refused", accounts.session_user(token), None)

    listed = accounts.list_accounts()
    check("the account list shows people, not holdings", sorted(listed[0]),
          ["created_at", "email", "id", "last_login_at", "name", "suspended"])

    # Every table that names a user, read from the schema so a new one counts.
    tables = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((?:(?!CREATE TABLE).)*?user_id",
                        accounts.SCHEMA, re.S)
    check("the deletion check covers every customer table", len(tables) >= 5)
    token, _ = accounts.create_session(ann)
    # Ann had a guest key before she had an account.
    asked = next(r["email"] for r in store.list_access_requests() if r["email_norm"] == "ann@example.com")
    # There is no request under her new address: a key can outlive its request.
    keys = [store.create_guest_key(label)[0]
            for label in (asked, "ANN@Example.com", "Ann@New.Example", "bob@example.com")]
    accounts.delete_account(ann)
    labels = {k["id"]: k["label"] for k in store.list_guest_keys()}
    check("deleting an account takes the email off a guest key that person had",
          [labels[i] for i in keys], ["someone (request removed)"] * 3 + ["bob@example.com"])
    left = {}
    with store.txn() as run:
        for table in tables:
            left[table] = run(f"SELECT COUNT(*) AS n FROM {table} WHERE user_id = ?", (ann,))[0][0]["n"]
        left["users"] = run("SELECT COUNT(*) AS n FROM users WHERE id = ?", (ann,))[0][0]["n"]
        left["requests"] = run("SELECT COUNT(*) AS n FROM access_requests WHERE email_norm IN (?,?)",
                               ("ann@example.com", "ann@new.example"))[0][0]["n"]
    check("deleting an account leaves nothing behind", set(left.values()), {0})
    check("...and ends its session", accounts.session_user(token), None)
    check("another customer is untouched", len(b.positions()), accounts.MAX_POSITIONS)
    check("a deleted person needs approval again",
          accounts.admit("sub-ann", "ann@example.com", "Ann"), ("pending", None))

    section("4. storage — a database from before accounts is upgraded")
    with store.txn() as run:
        for table in [*tables, "users"]:
            run(f"DROP TABLE {table}")
        # Renamed, not dropped: SQLite 3.45, which CI has, cannot drop a last column
        # that has a comment above it. Either way the table no longer has `via`.
        run("ALTER TABLE access_requests RENAME COLUMN via TO before_accounts")
    store._conn.close()
    store._conn = None
    check("the new tables appear", accounts.list_accounts(), [])
    check("old requests count as form requests",
          {r.get("via") for r in store.list_access_requests()}, {"form"})


class FakeGoogle:
    """Answers the token exchange. `claims` overrides what the token says."""

    def __init__(self):
        self.claims, self.sent, self.error = {}, [], None

    def __call__(self, request, timeout=None):
        import io
        import urllib.error
        self.sent.append(parse_qs(request.data.decode()))
        if self.error:
            raise urllib.error.HTTPError(request.full_url, 400, "bad", {},
                                         io.BytesIO(json.dumps({"error": self.error}).encode()))
        payload = base64.urlsafe_b64encode(json.dumps(self.claims).encode()).rstrip(b"=").decode()
        return io.BytesIO(json.dumps({"id_token": f"h.{payload}.s"}).encode())


def sign_in(client, fake, sub, email, name="Person", state=None, **claims):
    """Drive the whole journey; returns the callback's response."""
    import api
    api._rate_limit_store.clear()       # the limit has its own check
    start = client.get("/auth/google/start", follow_redirects=False)
    query = {k: v[0] for k, v in parse_qs(urlsplit(start.headers["location"]).query).items()}
    fake.claims = {"iss": "https://accounts.google.com", "aud": "harness-client", "sub": sub,
                   "email": email, "email_verified": True, "name": name,
                   "nonce": query["nonce"], "exp": time.time() + 600, **claims}
    return client.get("/auth/google/callback", follow_redirects=False,
                      params={"code": "one-time-code", "state": state or query["state"]})


def google(api, accounts, store):
    from fastapi.testclient import TestClient
    from tools import google_login
    section("5. signing in with Google")
    fake = FakeGoogle()
    google_login.urllib.request.urlopen = fake
    api._rate_limit_store.clear()
    client = TestClient(api.app)

    logs = []

    class Capture(api.logging.Handler):
        def emit(self, record):
            logs.append(record.getMessage())

    handler = Capture()
    api.logging.getLogger().addHandler(handler)
    api.logging.getLogger().setLevel(api.logging.DEBUG)

    check("the page is told Google sign-in is available", client.get("/api/session").json()["google"])
    start = client.get("/auth/google/start", follow_redirects=False)
    where = urlsplit(start.headers["location"])
    query = parse_qs(where.query)
    check("the button leads to Google", (start.status_code, where.hostname), (303, "accounts.google.com"))
    check("only identity is asked for", query["scope"], ["openid email profile"])
    check("Google is told to return here", query["redirect_uri"], ["http://testserver/auth/google/callback"])
    cookie = start.headers["set-cookie"].lower()
    check("the in-progress cookie is hidden from scripts", "httponly" in cookie and "samesite=lax" in cookie)

    r = sign_in(client, fake, "g-ann", "ann@example.com", "Ann")
    # ann@example.com was erased with her account in section 3.
    check("someone not approved yet is told so", (r.status_code, r.headers["location"]), (303, "/?signin=pending"))
    check("...and gets no session", client.get("/api/session").json()["authenticated"], False)
    row = next(x for x in store.list_access_requests() if x["email_norm"] == "ann@example.com")
    check("...and the owner has a request to decide", (row["status"], row["via"]), ("pending", "google"))
    check("the exchange proves this browser started it", bool(fake.sent[-1]["code_verifier"][0]))

    approve(store, "ann@example.com")
    r = sign_in(client, fake, "g-ann", "ann@example.com", "Ann")
    check("an approved person lands on the site", (r.status_code, r.headers["location"]), (303, "/"))
    cookie = next(c for c in r.headers.get_list("set-cookie") if c.startswith("argus_session="))
    check("the session cookie is hidden from scripts and other sites",
          "httponly" in cookie.lower() and "samesite=strict" in cookie.lower())
    me = client.get("/api/session").json()
    check("the page learns who signed in",
          (me["tier"], me["user"], me["guest"], me["hr"]),
          ("user", {"name": "Ann", "email": "ann@example.com"}, None, None))

    for label, change in {
        "a forged state": {"state": "x" * 43},
        "a token for another app": {"aud": "someone-else"},
        "a token from another issuer": {"iss": "https://evil.example"},
        "an expired token": {"exp": time.time() - 600},
        "a token with no expiry": {"exp": None},
        "a replayed token": {"nonce": "old"},
        "an unverified email": {"email_verified": False},
        "a token without an id": {"sub": ""},
    }.items():
        fresh = TestClient(api.app)
        r = sign_in(fresh, fake, **{"sub": "g-ann", "email": "ann@example.com", **change})
        check(f"{label} is refused",
              (r.headers["location"], fresh.get("/api/session").json()["authenticated"]),
              ("/?signin=failed", False))

    fresh = TestClient(api.app)
    r = fresh.get("/auth/google/callback", params={"code": "c", "state": "s"}, follow_redirects=False)
    check("a callback nobody started is refused", r.headers["location"], "/?signin=failed")
    fresh.get("/auth/google/start", follow_redirects=False)
    r = fresh.get("/auth/google/callback", params={"error": "access_denied"}, follow_redirects=False)
    check("cancelling at Google returns politely", r.headers["location"], "/?signin=cancelled")
    fake.error = "invalid_client"
    r = sign_in(fresh, fake, "g-ann", "ann@example.com")
    check("a refused exchange is reported as failed", r.headers["location"], "/?signin=failed")
    check("...and the log names Google's reason", any("invalid_client" in m for m in logs))
    fake.error = None

    bob = TestClient(api.app)
    approve(store, "bob@example.com")
    sign_in(bob, fake, "g-bob", "bob@example.com", "Bob")
    bob_id = next(a["id"] for a in accounts.list_accounts() if a["email"] == "bob@example.com")
    accounts.set_suspended(bob_id, True)
    check("suspension signs a customer out at once", bob.get("/api/session").json()["authenticated"], False)
    check("...and signing in again says so",
          sign_in(bob, fake, "g-bob", "bob@example.com").headers["location"], "/?signin=suspended")
    accounts.set_suspended(bob_id, False)

    os.environ["ACCOUNTS_OPEN"] = "1"
    r = sign_in(TestClient(api.app), fake, "g-walkin", "walkin@example.com")
    check("open sign-up admits anyone with a Google account", r.headers["location"], "/")
    os.environ["ACCOUNTS_OPEN"] = ""

    r = client.get("/auth/google/start", headers={"host": "other.example"}, follow_redirects=False)
    check("a second address hands over to the registered one",
          r.headers["location"], "http://testserver/auth/google/start?moved=1")

    def asleep():
        raise api.DatabaseUnavailable()
    real_txn, store.txn = store.txn, asleep
    r = client.get("/auth/google/start", follow_redirects=False)
    check("a sleeping database is explained, not shown as an error", r.headers["location"], "/?signin=waking")
    store.txn = real_txn

    os.environ["GOOGLE_CLIENT_SECRET"] = ""
    check("without Google's credential the button is not offered",
          client.get("/api/session").json()["google"], False)
    check("...and the address leads nowhere",
          client.get("/auth/google/start", follow_redirects=False).headers["location"], "/?signin=unavailable")
    os.environ["GOOGLE_CLIENT_SECRET"] = "harness-google-secret"
    for bad in ("", "http://example.com", "https://example.com/path", "example.com"):
        os.environ["PUBLIC_BASE_URL"] = bad
        check(f"PUBLIC_BASE_URL={bad!r} is not accepted", google_login.enabled(), False)
    os.environ["PUBLIC_BASE_URL"] = "http://testserver"

    check("sign-in is metered", api._budget_for("/auth/google/start") is not None)
    api._rate_limit_store.clear()
    codes = [client.get("/auth/google/start", follow_redirects=False).headers["location"] for _ in range(40)]
    check("too many tries are explained, not shown as an error", codes[-1], "/?signin=busy")
    api._rate_limit_store.clear()

    api.logging.getLogger().removeHandler(handler)
    api.logging.getLogger().setLevel(api.logging.WARNING)
    text = "\n".join(m for m in logs if "HTTP Request" not in m)     # httpx logs this test's own URLs
    check("no secret, code, token or email reaches the log",
          [w for w in ("harness-google-secret", "one-time-code", "h.eyJ", "ann@example.com") if w in text], [])


# Everyone holds SWEEP with their own marked note, so a mix-up shows as someone
# else's marker. The Q tickers are never requested, so seeing one means a list
# of holdings leaked.
MARKS = {"owner": ("OWNERSECRET", "OWNQ"), "ann": ("ANNSECRET", "ANNQ"), "bob": ("BOBSECRET", "BOBQ")}


def fill(book, who):
    mark, held = MARKS[who]
    for ticker in ("SWEEP", held):
        book.upsert_position(ticker, {"shares": 2, "avg_cost": 5.0, "buy_date": "2025-01-02",
                                      "stop_loss": 1.0, "trim_at": 9.0, "thesis": mark, "sector": "Software"})
    book.add_watch(held + "W", mark, "Software")
    book.save_profile({"name": mark})
    book.save_run("SWEEP", "synthesis", {"synthesis": mark})


def snapshot(book):
    return (book.positions(), book.watchlist(), book.profile(), book.runs("SWEEP"), book.outlook())


def separation(api, accounts, store):
    from fastapi.testclient import TestClient
    import tools.perplexity_research as pr
    section("6. every route, as every caller")

    source = (ROOT / "api.py").read_text(encoding="utf-8")
    check("api.py reaches holdings only through _book()",
          re.findall(r"store\.(?:positions|upsert_position|delete_position|watchlist|add_watch|delete_watch"
                     r"|profile|save_profile|get_outlook|save_research_run|list_research_runs)\(", source), [])

    fake = FakeGoogle()
    from tools import google_login
    google_login.urllib.request.urlopen = fake
    ids = {}
    clients = {"visitor": TestClient(api.app), "owner": TestClient(api.app), "guest": TestClient(api.app)}
    for who in ("ann", "bob"):
        clients[who] = TestClient(api.app)
        sign_in(clients[who], fake, f"g-{who}", f"{who}@example.com", who.title())
        ids[who] = next(a["id"] for a in accounts.list_accounts() if a["email"] == f"{who}@example.com")
    clients["owner"].post("/api/session", json={"key": "harness-only-secret"})
    _, raw, _ = store.create_guest_key("harness")
    clients["guest"].post("/api/session", json={"key": raw})

    books = {"owner": accounts.OwnerBook("owner", None),
             "ann": accounts.UserBook(ids["ann"]), "bob": accounts.UserBook(ids["bob"])}
    for who, book in books.items():
        fill(book, who)
    store.save_outlook({"outlook": MARKS["owner"][0]})
    api.GEO_TRANSMISSION["harness_event"] = [MARKS["owner"][0]]

    # No network: prices, news and the AI provider are all stand-ins.
    def price(ticker):
        return {"ticker": ticker, "name": ticker, "price": 10.0, "currency": "USD"}
    calm = {"brent_price": 70.0, "signal": "calm", "gate_open": True}
    for module in (api, pr):
        module.get_price_and_fundamentals = price
        module.get_brent_signal = lambda: calm
    api.get_brent_price = lambda: 70.0
    pr.get_quant_metrics = lambda t: {"ticker": t, "metric_status": {}}
    api.get_price_history = lambda t, p: {"ticker": t, "points": []}
    api.get_news = lambda t: {"ticker": t, "items": []}
    api.get_next_earnings = lambda t: {"ticker": t, "next_earnings": None}
    pr._local_cache.clear()
    sent = []

    def provider(prompt, *args, client=None, **kwargs):
        sent.append((prompt, getattr(client, "api_key", None)))
        return "stand-in reply"
    pr._call = provider
    api._check_rate_limit = lambda *a, **k: True

    own_key = "gsk_" + "c" * 40
    headers = {"X-Provider": "groq", "X-Provider-Key": own_key,
               "X-Perplexity-Key": "pplx-" + "c" * 40, "X-Gemini-Key": "AIza" + "c" * 35}
    server_key = "pplx-" + "s" * 40
    os.environ["PERPLEXITY_API_KEY"] = server_key
    body = {"ticker": "NEWT", "shares": 1, "note": "n", "sector": "Software", "name": "n",
            "email": "x@example.com", "provider": "none", "report": "r", "context": "c"}

    # Tested on their own below: these end the session or the account.
    skip = {("DELETE", "/api/session"), ("POST", "/api/session"), ("DELETE", "/api/account")}
    order = {"GET": 0, "POST": 1, "DELETE": 2}
    routes = sorted(((m, r.path) for r in api.app.routes for m in (getattr(r, "methods", None) or ())
                     if m in order and r.path.startswith(("/api/", "/health", "/internal"))
                     and (m, r.path) not in skip), key=lambda x: (order[x[0]], x[1]))
    check("the sweep found the app's routes", len(routes) > 40)

    statuses = {}
    for who in ("ann", "bob", "visitor", "guest", "owner"):
        mine = MARKS.get("owner" if who == "guest" else who, ())
        foreign = [m for marks in MARKS.values() for m in marks if m not in mine]
        before = {k: snapshot(b) for k, b in books.items() if k != who}
        requests_before = [(r["id"], r["status"]) for r in store.list_access_requests()]
        accounts_before = accounts.list_accounts()
        leaks, errors = [], []
        sent.clear()
        for method, path in routes:
            if who == "owner" and "/admin/" in path and method != "GET":
                continue                       # would really approve and revoke things
            url = (path.replace("{ticker}", "SWEEP").replace("{user_id}", ids["bob" if who == "ann" else "ann"]))
            url = re.sub(r"\{\w+_id\}", "1", url)
            mark = len(sent)
            r = clients[who].request(method, url, headers=headers,
                                     json=body if method == "POST" else None)
            statuses[who, method, path] = r.status_code
            if r.status_code >= 500 and not path.startswith("/internal"):
                errors.append((method, path, r.status_code))
            seen = r.text + " ".join(p for p, _ in sent[mark:])
            leaks += [(method, path, m) for m in foreign if m in seen]
        check(f"{who}: no reply or prompt carries anyone else's data", leaks, [])
        check(f"{who}: nothing breaks", errors, [])
        if who != "owner":
            check(f"{who}: nobody else's data changed",
                  {k: snapshot(b) for k, b in books.items() if k != who} == before)
        if who in ("ann", "bob", "visitor", "guest"):
            check(f"{who}: no request or account changed",
                  ([(r["id"], r["status"]) for r in store.list_access_requests()][-len(requests_before):],
                   accounts.list_accounts()), (requests_before, accounts_before))
        if who in ("ann", "bob"):
            check(f"{who}: the owner's AI key is never spent",
                  [k for _, k in sent if k == server_key or not k], [])
            check(f"{who}: their own holdings reach their own research",
                  any(MARKS[who][0] in p for p, _ in sent))
        books["owner"].upsert_position("SWEEP", {"thesis": MARKS["owner"][0]})
    os.environ["PERPLEXITY_API_KEY"] = ""

    refused = {(m, p) for (w, m, p), code in statuses.items() if w == "ann" and code == 403}
    owner_only = {(m, p) for m, p in routes if "/admin/" in p or p == "/api/settings/provider-key"
                  or (p.startswith("/api/research/") and not p.endswith("/history"))
                  or (m, p) == ("POST", "/api/portfolio/outlook")}
    check("customers are refused exactly the owner's routes", refused ^ owner_only, set())


def account_routes(api, accounts, store):
    from fastapi.testclient import TestClient
    from tools import google_login
    section("7. a customer's own account")
    fake = FakeGoogle()
    google_login.urllib.request.urlopen = fake
    ann, bob, owner = (TestClient(api.app) for _ in range(3))
    approve(store, "carl@example.com")
    sign_in(ann, fake, "g-carl", "carl@example.com", "Carl")
    sign_in(bob, fake, "g-bob", "bob@example.com", "Bob")
    owner.post("/api/session", json={"key": "harness-only-secret"})

    r = ann.post("/api/positions", json={"ticker": "aapl", "shares": 2, "avg_cost": 100})
    check("a customer can add a holding", (r.status_code, list(r.json()["positions"])), (200, ["AAPL"]))
    check("...and see it priced", ann.get("/api/portfolio").json()["positions"][0]["my_position"]["shares"], 2)
    check("...and in the totals", ann.get("/api/portfolio/analytics").json()["totals"]["invested"], 200)
    check("a full portfolio is a clear refusal",
          [ann.post("/api/positions", json={"ticker": f"A{n}"}) for n in range(51)][-1].json(),
          {"error": "your portfolio is full (50 tickers) — remove one first"})

    key = {"X-Provider": "groq", "X-Provider-Key": "gsk_" + "c" * 40}
    visitor = TestClient(api.app)
    check("own-key research is off for strangers here",
          visitor.get("/api/byok/AAPL/report", headers=key).status_code, 403)
    check("...and on for a customer", ann.get("/api/byok/AAPL/report", headers=key).status_code, 200)
    ann.post("/api/byok/AAPL/synthesis", headers=key, json={"report": "r"})
    check("a customer's verdict is saved to their history",
          len(ann.get("/api/research/AAPL/history").json()["runs"]), 1)
    r = ann.get("/api/research/AAPL/report")
    check("research on the owner's key is refused with the way forward",
          (r.status_code, (r.json().get("detail") or {}).get("code")), (403, "own_key_required"))
    os.environ["PERPLEXITY_API_KEY"], os.environ["GEMINI_API_KEY"] = "pplx-" + "s" * 40, "AIza" + "s" * 35
    check("Model Court needs the customer's own keys, even when the owner has some",
          ann.post("/api/model-court/AAPL").status_code, 400)
    os.environ["PERPLEXITY_API_KEY"] = os.environ["GEMINI_API_KEY"] = ""

    ann_id = next(a["id"] for a in accounts.list_accounts() if a["email"] == "carl@example.com")
    accounts.set_suspended(ann_id, True)
    r = ann.get("/api/byok/AAPL/report", headers=key)
    check("an ended session is named, not called 'not enabled'",
          (r.status_code, r.json()["code"]), (401, "session_expired"))
    accounts.set_suspended(ann_id, False)
    sign_in(ann, fake, "g-carl", "carl@example.com", "Carl")

    listed = owner.get("/api/admin/accounts").json()["accounts"]
    check("the owner sees who has an account", "carl@example.com" in [a["email"] for a in listed])
    check("the owner can suspend", owner.post(f"/api/admin/accounts/{ann_id}/suspend").json(), {"ok": True})
    check("...which signs them out", ann.get("/api/positions").status_code, 401)
    check("the owner can restore", owner.post(f"/api/admin/accounts/{ann_id}/restore").json(), {"ok": True})
    check("an unknown account is a 404", owner.post("/api/admin/accounts/nope/suspend").status_code, 404)

    # Approving someone who came through Google must not mint a guest key.
    dora = TestClient(api.app)
    sign_in(dora, fake, "g-dora", "dora@example.com", "Dora")
    req = next(r for r in store.list_access_requests() if r["email_norm"] == "dora@example.com")
    r = owner.post(f"/api/admin/requests/{req['id']}/approve").json()
    check("approving a Google request mints no guest key", (r["ok"], r["guest_key"]), (True, None))
    check("...and lets them in", sign_in(dora, fake, "g-dora", "dora@example.com").headers["location"], "/")

    sign_in(ann, fake, "g-carl", "carl@example.com", "Carl")
    os.environ["AGENT_SECRET"] = "another-harness-secret"
    try:
        check("a customer stays signed in when AGENT_SECRET changes",
              ann.get("/api/positions").status_code, 200)
    finally:
        os.environ["AGENT_SECRET"] = "harness-only-secret"
    ann.delete("/api/session")
    check("signing out ends the session", ann.get("/api/session").json()["authenticated"], False)
    sign_in(ann, fake, "g-carl", "carl@example.com", "Carl")
    bobs = bob.get("/api/positions").json()
    check("only a customer can delete an account", owner.delete("/api/account").status_code, 403)
    check("a customer can delete their account", ann.delete("/api/account").json(), {"ok": True})
    check("...and is signed out", ann.get("/api/session").json()["authenticated"], False)
    check("...and is gone from the list",
          "carl@example.com" in [a["email"] for a in owner.get("/api/admin/accounts").json()["accounts"]], False)
    check("...without touching anyone else", bob.get("/api/positions").json(), bobs)


def deletions(api, accounts, store):
    """A restored backup brings a deleted customer back, so the owner has to know whom to remove."""
    import urllib.error
    from fastapi.testclient import TestClient
    from tools import google_login
    section("7b. a deletion is recorded")
    logs, telegrams, telegram_works = [], [], True

    class Capture(api.logging.Handler):
        def emit(self, record):
            logs.append(record.getMessage())

    def telegram(request, timeout=None):
        telegrams.append((urlsplit(request.full_url).hostname, json.loads(request.data)["text"]))
        if not telegram_works:
            raise urllib.error.URLError("harness: Telegram is down")

    def join(who):
        """Signed in, with Telegram listening from here on: (browser, account number)."""
        google_login.urllib.request.urlopen = fake = FakeGoogle()
        approve(store, f"{who}@example.com")
        browser = TestClient(api.app)
        sign_in(browser, fake, f"g-{who}", f"{who}@example.com", f"{who.title()} Surname")
        number = next(a["id"] for a in accounts.list_accounts() if a["email"] == f"{who}@example.com")
        google_login.urllib.request.urlopen = telegram       # one urllib for both
        logs.clear()
        telegrams.clear()
        return browser, number

    handler = Capture()
    api.logger.addHandler(handler)
    os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = "harness-token", "1"
    try:
        erin, number = join("erin")
        check("deleting an account answers as before", erin.delete("/api/account").json(), {"ok": True})
        check("the owner gets exactly one Telegram message", [h for h, _ in telegrams], ["api.telegram.org"])
        text = telegrams[0][1] if telegrams else ""
        when = re.fullmatch(rf"A customer deleted their account: {number}\. If you ever restore a backup "
                            r"older than (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC, delete it again\.", text)
        check("...with the account number and when", bool(when), True)
        check("...which is now, in UTC",
              bool(when) and abs(time.time() - calendar.timegm(
                  time.strptime(when[1], "%Y-%m-%d %H:%M:%S"))) < 60, True)
        check("...and one line in the log", [m for m in logs if number in m], [text])
        check("neither names the person",
              [w for w in ("erin", "surname", "@") if w in (text + " ".join(logs)).lower()], [])

        # Two tabs: the second passes the sign-in check just before the first deletes.
        finn, number = join("finn")
        real_user = accounts.session_user
        accounts.session_user = lambda token: {"id": number, "email": "finn@example.com", "name": "Finn"}
        accounts.delete_account(number)
        check("deleting an account that is already gone answers the same",
              finn.delete("/api/account").json(), {"ok": True})
        accounts.session_user = real_user
        check("...and records nothing", (telegrams, [m for m in logs if number in m]), ([], []))

        gail, number = join("gail")
        telegram_works = False
        r = gail.delete("/api/account")
        check("a Telegram that fails was asked", len(telegrams), 1)
        check("...and changes nothing for the customer",
              (r.status_code, r.json(), gail.get("/api/session").json()["authenticated"]),
              (200, {"ok": True}, False))
        check("...or for the log", len([m for m in logs if number in m]), 1)
    finally:
        os.environ["TELEGRAM_BOT_TOKEN"] = os.environ["TELEGRAM_CHAT_ID"] = ""
        api.logger.removeHandler(handler)


def queues(api, store):
    from fastapi.testclient import TestClient
    from tools import google_login
    section("8. the request form and Google sign-up have separate queues")
    fake = FakeGoogle()
    google_login.urllib.request.urlopen = fake

    def empty():
        with store.txn() as run:
            run("DELETE FROM access_requests")

    def form(who):
        api._rate_limit_store.clear()
        return TestClient(api.app).post("/api/access-request",
                                        json={"email": f"{who}@q.example"}).status_code

    def google(who):
        r = sign_in(TestClient(api.app), fake, f"g-{who}", f"{who}@q.example")
        return r.headers["location"]

    real = store._MAX_PENDING
    store._MAX_PENDING = 2
    try:
        empty()
        check("the form queue fills and closes", [form(f"f{i}") for i in range(3)], [200, 200, 503])
        check("...and Google sign-up stays open", google("late"), "/?signin=pending")
        empty()
        check("the Google queue fills and closes", [google(f"q{i}") for i in range(3)],
              ["/?signin=pending", "/?signin=pending", "/?signin=closed"])
        check("...and the form stays open", form("someone"), 200)
    finally:
        store._MAX_PENDING = real
        empty()


def unstorable(api, store):
    import accounts
    from fastapi.testclient import TestClient
    from tools import google_login
    section("9. values that cannot be stored")
    fake = FakeGoogle()
    google_login.urllib.request.urlopen = fake
    approve(store, "val@example.com")
    val = TestClient(api.app, raise_server_exceptions=False)
    sign_in(val, fake, "g-val", "val@example.com", "Val")
    anyone = TestClient(api.app, raise_server_exceptions=False)

    def post(client, path, raw):
        api._rate_limit_store.clear()
        return client.post(path, content=raw, headers={"Content-Type": "application/json"})

    for name, number in (("NaN", "NaN"), ("Infinity", "Infinity"), ("-Infinity", "-Infinity"),
                         ("an overflowing number", "1e999"), ('the text "nan"', '"nan"')):
        for field in ("shares", "avg_cost", "stop_loss", "trim_at"):
            r = post(val, "/api/positions", '{"ticker":"ZZZ","%s":%s}' % (field, number))
            check(f"{name} in {field} is refused", r.status_code, 422)
    r = val.get("/api/positions")
    check("...and nothing was stored",
          (r.status_code, r.status_code == 200 and "ZZZ" in r.json()["positions"]), (200, False))
    val.delete("/api/positions/ZZZ")

    bad = r"a\u0000b\ud800c"       # NUL and half a surrogate pair, as JSON escapes
    r = post(val, "/api/positions",
             '{"ticker":"BA\\u0000D","shares":1,"thesis":"%s","sector":"%s"}' % (bad, bad))
    check("a holding with unstorable characters saves", r.status_code, 200)
    held = val.get("/api/positions").json()["positions"].get("BAD", {})
    check("...with them removed", (held.get("thesis"), held.get("sector")), ("abc", "abc"))
    r = post(val, "/api/watchlist", '{"ticker":"WAT\\ud800","note":"%s","sector":"%s"}' % (bad, bad))
    check("a watchlist entry with them saves", r.status_code, 200)
    w = val.get("/api/watchlist").json()["watchlist"].get("WAT", {})
    check("...with them removed", (w.get("note"), w.get("sector")), ("abc", "abc"))
    r = post(val, "/api/profile", '{"name":"%s","sectors":["%s"],"risk":"balan\\u0000ced"}' % (bad, bad))
    check("a profile with them saves", r.status_code, 200)
    p = val.get("/api/profile").json()["profile"] or {}
    check("...with them removed", (p.get("name"), p.get("sectors"), p.get("risk")),
          ("abc", ["abc"], "balanced"))
    r = post(anyone, "/api/access-request",
             '{"email":"nu\\u0000l\\ud800@q.example","note":"%s"}' % bad)
    check("the public form with them succeeds", r.status_code, 200)
    check("...and stores the cleaned text",
          [(x["email"], x["note"]) for x in store.list_access_requests()
           if x["email_norm"] == "nul@q.example"], [("nul@q.example", "abc")])
    try:
        body = api.SynthesisBody(report="a\x00b\ud800c", context="\x00", policy="\udfff",
                                 patterns="ok")
        got = (body.report, body.context, body.policy, body.patterns)
    except ValueError as exc:
        got = type(exc).__name__
    check("synthesis text is cleaned too", got, ("abc", "", "", "ok"))
    r = post(anyone, "/api/access-request", '{"note":"\\ud800","email":5}')
    check("a refused body holding them is still answered", r.status_code, 422)

    odd = TestClient(api.app, raise_server_exceptions=False)
    name, email = "O\x00d\ud800d", "od\x00d\ud800@q.example"
    r = sign_in(odd, fake, "g-odd", email, name)
    check("a Google address with them waits for approval", r.headers["location"], "/?signin=pending")
    row = next((x for x in store.list_access_requests() if x["email_norm"] == "odd@q.example"), None)
    check("...and is stored without them", row and row["email"], "odd@q.example")
    store.decide_access_request(row["id"] if row else 0, "approved")
    r = sign_in(odd, fake, "g-odd", email, name)
    me = odd.get("/api/session").json()
    check("...then signs in", (r.headers["location"], me.get("authenticated")), ("/", True))
    check("...under the cleaned name and address",
          [(a["name"], a["email"]) for a in accounts.list_accounts() if a["email"] == "odd@q.example"],
          [("Odd", "odd@q.example")])

    owner = TestClient(api.app, headers={"X-Agent-Key": "harness-only-secret"})
    r = owner.delete(f"/api/admin/access-requests/{row['id'] if row else 0}")
    check("deleting a customer's request leaves their account and session",
          (r.status_code, odd.get("/api/session").json().get("authenticated"),
           any(a["email"] == "odd@q.example" for a in accounts.list_accounts())), (200, True, True))


def limits(api, store):
    from fastapi.testclient import TestClient
    from tools import google_login
    section("10. how large a holding's numbers may be")
    fake = FakeGoogle()
    google_login.urllib.request.urlopen = fake
    approve(store, "big@example.com")
    customer = TestClient(api.app, raise_server_exceptions=False)
    sign_in(customer, fake, "g-big", "big@example.com", "Big")
    owner = TestClient(api.app, raise_server_exceptions=False,
                       headers={"X-Agent-Key": "harness-only-secret"})
    top = {"shares": 1e12, "avg_cost": 1e9, "stop_loss": 1e9, "trim_at": 1e9}

    for who, client in (("owner", owner), ("customer", customer)):
        def post(ticker, **fields):
            api._rate_limit_store.clear()
            return client.post("/api/positions", json={"ticker": ticker, **fields}).status_code

        for field, limit in top.items():
            for sign in (1, -1):
                check(f"{who}: {field} above {sign * limit:g} in size is refused",
                      post("OVER", **{field: sign * limit * 1.001}), 422)
        check(f"{who}: the limits are accepted",
              post("TOP", buy_date="2020-01-01", **top), 200)
        check(f"{who}: so are the negative ones",
              post("LOW", buy_date="2020-01-01", **{k: -v for k, v in top.items()}), 200)
        # The profile page clears an emptied box by sending null.
        post("TOP", stop_loss=None, buy_date=None)
        held = client.get("/api/positions").json()["positions"]["TOP"]
        check(f"{who}: a null clears that field and no other",
              [held[k] for k in ("stop_loss", "buy_date", "trim_at")], [None, None, 1e9])
        post("TOP", stop_loss=1e9, buy_date="2020-01-01")
        for held in ("LOW", "TOP"):
            api._rate_limit_store.clear()
            r = client.get("/api/portfolio/analytics")
            tickers = [x["ticker"] for x in r.json().get("positions", [])]
            check(f"{who}: analytics answers with {held} held", (r.status_code, held in tickers),
                  (200, True))
            client.delete(f"/api/positions/{held}")
        client.delete("/api/positions/OVER")


def pages(api, accounts, store):
    """Two tabs share one cookie, so a tab can outlive the sign-in it was opened with."""
    from fastapi.testclient import TestClient
    from tools import google_login
    import tools.perplexity_research as research
    section("11. a page left open after somebody else signs in")
    fake = FakeGoogle()
    google_login.urllib.request.urlopen = fake
    prompts = []
    research._call = lambda prompt, *a, **k: prompts.append(prompt) or "report"
    key = {"X-Provider": "groq", "X-Provider-Key": "gsk_" + "p" * 40}
    browser = TestClient(api.app)

    def page():
        return browser.get("/api/session").json().get("page")

    def ask(method, path, whose, **kw):
        api._rate_limit_store.clear()
        headers = {**kw.pop("headers", {}), **({"X-Argus-Page": whose} if whose else {})}
        r = browser.request(method, path, headers=headers, **kw)
        detail = r.json().get("detail")
        return r.status_code, r.json().get("code") or (detail.get("code") if isinstance(detail, dict) else None)

    nobody = page()
    check("a visitor's page belongs to nobody", nobody, "none")
    for who in ("pat", "quinn"):
        approve(store, f"{who}@example.com")
    sign_in(browser, fake, "g-pat", "pat@example.com", "Pat")
    pat, token = page(), browser.cookies.get(api.SESSION_COOKIE)
    check("a signed-in page has a mark of its own", bool(pat) and pat != nobody)
    check("...the same on every read", page(), pat)
    check("...that gives away neither the session nor what is stored",
          pat in token or pat in accounts._hash(token), False)
    check("a visitor's page is refused once somebody has signed in",
          ask("GET", "/api/portfolio", nobody), (401, "session_changed"))

    browser.delete("/api/session")
    sign_in(browser, fake, "g-quinn", "quinn@example.com", "Quinn")
    quinn = page()
    api._rate_limit_store.clear()
    browser.post("/api/positions", json={"ticker": "NVDA", "shares": 777, "avg_cost": 13})
    check("the next person's page has another mark", quinn not in (pat, nobody))
    for method, path, kw in (
            ("GET", "/api/portfolio", {}), ("GET", "/api/positions", {}), ("GET", "/api/profile", {}),
            ("GET", "/api/demo/NVDA", {}), ("DELETE", "/api/account", {}),
            ("POST", "/api/positions", {"json": {"ticker": "OLDTAB", "shares": 1, "avg_cost": 1}}),
            ("GET", "/api/byok/NVDA/report", {"headers": key}),
            ("POST", "/api/byok/NVDA/synthesis", {"headers": key, "json": {"report": "r"}}),
            ("POST", "/api/model-court/NVDA", {"headers": key})):
        check(f"the first person's page is refused: {method} {path}",
              ask(method, path, pat, **kw), (401, "session_changed"))
    check("...before any AI was asked", prompts, [])
    check("...and nothing was changed", sorted(browser.get("/api/positions").json()["positions"]),
          ["NVDA"])
    check("the page of the person signed in works", ask("GET", "/api/byok/NVDA/report", quinn, headers=key)[0], 200)
    check("...and carries their own holding", len(prompts) == 1 and "777" in prompts[0])
    check("a caller that is not a page is not asked", ask("GET", "/api/portfolio", None)[0], 200)
    check("the old page may still ask who is signed in",
          (ask("GET", "/api/session", pat)[0], page()), (200, quinn))
    browser.delete("/api/session")
    check("a page whose session is gone is told that instead",
          ask("GET", "/api/portfolio", quinn), (401, "session_expired"))
    check("...also where no session is needed", ask("GET", "/api/demo/NVDA", quinn),
          (401, "session_expired"))
    api._rate_limit_store.clear()
    made = browser.post("/api/session", json={"key": "harness-only-secret"},
                        headers={"X-Argus-Page": quinn}).json()
    check("unlocking says whose page it is now", made.get("page"), page())


def privacy(api, accounts, store):
    """/privacy is read by people with no account, and by whoever checks this site for Google."""
    from fastapi.testclient import TestClient
    from tools import google_login
    import tools.perplexity_research as research
    section("12. the privacy page")
    google_login.urllib.request.urlopen = fake = FakeGoogle()
    approve(store, "ruth@example.com")
    visitor, ruth = TestClient(api.app), TestClient(api.app)
    sign_in(ruth, fake, "g-ruth", "ruth@example.com", "Ruth")

    def gone(*args, **kwargs):
        raise api.DatabaseUnavailable()

    check("a signed-out visitor can read it", visitor.get("/privacy").status_code, 200)
    real = store.txn, store._connect
    store.txn = store._connect = gone
    try:
        check("the database really is away", ruth.get("/api/positions").status_code, 503)
        check("...and everybody can still read it",
              [who.get("/privacy").status_code for who in (visitor, ruth)], [200, 200])
    finally:
        store.txn, store._connect = real

    static = ROOT / "static"
    files = {p.relative_to(static).as_posix(): p.read_text(encoding="utf-8")
             for p in static.rglob("*") if p.suffix in (".html", ".js")}
    copy, views = files["js/copy.js"], files["js/views.js"]
    script = files.get("js/privacy.js", "")
    for name in ("ACCOUNT_PRIVACY", "PRIVACY_NOTE", "VISITOR_PRIVACY", "DISCLAIMER"):
        check(f"{name} is defined once",
              [f for f, text in files.items() for _ in re.findall(rf"\bconst {name}\b", text)],
              ["js/copy.js"])
        check(f"...and {name} is on the page", len(re.findall(rf"\b{name}\b", script)), 2)   # imported, used
    check("the page writes text, never markup", "innerHTML" in script or "insertAdjacent" in script, False)
    wording = re.findall(r"""'((?:[^'\\]|\\.){30,})'""", copy)
    check("no sentence of copy.js is written a second time",
          (len(wording) > 20, [(f, w) for f, text in files.items() if f != "js/copy.js"
                               for w in wording if w.strip() in text]), (True, []))

    def words(name):
        """What a constant in copy.js says, as one text, the lines it shares included."""
        found = re.search(rf"\bconst {name} =(.*?);\n", copy, re.S)
        parts = re.findall(r"""'((?:[^'\\]|\\.)*)'|\.\.\.([A-Z_]+)""", found[1]) if found else []
        return "".join(words(shared) if shared else text for text, shared in parts).replace("\\'", "'")

    for name, sentence in (
            ("ACCOUNT_PRIVACY", "If you delete your account, your account number goes into the server's log and "
                                "may reach the owner in a Telegram message, so that a restored backup does not "
                                "bring you back."),
            ("ACCOUNT_PRIVACY", "Copies in database backups are deleted within about 40 days."),
            ("ACCOUNT_PRIVACY", f"a cookie that keeps you signed in for up to {accounts.SESSION_DAYS} days"),
            ("ACCOUNT_PRIVACY", "your request is kept with your email, also while it waits for an answer"),
            ("ACCOUNT_PRIVACY", "the ticker and your question go to the AI provider whose key you use"),
            ("ACCOUNT_PRIVACY", "If you hold the ticker, your shares, average cost, stop, trim level, thesis and "
                                "sector for it go too."),
            ("ACCOUNT_PRIVACY", "If you only watch it, your note goes too."),
            ("ACCOUNT_PRIVACY", "POLITICIAN TRADES also sends the list of tickers you hold."),
            ("ACCOUNT_PRIVACY", "Model Court sends only the ticker and your question."),
            ("ACCOUNT_PRIVACY", "Your name, email and profile are not sent."),
            ("VISITOR_PRIVACY", "Unless you ask for access or unlock with a key, nothing about you is saved"),
            ("VISITOR_PRIVACY", "keeps when you signed in, what you used the key for and when, and the research "
                                "you ran"),
            ("VISITOR_PRIVACY", f"sets a sign-in cookie, for up to {store.SESSION_DAYS} days"),
            ("VISITOR_PRIVACY", "the ticker and your question go to the AI provider"),
            ("VISITOR_PRIVACY", "for each ticker, the last "
                                + re.search(r"const HIST_LIMIT = (\d+);", files["js/app.js"])[1]
                                + " verdicts made with your own AI key"),
            ("VISITOR_PRIVACY", "until you sign out, press CLEAR SAVED RESEARCH under BRING YOUR OWN KEY, or clear "
                                "your browser's data"),
            *((name, sentence) for name in ("ACCOUNT_PRIVACY", "VISITOR_PRIVACY") for sentence in (
                "If you use your own AI key, it is held in that browser tab, goes to this server with each "
                "request to be passed to the provider, and is not saved.",
                "The server's log keeps your internet address, the pages and tickers you open and any question "
                "you type for research",
                "It may also keep the type of browser you use.",
                "This server looks up tickers at Yahoo Finance, without your name or internet address."))):
        check(f"{name} says: {sentence[:48]}...", sentence in words(name))

    # What a customer's prompts hold, which the sentences above spell out.
    api._rate_limit_store.clear()
    ruth.post("/api/profile", json={"name": "RUTHNAME", "experience": "new", "risk": "aggressive",
                                    "horizon": "over5y", "sectors": ["RUTHTASTE"]})
    ruth.post("/api/positions", json={
        "ticker": "HELD", "shares": 7171, "avg_cost": 7272, "stop_loss": 7373, "trim_at": 7474,
        "buy_date": "2021-07-17", "thesis": "RUTHTHESIS", "sector": "RUTHSECTOR"})
    ruth.post("/api/positions", json={"ticker": "ELSE", "shares": 8181, "avg_cost": 8282, "thesis": "OTHERTHESIS"})
    ruth.post("/api/watchlist", json={"ticker": "SEEN", "note": "RUTHNOTE", "sector": "WATCHSECTOR"})
    sent = []
    research._call = lambda prompt, *a, **k: sent.append(prompt) or "stand-in reply"
    keys = {"X-Provider": "groq", "X-Provider-Key": "gsk_" + "r" * 40,
            "X-Perplexity-Key": "pplx-" + "r" * 40, "X-Gemini-Key": "AIza" + "r" * 35}
    private = {"shares": "7171", "average cost": "7272", "stop": "7373", "trim level": "7474",
               "thesis": "RUTHTHESIS", "sector": "RUTHSECTOR", "note": "RUTHNOTE", "question": "RUTHQUESTION",
               "other tickers": "ELSE", "another holding": "8181", "its cost": "8282", "its thesis": "OTHERTHESIS",
               "watched sector": "WATCHSECTOR", "buy date": "2021-07-17", "name": "RUTHNAME",
               "tastes": "RUTHTASTE", "email": "ruth@example.com"}

    def reached(method, path, **kw):
        """Which of Ruth's own things a run put in front of an AI."""
        sent.clear()
        api._rate_limit_store.clear()
        status = ruth.request(method, path, headers=keys, **kw).status_code
        text = "\n".join(sent)
        return status, bool(sent), {name for name, mark in private.items() if mark in text}

    held = {"shares", "average cost", "stop", "trim level", "thesis", "sector"}
    for stage, extra in (("report", {"question"}), ("context", set()), ("policy", {"other tickers"}),
                         ("patterns", set())):
        check(f"a ticker she holds, {stage}: what the AI gets",
              reached("GET", f"/api/byok/HELD/{stage}?question=RUTHQUESTION"), (200, True, held | extra))
    check("...and for the verdict", reached("POST", "/api/byok/HELD/synthesis", json={"report": "r"}),
          (200, True, held))
    check("a ticker she only watches: her note",
          reached("GET", "/api/byok/SEEN/context"), (200, True, {"note"}))
    check("Model Court gets the ticker and the question",
          reached("POST", "/api/model-court/HELD?question=RUTHQUESTION"), (200, True, {"question"}))
    check("the old promise about backups is gone", "expire later" in copy, False)

    before, profile = views.split("export async function renderProfile")
    check("the first screen and PROFILE link to it",
          ['href="/privacy"' in before, "'/privacy'" in profile], [True, True])
    # Both can sit over a run that was paid for, and leaving the page ends it.
    check("...in a new tab, because leaving the page ends a run and forgets an AI key",
          (re.findall(r'<a [^>]*href="/privacy"[^>]*>', before),
           re.findall(r"\{ href: '/privacy'[^}]*\}", profile)),
          (['<a class="ld-link" href="/privacy" target="_blank" rel="noopener">'],
           ["{ href: '/privacy', target: '_blank', rel: 'noopener' }"]))
    check("a sign-in stopped by the database is told what is known, and no more",
          re.search(r"\bwaking: +'(.*)',", views)[1],
          "ARGUS could not reach its database just now. Please sign in again in a few minutes.")


def report():
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    for name, got, want in FAIL:
        print(f"  FAIL {name}\n       got  {got!r}\n       want {want!r}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    main()
    sys.exit(report())
