"""A fake OpenID Connect provider for tests: mints ID tokens the way Google
does (RS256 JWS) with a TEST-ONLY RSA key that guards nothing, and serves its
JWKS through `auth.http_fetch`. No network, no third-party crypto: signing is
textbook RSA (`pow(m, d, n)`) over the PKCS#1 v1.5 block auth.rsa_verify
re-encodes."""
import base64
import hashlib
import json
import time

KID = "test-key-1"
CLIENT_ID = "app-client.apps.googleusercontent.com"
ISSUER = "https://accounts.google.com"
# TEST-ONLY key (openssl genrsa 2048). Not a secret of anything.
N = int(
    "b1c039de0d9abf75fee35abd6eaccb2351b0c5bcb1910bcde22dfa90126ae376"
    "8a4923a197e43a257f157b0cbf4aac72b4690542ab2f970f3124ec6493425c7b"
    "1fca8044a04d99c84d4668d3cdb66eed009cb032a05599033cec814aa5821d64"
    "122c638d11cbdb326c0cd6f40462313a20a6e11db49e1da26c2c073b5aada297"
    "ae80a178ef843c24d30c8b2eb4ecad368c9811feb962440f49636579c5bf45f8"
    "2cd62212aac5ebbafbad55dbf5975457d2fa16f123201981eacdb058bfde674b"
    "7ed0e6a5caefd49aef3540fa97892766f351940da3ec5acc9d463a5cde1983e2"
    "d00d0fecf46e42a9fa65445390ba4c42c3407b26fd69afa359a9132924e9046d", 16)
D = int(
    "28353c27a1a65fa8f44533cd1a6a87890165fb54cb0478d5a554359f78b99dd1"
    "d5a4b5c7c0ab6b64845acbef44ca9f7d81806eb031abef513a9e1f955ad190d4"
    "1aa2b40417e1d2fed964ce231b36fac95bfcfe6a1837d04dbca8da67c27d096e"
    "c821fc9178468d94c30adeac259784ff89d7aa5a6af55961aa2dbfd221b0f6d0"
    "6cc605c86b4d03eda3f29765f803276820d408f781ff7cd7b37e9ea5320b83f5"
    "b5e87f67766e28664cc143bdf6a1c0fc7067b1551dd35339b7f9c6411c52235f"
    "224ccb1f97e1c05374670747fb267de4f1b7ceb934e23c47d9b9b959601d6bcf"
    "bc601ff7e7c9edc9a64d95cf40443cd69814b505848f0ccb1d099674ee07e5", 16)
E = 65537


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _int_b64(v: int) -> str:
    return b64(v.to_bytes((v.bit_length() + 7) // 8, "big"))


def rsa_sign(message: bytes, n: int = N, d: int = D) -> bytes:
    k = (n.bit_length() + 7) // 8
    t = bytes.fromhex("3031300d060960864801650304020105000420") \
        + hashlib.sha256(message).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def claims(sub="10769150350006150715113082367", **over) -> dict:
    now = int(time.time())
    out = {"iss": ISSUER, "aud": CLIENT_ID, "sub": sub, "iat": now - 10,
           "exp": now + 3600, "email": "someone@example.com"}
    out.update(over)
    return {k: v for k, v in out.items() if v is not None}


def id_token(sub="10769150350006150715113082367", header=None, sign=None,
             **over) -> str:
    head = b64(json.dumps(header or {"alg": "RS256", "kid": KID,
                                      "typ": "JWT"}).encode())
    body = b64(json.dumps(claims(sub, **over)).encode())
    signed = f"{head}.{body}".encode()
    sig = sign(signed) if sign else rsa_sign(signed)
    return f"{head}.{body}.{b64(sig)}"


def jwks(*keys) -> dict:
    keys = keys or ((KID, N, E),)
    return {"keys": [{"kty": "RSA", "alg": "RS256", "use": "sig", "kid": kid,
                       "n": _int_b64(n), "e": _int_b64(e)} for kid, n, e in keys]}


class Provider:
    """Stands in for the provider's JWKS endpoint: counts fetches, can go
    down, serves whatever key set the test gives it."""

    def __init__(self, max_age=3600):
        self.keys = jwks()
        self.max_age = max_age
        self.fetches = 0
        self.down = False
        self.lock = None             # set to the server lock to assert it is free

    def fetch(self, url):
        from relation_os import auth
        assert self.lock is None or not self.lock.locked(), \
            "the provider's keys were fetched under the DB lock"
        self.fetches += 1
        if self.down:
            raise auth.KeysUnavailable("provider unreachable")
        return json.dumps(self.keys).encode(), self.max_age
