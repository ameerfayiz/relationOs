"""App sign-in credentials — pure, stdlib only, no DB.

An app (the phone, later anything that is not the bot or the Mini App) proves
who its user is ONCE, with an OpenID Connect ID token from an identity
provider ("Sign in with Google"), and the server answers with a session of its
own (`sessions.SessionStore`). This module is the first half: it turns an ID
token into the caller's `Identity(provider, sub)` — OIDC's issuer + subject,
exactly what `tenant_identity` stores — or refuses it.

Verification (OpenID Connect Core §3.1.3.7):
  - the token is a JWS: base64url(header).base64url(claims).base64url(sig),
    `alg` RS256 and nothing else (no `none`, no HMAC — the classic
    algorithm-confusion hole), signed by a key the provider publishes at its
    JWKS URL under the header's `kid`;
  - `iss` is the provider's issuer, `aud` names one of THIS deployment's OAuth
    client ids (a token minted for another app is not a sign-in to this one),
    `exp` has not passed and `iat` is not from the future (CLOCK_SKEW_S),
    `sub` is the user.
RSASSA-PKCS1-v1_5 is checked by re-encoding the expected block and comparing
whole (RFC 8017 §8.2.2), never by parsing the decrypted one — parsing is where
signature-forgery bugs live. Keys under MIN_RSA_BITS are refused.

A provider is a row in OIDC_PROVIDERS (issuer, JWKS URL); which of them a
deployment accepts, and for which client ids, is config (`auth.oidc_clients`).
A new provider is a new row, never a branch at a call site.

The keys are fetched over the network (KeySet, cached for the max-age the
provider sends) — invariant 5 names this egress, and invariant 16 keeps it
outside the DB lock: verification runs before the server takes the lock.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .db import Identity

BEARER = "bearer"                    # Authorization: Bearer <access token>
MAX_ID_TOKEN = 8192                  # Google's are ~1 KB; refuse junk early
CLOCK_SKEW_S = 300                   # an iat this far ahead is tolerated
MIN_RSA_BITS = 2048
JWKS_TIMEOUT_S = 10
JWKS_DEFAULT_MAX_AGE_S = 3600        # when the provider sends no Cache-Control
JWKS_REFETCH_MIN_S = 60              # an unknown kid refetches at most this often
# DER prefix of DigestInfo for SHA-256 (RFC 8017 §9.2, note 1).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class AuthError(ValueError):
    """The credential is refused (the server's 401). Never echoes it."""


class KeysUnavailable(RuntimeError):
    """The provider's signing keys cannot be fetched now (the server's 503):
    the token may be fine, this server just cannot check it yet."""


@dataclass(frozen=True)
class OIDCProvider:
    """An OpenID Connect identity provider: the `Identity.provider` name its
    users get, the issuer values its tokens carry, where its keys live."""
    name: str
    issuers: tuple[str, ...]
    jwks_url: str


OIDC_PROVIDERS: dict[str, OIDCProvider] = {
    "google": OIDCProvider(
        "google", ("https://accounts.google.com", "accounts.google.com"),
        "https://www.googleapis.com/oauth2/v3/certs"),
}


def _b64url(part: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]*", part):
        raise AuthError("malformed token")
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def http_fetch(url: str) -> tuple[bytes, int | None]:
    """GET `url` → (body, Cache-Control max-age or None). The one network call
    of this module; tests replace it."""
    try:
        with urllib.request.urlopen(url, timeout=JWKS_TIMEOUT_S) as resp:
            body = resp.read(1 << 20)
            cache = resp.headers.get("Cache-Control", "")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise KeysUnavailable(f"cannot fetch signing keys: {exc}") from None
    m = re.search(r"max-age=(\d+)", cache)
    return body, int(m.group(1)) if m else None


def rsa_public_key(jwk: dict) -> tuple[int, int] | None:
    """(n, e) of an RS256 signing key in a JWKS, or None for any other key."""
    if jwk.get("kty") != "RSA" or jwk.get("alg", "RS256") != "RS256" \
            or jwk.get("use", "sig") != "sig":
        return None
    try:
        n = int.from_bytes(_b64url(jwk["n"]), "big")
        e = int.from_bytes(_b64url(jwk["e"]), "big")
    except (KeyError, TypeError, AuthError, ValueError):
        return None
    if n.bit_length() < MIN_RSA_BITS or e < 3 or e % 2 == 0:
        return None
    return n, e


def rsa_verify(key: tuple[int, int], message: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 with SHA-256: re-encode what the signature must
    decrypt to and compare the whole block (RFC 8017 §8.2.2)."""
    n, e = key
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    t = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(pow(s, e, n).to_bytes(k, "big"), expected)


class KeySet:
    """One provider's published signing keys, fetched on first use and kept
    for the max-age the provider sends. A token signed under a kid not in the
    set refetches once (keys rotate), at most every JWKS_REFETCH_MIN_S — a
    stream of forged kids cannot turn the server into a fetch loop."""

    def __init__(self, url: str, clock=time.time):
        self.url = url
        self.clock = clock
        self._keys: dict[str, tuple[int, int]] = {}
        self._expires = 0.0
        self._fetched = float("-inf")
        self._mutex = threading.Lock()

    def key(self, kid: str) -> tuple[int, int] | None:
        with self._mutex:
            now = self.clock()
            stale = now >= self._expires
            unknown = kid not in self._keys \
                and now - self._fetched >= JWKS_REFETCH_MIN_S
            if stale or unknown:
                self._refresh(now)
            return self._keys.get(kid)

    def _refresh(self, now: float) -> None:
        body, max_age = http_fetch(self.url)
        try:
            jwks = json.loads(body)
            keys = {k["kid"]: key for k in jwks["keys"]
                    if isinstance(k, dict) and isinstance(k.get("kid"), str)
                    and (key := rsa_public_key(k))}
        except (ValueError, KeyError, TypeError):
            raise KeysUnavailable("the provider's key set is malformed") from None
        self._keys, self._fetched = keys, now
        self._expires = now + (max_age if max_age is not None
                               else JWKS_DEFAULT_MAX_AGE_S)


class OIDCVerifier:
    """Turns one provider's ID token into the caller's Identity."""

    def __init__(self, provider: OIDCProvider, audiences, keys: KeySet | None = None):
        self.provider = provider
        self.audiences = frozenset(audiences)
        if not self.audiences:
            raise ValueError(f"{provider.name}: no OAuth client ids configured")
        self.keys = keys or KeySet(provider.jwks_url)

    def verify(self, token: str, now: float | None = None) -> Identity:
        if not isinstance(token, str) or not token or len(token) > MAX_ID_TOKEN:
            raise AuthError("missing or oversized ID token")
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError("malformed token")
        try:
            header = json.loads(_b64url(parts[0]))
            claims = json.loads(_b64url(parts[1]))
            signature = _b64url(parts[2])
        except (ValueError, TypeError):
            raise AuthError("malformed token") from None
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise AuthError("malformed token")
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise AuthError("unsupported token signature")
        key = self.keys.key(header["kid"])
        if key is None or not rsa_verify(
                key, f"{parts[0]}.{parts[1]}".encode(), signature):
            raise AuthError("token signature does not verify")
        now = time.time() if now is None else now
        if claims.get("iss") not in self.provider.issuers:
            raise AuthError("token is from another issuer")
        aud = claims.get("aud")
        auds = {aud} if isinstance(aud, str) else set(aud) if isinstance(aud, list) else set()
        if not auds & self.audiences:
            raise AuthError("token was issued for another app")
        exp, iat = claims.get("exp"), claims.get("iat")
        if not _number(exp) or not _number(iat):
            raise AuthError("token carries no lifetime")
        if now >= exp or iat > now + CLOCK_SKEW_S:
            raise AuthError("token expired — sign in again")
        sub = claims.get("sub")
        try:
            return Identity(self.provider.name, sub)
        except ValueError:
            raise AuthError("token carries no user") from None


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def verifiers(oidc_clients: dict[str, list[str]]) -> dict[str, OIDCVerifier]:
    """The providers a deployment accepts (config `auth.oidc_clients`:
    provider → its OAuth client ids). ValueError names an unknown provider or
    a malformed list, so a typo fails the start, never a sign-in."""
    if not isinstance(oidc_clients, dict):
        raise ValueError("auth.oidc_clients must map a provider to client ids")
    out = {}
    for name, ids in oidc_clients.items():
        if name not in OIDC_PROVIDERS:
            raise ValueError(f"auth.oidc_clients: unknown provider {name!r}; "
                             f"known: {sorted(OIDC_PROVIDERS)}")
        if not isinstance(ids, list) or not all(
                isinstance(i, str) and i.strip() for i in ids):
            raise ValueError(f"auth.oidc_clients.{name} must be a list of "
                             f"OAuth client ids")
        if ids:
            out[name] = OIDCVerifier(OIDC_PROVIDERS[name], ids)
    return out


# ---- session secrets -----------------------------------------------------------
# Opaque random tokens. Only their hashes are stored (`token_hash`): a copy of
# the DB file signs nobody in. 256 random bits need no slow hash.
ACCESS_PREFIX = "rosa_"              # prefixes let secret scanners spot a leak
REFRESH_PREFIX = "rosr_"
LINK_CODE_BYTES = 18                 # 24 url-safe chars: fits Telegram's /start


def new_secret(prefix: str = "") -> str:
    return prefix + secrets.token_urlsafe(32)


def new_link_code() -> str:
    """A one-time account-link code. Url-safe characters only, so it rides a
    Telegram deep link (t.me/<bot>?start=link_<code>, [A-Za-z0-9_-]{1,64})."""
    return secrets.token_urlsafe(LINK_CODE_BYTES)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def match_number(code: str) -> str:
    """Four digits both the app and the bot show for one link code, so the
    user can see the request they confirm is the one their own phone made
    (a link someone else sent them shows a number their phone does not)."""
    digest = hashlib.sha256(b"relation-os link\x00" + code.encode()).digest()
    return f"{int.from_bytes(digest[:4], 'big') % 10000:04d}"
