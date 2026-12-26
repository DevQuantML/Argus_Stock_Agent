"""tools/google_login.py — "Continue with Google", standard library only.

The browser goes to Google and comes back with a one-time code. This module
swaps the code for an ID token directly with Google over HTTPS, so the token's
signature needs no separate check (OpenID Connect Core 3.1.3.7, rule 6). Every
other rule is checked: issuer, audience, expiry, nonce, verified email.

Google's tokens are read once and dropped. Nothing here logs a code, a token,
the client secret or an email address.
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple

logger = logging.getLogger(__name__)

_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
_TIMEOUT_S = 10
_CLOCK_SKEW_S = 60


class Identity(NamedTuple):
    sub: str       # Google's permanent id for the person
    email: str     # verified by Google
    name: str


class SignInError(Exception):
    """The sign-in cannot be trusted or completed. Safe to log."""


def base_url() -> str:
    """This site's own address, from PUBLIC_BASE_URL, or "" when unusable.

    Set by the operator rather than read off the request: Google sends people
    back only to an address registered with it, and one site can answer on
    several (Cloud Run gives a service two).
    """
    url = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "testserver")
    ok = (parts.scheme == "https" or (parts.scheme == "http" and local)) and parts.netloc and not parts.path
    return url if ok else ""


def enabled() -> bool:
    return bool(os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET") and base_url())


def redirect_uri() -> str:
    return base_url() + "/auth/google/callback"


def start() -> tuple[str, str]:
    """(where to send the browser, what to remember in its cookie)."""
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    query = urllib.parse.urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    })
    return f"{_AUTH_URL}?{query}", ".".join((state, nonce, verifier))


def finish(code: str, state: str, flow: str) -> Identity:
    """Turn Google's reply into a person, or raise SignInError."""
    parts = (flow or "").split(".")
    if len(parts) != 3 or not all(parts):
        raise SignInError("no sign-in in progress in this browser")
    want_state, nonce, verifier = parts
    if not hmac.compare_digest((state or "").encode(), want_state.encode()):
        raise SignInError("state mismatch")
    if not code:
        raise SignInError("no code from Google")

    claims = _claims(_exchange(code, verifier).get("id_token"))
    if claims.get("iss") not in _ISSUERS:
        raise SignInError("unexpected issuer")
    if claims.get("aud") != os.environ["GOOGLE_CLIENT_ID"]:
        raise SignInError("token is for another application")
    try:
        expired = float(claims.get("exp")) + _CLOCK_SKEW_S < time.time()
    except (TypeError, ValueError):
        raise SignInError("token has no expiry") from None
    if expired:
        raise SignInError("token has expired")
    if not hmac.compare_digest(str(claims.get("nonce") or "").encode(), nonce.encode()):
        raise SignInError("nonce mismatch")
    if claims.get("email_verified") not in (True, "true"):
        raise SignInError("email is not verified")
    sub, email = str(claims.get("sub") or ""), str(claims.get("email") or "").strip()
    if not sub or "@" not in email:
        raise SignInError("token names no one")
    return Identity(sub, email, str(claims.get("name") or "").strip())


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _claims(id_token) -> dict:
    try:
        payload = str(id_token).split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, binascii.Error):
        raise SignInError("unreadable token") from None
    if not isinstance(claims, dict):
        raise SignInError("unreadable token")
    return claims


def _exchange(code: str, verifier: str) -> dict:
    body = urllib.parse.urlencode({
        "code": code,
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }).encode()
    request = urllib.request.Request(
        _TOKEN_URL, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as reply:
            data = json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        # Google's short code (invalid_client, redirect_uri_mismatch) is what
        # tells the operator which setting is wrong. Nothing else is kept.
        raise SignInError(f"Google refused the exchange: {_error_code(exc)}") from None
    except (OSError, ValueError) as exc:
        raise SignInError(f"could not reach Google ({type(exc).__name__})") from None
    return data if isinstance(data, dict) else {}


def _error_code(exc: urllib.error.HTTPError) -> str:
    try:
        code = str(json.loads(exc.read()).get("error"))
    except Exception:  # noqa: BLE001 — a reply we cannot read has no code
        code = ""
    return code if re.fullmatch(r"[a-z_]{1,40}", code) else f"HTTP {exc.code}"
