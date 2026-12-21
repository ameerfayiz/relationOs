"""App sign-in: the OIDC verifier (auth.py) and the session store (sessions.py).

The persona flows — a bot user linking the phone app, a lost phone, a
phishing link — are in test_messy_users.py; this file pins the two pure
pieces they rest on: what an ID token must be to sign anyone in, and how a
session lives, rotates and dies."""
import hashlib
import hmac
import json

import pytest

from relation_os import auth, db
from relation_os.sessions import (ACCESS_TTL_S, MAX_SESSIONS, REFRESH_TTL_S,
                                  SessionStore, clean_device)
from tests import oidc


@pytest.fixture
def provider(monkeypatch):
    p = oidc.Provider()
    monkeypatch.setattr(auth, "http_fetch", p.fetch)
    return p


@pytest.fixture
def verifier(provider):
    return auth.OIDCVerifier(auth.OIDC_PROVIDERS["google"], [oidc.CLIENT_ID])


# ---- what an ID token must be --------------------------------------------------

def test_a_google_token_signs_in_its_subject(verifier):
    assert verifier.verify(oidc.id_token("4242")) == db.Identity("google", "4242")


def test_an_audience_list_naming_this_app_is_accepted(verifier):
    tok = oidc.id_token("1", aud=["someone-else", oidc.CLIENT_ID])
    assert verifier.verify(tok).subject == "1"


def _hs256(signed: bytes) -> bytes:
    """The algorithm-confusion forgery: HMAC keyed with the PUBLIC key."""
    return hmac.new(oidc.N.to_bytes(256, "big"), signed, hashlib.sha256).digest()


@pytest.mark.parametrize("token,why", [
    (lambda: oidc.id_token(aud="another-app"), "another app"),
    (lambda: oidc.id_token(aud=["a", "b"]), "another app"),
    (lambda: oidc.id_token(aud=None), "another app"),
    (lambda: oidc.id_token(iss="https://evil.example"), "another issuer"),
    (lambda: oidc.id_token(exp=1000), "expired"),
    (lambda: oidc.id_token(iat=2 ** 40), "expired"),
    (lambda: oidc.id_token(exp=True), "lifetime"),
    (lambda: oidc.id_token(exp="soon"), "lifetime"),
    (lambda: oidc.id_token(sub=None), "no user"),
    (lambda: oidc.id_token(sub=" 12"), "no user"),
    (lambda: oidc.id_token(header={"alg": "none", "kid": oidc.KID}), "unsupported"),
    (lambda: oidc.id_token(header={"alg": "HS256", "kid": oidc.KID},
                           sign=_hs256), "unsupported"),
    (lambda: oidc.id_token(header={"alg": "RS256"}), "unsupported"),
    (lambda: oidc.id_token(header={"alg": "RS256", "kid": "rotated-away"}),
     "does not verify"),
    (lambda: oidc.id_token(sign=lambda m: oidc.rsa_sign(m + b"x")),
     "does not verify"),
    (lambda: oidc.id_token(sign=lambda m: b"\x00" * 256), "does not verify"),
    (lambda: oidc.id_token(sign=lambda m: b"\xff" * 300), "does not verify"),
    (lambda: "a.b", "malformed"),
    (lambda: "!!.e30.e30", "malformed"),
    (lambda: "W10.W10.e30", "malformed"),          # header/claims not objects
    (lambda: "x" * (auth.MAX_ID_TOKEN + 1), "oversized"),
    (lambda: "", "oversized"),
])
def test_a_token_that_is_not_a_sign_in_to_this_app_is_refused(verifier, token, why):
    with pytest.raises(auth.AuthError, match=why):
        verifier.verify(token())


def test_a_tampered_claim_breaks_the_signature(verifier):
    head, body, sig = oidc.id_token("1").split(".")
    forged = oidc.b64(json.dumps(oidc.claims("2")).encode())
    with pytest.raises(auth.AuthError, match="does not verify"):
        verifier.verify(f"{head}.{forged}.{sig}")


def test_a_weak_or_foreign_key_is_never_trusted():
    small = {"kty": "RSA", "kid": "k", "n": oidc.b64((2 ** 1023 + 1).to_bytes(128, "big")),
             "e": "AQAB"}
    assert auth.rsa_public_key(small) is None                    # < 2048 bits
    good = oidc.jwks()["keys"][0]
    assert auth.rsa_public_key(good) == (oidc.N, oidc.E)
    assert auth.rsa_public_key({**good, "kty": "EC"}) is None
    assert auth.rsa_public_key({**good, "use": "enc"}) is None
    assert auth.rsa_public_key({**good, "e": "Ag"}) is None      # e = 2


def test_keys_are_cached_for_the_providers_max_age(provider):
    now = [1000.0]
    keys = auth.KeySet("https://keys", clock=lambda: now[0])
    v = auth.OIDCVerifier(auth.OIDC_PROVIDERS["google"], [oidc.CLIENT_ID], keys)
    for _ in range(5):
        v.verify(oidc.id_token())
    assert provider.fetches == 1
    now[0] += 3601
    v.verify(oidc.id_token())
    assert provider.fetches == 2


