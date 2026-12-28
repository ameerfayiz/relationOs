"""Telegram Mini App credential — pure, stdlib only, no DB, no network.

A Mini App page opened from the bot receives `initData` from Telegram: a
query string that Telegram signed with a key derived from the bot token. The
page sends it on every API call as

    Authorization: tma <initData>

and `verify_init_data` turns it into the caller's `Identity` — the SAME
`telegram:<user.id>` identity the bot sends as X-User-Id (invariant 15), so
the chat and the screen open one graph and there is no second login system.
Only a holder of the bot token can mint valid initData; the token never
leaves the server, and the page never holds the internal token.

Verification (core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app):
  secret = HMAC_SHA256(key="WebAppData", msg=bot_token)
  hash   = hex(HMAC_SHA256(key=secret, msg=data_check_string))
where data_check_string is every received field except `hash`, as
`key=value`, sorted by key, joined by newlines. Compared in constant time.
`auth_date` older than `max_age_s` (or from the future beyond clock skew)
is refused: initData is a bearer credential, so it must expire.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import pathlib
import time
import urllib.parse

from .db import Identity

AUTH_SCHEME = "tma"                  # Authorization: tma <initData>
PROVIDER = "telegram"                # the bot's identity namespace
INIT_DATA_MAX_AGE_S = 24 * 3600      # a day, then the page must be reopened
CLOCK_SKEW_S = 300                   # an auth_date this far ahead is tolerated
MAX_INIT_DATA = 4096                 # Telegram's is well under; refuse junk early

# The page itself: index.html + app.js + app.css, served by the server at
# /app. Three files rather than one, so the Content-Security-Policy can forbid
# inline script outright.
STATIC_DIR = pathlib.Path(__file__).with_name("webapp")

# Headers every page file is served with. Names and facts are user-typed, so
# the page renders them as text only — and the policy forbids inline script,
# plugins, framing by anyone but Telegram's web client, and talking to any
# origin but this server (plus Telegram's own script). A photo is fetched with
# the credential like everything else and shown from the page's own memory
# (`blob:`): an <img> could not send one.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self' https://telegram.org; "
        "style-src 'self'; connect-src 'self'; img-src 'self' data: blob:; "
        "base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'self' https://web.telegram.org"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


def check_string(fields: dict[str, str]) -> str:
    """The data_check_string Telegram signs: every field but `hash`."""
    return "\n".join(f"{k}={fields[k]}" for k in sorted(fields) if k != "hash")


def sign(fields: dict[str, str], bot_token: str) -> str:
    """The hash Telegram computes for `fields` — what verification compares
    against (and how tests mint initData)."""
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, check_string(fields).encode(),
                    hashlib.sha256).hexdigest()


def verify_init_data(init_data: str, bot_token: str, now: float | None = None,
                     max_age_s: int = INIT_DATA_MAX_AGE_S) -> Identity:
    """The verified caller of a Mini App request, or ValueError saying why
    not. Never logs or echoes the credential."""
    if not bot_token:
        raise ValueError("the Mini App is not configured on this server")
    if not init_data or len(init_data) > MAX_INIT_DATA:
        raise ValueError("missing or oversized initData")
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True,
                                       strict_parsing=True)
    except ValueError:
        raise ValueError("malformed initData") from None
    fields = dict(pairs)
    if len(fields) != len(pairs):        # a repeated key: which one was signed?
        raise ValueError("malformed initData")
    given = fields.get("hash", "")
    if not hmac.compare_digest(given.encode(), sign(fields, bot_token).encode()):
        raise ValueError("initData signature does not verify")
    try:
        auth_date = int(fields["auth_date"])
        user = json.loads(fields["user"])
        uid = user["id"]
    except (KeyError, ValueError, TypeError):
        raise ValueError("initData carries no user") from None
    if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
        raise ValueError("initData carries no user")
    now = time.time() if now is None else now
    if auth_date > now + CLOCK_SKEW_S or now - auth_date > max_age_s:
        raise ValueError("initData expired — reopen the app")
    return Identity(PROVIDER, str(uid))
