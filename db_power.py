"""
db_power.py — optional "sleep when idle, wake on demand" control for the
Cloud SQL instance behind ARGUS.

OFF by default. Nothing here does anything unless BOTH are set:
    DB_AUTOSLEEP=1
    DB_AUTOSLEEP_INSTANCE=<project>:<region>:<instance>   (Cloud SQL connection name)

Why it exists: a Cloud SQL micro instance bills for every hour it is running,
whether or not anyone is using ARGUS. Stopping it between visits removes the
compute charge (storage is still billed). The price is a 2-3 minute wait on
the first visit after a quiet period.

How it works
    * "Stopped" in Cloud SQL means settings.activationPolicy == NEVER.
      "Running" means ALWAYS. This module flips that one setting through the
      Cloud SQL Admin API, authenticating as the Cloud Run service account via
      the metadata server. Stdlib only — no new dependency (same discipline as
      tools/notify.py and tools/gemini_native.py).
    * wake():  called when a request needs the database and it is unreachable.
    * sleep(): called by the idle check (POST /internal/idle-check, fired by
               Cloud Scheduler) once the database has been idle long enough.

Neither function ever raises into a request path: a failure to reach the
Admin API is logged and reported as False, and the caller still returns the
same "database is waking" answer, which the browser simply retries.

Untested here against the real Admin API (no credentials in the dev
sandbox) — verify_db_power.py exercises every decision with the HTTP layer
faked. The first live wake/sleep cycle is the real test.
"""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

_METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/token"
)
_ADMIN_BASE = "https://sqladmin.googleapis.com/sql/v1beta4"
_HTTP_TIMEOUT = 8          # seconds, per call — this runs inside a request
_WAKE_COOLDOWN = 20.0      # seconds between wake attempts from one process
_RETRY_AFTER = 15          # what the browser is told to wait between retries

MIN_IDLE_MINUTES = 5
MAX_IDLE_MINUTES = 24 * 60


class DatabaseUnavailable(Exception):
    """The database is asleep or still starting. Never a bug — the caller
    answers 503 and the browser retries. Lives here, not in store_postgres,
    so api.py can name it without importing the Postgres driver."""

    def __init__(self, message: str = "database is waking up",
                 retry_after: int = _RETRY_AFTER):
        super().__init__(message)
        self.retry_after = retry_after


class DatabaseUnreachable(DatabaseUnavailable):
    """DB_LAZY_START mode: the database does not answer, and nothing here can
    start it. A subclass, so every `except DatabaseUnavailable: raise` lets it
    through too."""

    def __init__(self):
        super().__init__("database cannot be reached", retry_after=60)


# ── Configuration ─────────────────────────────────────────────────────────

def _instance() -> tuple[str, str] | None:
    """(project, instance) parsed from the connection name, or None."""
    parts = (os.getenv("DB_AUTOSLEEP_INSTANCE") or "").strip().split(":")
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[2]


def enabled() -> bool:
    return os.getenv("DB_AUTOSLEEP") == "1" and _instance() is not None


def idle_minutes() -> int:
    try:
        n = int(os.getenv("DB_IDLE_MINUTES") or 30)
    except ValueError:
        n = 30
    return max(MIN_IDLE_MINUTES, min(MAX_IDLE_MINUTES, n))


# ── Admin API plumbing ────────────────────────────────────────────────────

_token_lock = threading.Lock()
_token: tuple[str, float] | None = None   # (access_token, expires_at monotonic)


def _access_token() -> str:
    global _token
    with _token_lock:
        if _token and time.monotonic() < _token[1] - 60:
            return _token[0]
        req = urllib.request.Request(_METADATA_TOKEN_URL,
                                     headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as r:
            data = json.load(r)
        _token = (data["access_token"],
                  time.monotonic() + float(data.get("expires_in", 300)))
        return _token[0]


def _admin(method: str, body: dict | None = None) -> dict:
    """One call to the instance resource. Raises RuntimeError carrying only
    the HTTP status — never a token, never a response body."""
    inst = _instance()
    if inst is None:
        raise RuntimeError("DB_AUTOSLEEP_INSTANCE is not set")
    project, name = inst
    url = f"{_ADMIN_BASE}/projects/{project}/instances/{name}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": f"Bearer {_access_token()}",
                 "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Cloud SQL Admin API returned HTTP {exc.code}") from None


def policy() -> str | None:
    """'ALWAYS' (running / starting) or 'NEVER' (stopped), or None if unknown."""
    try:
        return (_admin("GET").get("settings") or {}).get("activationPolicy")
    except Exception as exc:  # noqa: BLE001 — informational, never raises
        logger.warning("db_power: could not read instance state (%s)", exc)
        return None


def _set_policy(target: str) -> bool:
    """Flip activationPolicy to `target` if it is not already. True when the
    instance is (now) in the requested state."""
    try:
        for attempt in (1, 2):
            inst = _admin("GET")
            settings = inst.get("settings") or {}
            if settings.get("activationPolicy") == target:
                return True
            body = {"settings": {"activationPolicy": target}}
            # The Admin API wants the settings version it last saw so two
            # writers cannot silently overwrite each other.
            if settings.get("settingsVersion") is not None:
                body["settings"]["settingsVersion"] = settings["settingsVersion"]
            try:
                _admin("PATCH", body)
                return True
            except RuntimeError as exc:
                if attempt == 2 or "HTTP 409" not in str(exc):
                    raise
        return False
    except Exception as exc:  # noqa: BLE001
        logger.error("db_power: could not set activationPolicy=%s (%s)", target, exc)
        return False


# ── Wake / sleep ──────────────────────────────────────────────────────────

_wake_lock = threading.Lock()
_last_wake = 0.0


def request_wake() -> bool:
    """Ask Cloud SQL to start. Synchronous on purpose: Cloud Run throttles CPU
    once a response is sent, so a background thread could be frozen before the
    API call lands. Cooldown-limited so a burst of retrying browsers makes one
    API call, not fifty. Returns True if a start was requested or already
    under way."""
    global _last_wake
    if not enabled():
        return False
    with _wake_lock:
        now = time.monotonic()
        if _last_wake and now - _last_wake < _WAKE_COOLDOWN:
            return True
        _last_wake = now
    ok = _set_policy("ALWAYS")
    if ok:
        logger.info("db_power: database start requested")
    return ok


def sleep_now() -> bool:
    """Ask Cloud SQL to stop."""
    if not enabled():
        return False
    ok = _set_policy("NEVER")
    if ok:
        logger.info("db_power: database stop requested")
    return ok


def decide_idle(last_active_epoch: float | None, db_uptime_seconds: float | None,
                now_epoch: float, minutes: int) -> str:
    """Pure decision, split out so it can be tested without any I/O.

    Returns 'stop' only when BOTH hold:
      * nobody has used the database for `minutes`, AND
      * the database itself has been up for at least `minutes`.
    The second clause is the guard against a race: right after a wake the
    stored last-activity time is hours old, and without it an idle check that
    lands before the visitor's first retry would put the database straight
    back to sleep.
    """
    if last_active_epoch is None or db_uptime_seconds is None:
        return "keep"          # no evidence of idleness — never guess
    window = minutes * 60
    if now_epoch - last_active_epoch < window:
        return "keep"
    if db_uptime_seconds < window:
        return "keep"
    return "stop"