def test_a_rotated_key_is_fetched_but_forged_kids_cannot_storm_the_provider(provider):
    now = [1000.0]
    keys = auth.KeySet("https://keys", clock=lambda: now[0])
    v = auth.OIDCVerifier(auth.OIDC_PROVIDERS["google"], [oidc.CLIENT_ID], keys)
    v.verify(oidc.id_token())
    for i in range(20):                     # a stream of made-up kids
        with pytest.raises(auth.AuthError):
            v.verify(oidc.id_token(header={"alg": "RS256", "kid": f"junk{i}"}))
    assert provider.fetches == 1            # within the minute: no refetch
    provider.keys = oidc.jwks(("rotated", oidc.N, oidc.E))
    now[0] += auth.JWKS_REFETCH_MIN_S
    tok = oidc.id_token(header={"alg": "RS256", "kid": "rotated"})
    assert v.verify(tok).provider == "google"
    assert provider.fetches == 2


def test_an_unreachable_or_garbled_key_set_is_unavailable_not_refused(provider):
    keys = auth.KeySet("https://keys")
    v = auth.OIDCVerifier(auth.OIDC_PROVIDERS["google"], [oidc.CLIENT_ID], keys)
    provider.down = True
    with pytest.raises(auth.KeysUnavailable):
        v.verify(oidc.id_token())
    provider.down = False
    provider.keys = {"nope": 1}
    with pytest.raises(auth.KeysUnavailable):
        v.verify(oidc.id_token())


def test_config_names_known_providers_and_real_client_ids():
    assert auth.verifiers({}) == {}
    assert auth.verifiers({"google": []}) == {}               # listed but off
    assert set(auth.verifiers({"google": [oidc.CLIENT_ID]})) == {"google"}
    for bad in ({"googel": ["x"]}, {"google": "x"}, {"google": [""]}, ["google"]):
        with pytest.raises(ValueError):
            auth.verifiers(bad)


def test_a_link_code_fits_a_telegram_deep_link_and_its_match_is_stable():
    import re
    code = auth.new_link_code()
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,59}", code)       # 64 - len("link_")
    assert auth.match_number(code) == auth.match_number(code)
    assert re.fullmatch(r"\d{4}", auth.match_number(code))


# ---- how a session lives and dies ---------------------------------------------

@pytest.fixture
def store():
    con = db.connect(":memory:")
    db.ensure_tenant(con, db.Identity("google", "1"))
    now = [10_000.0]
    s = SessionStore(con, clock=lambda: now[0])
    s.now = now
    return s


def test_a_session_signs_requests_until_its_access_token_lapses(store):
    t = store.create(db.Identity("google", "1"), "Pixel 8")
    assert store.authenticate(t.access_token).identity == db.Identity("google", "1")
    store.now[0] += ACCESS_TTL_S
    assert store.authenticate(t.access_token) is None
    assert store.authenticate(t.refresh_token) is None       # never a request token


def test_refresh_rotates_and_a_replayed_refresh_token_ends_the_session(store):
    t1 = store.create(db.Identity("google", "1"))
    t2 = store.refresh(t1.refresh_token)
    assert store.authenticate(t1.access_token) is None       # rotated away
    assert store.authenticate(t2.access_token) is not None
    assert store.refresh(t1.refresh_token) is None           # the stolen copy …
    assert store.authenticate(t2.access_token) is None       # … ends it for both
    assert store.refresh(t2.refresh_token) is None


def test_an_idle_session_lapses_and_refreshing_renews_it(store):
    t = store.create(db.Identity("google", "1"))
    store.now[0] += REFRESH_TTL_S - 1
    t = store.refresh(t.refresh_token)                       # still alive: renewed
    store.now[0] += REFRESH_TTL_S - 1
    assert store.refresh(t.refresh_token) is not None
    store.now[0] += REFRESH_TTL_S
    gone = store.refresh(store.create(db.Identity("google", "1")).refresh_token)
    assert gone is not None and len(store.of_tenant(1)) == 1  # lapsed one swept


def test_signing_in_again_and_again_keeps_a_bounded_device_list(store):
    first = store.create(db.Identity("google", "1"), "old phone")
    for i in range(MAX_SESSIONS + 5):
        store.now[0] += 1
        store.create(db.Identity("google", "1"), f"phone {i}")
    assert len(store.of_tenant(1)) == MAX_SESSIONS
    assert store.authenticate(first.access_token) is None    # the stalest ended


def test_only_hashes_of_the_secrets_are_stored(store):
    t = store.create(db.Identity("google", "1"))
    code, _ = store.start_link(t.session.id)
    dump = "\n".join(store.con.iterdump())
    for secret in (t.access_token, t.refresh_token, code):
        assert secret not in dump
        assert auth.token_hash(secret) in dump


def test_a_device_label_is_text_a_list_can_show():
    assert clean_device("  Pixel 8 ") == "Pixel 8"
    assert clean_device(None) == ""
    for bad in ("a\nb", "x" * 65, 7):
        with pytest.raises(ValueError):
            clean_device(bad)


def test_session_lookups_are_index_searches(store):
    plans = {
        "access": "SELECT * FROM auth_session WHERE access_hash='x'",
        "refresh": "SELECT * FROM auth_session WHERE refresh_hash='x'",
        "reuse": "SELECT id FROM auth_session WHERE prev_refresh_hash='x'",
        "link": "SELECT * FROM auth_session WHERE link_hash='x'",
    }
    for name, sql in plans.items():
        detail = " ".join(r[3] for r in store.con.execute(f"EXPLAIN QUERY PLAN {sql}"))
        assert "SEARCH" in detail and "SCAN" not in detail, (name, detail)
