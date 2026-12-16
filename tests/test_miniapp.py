"""The Mini App credential (`miniapp.verify_init_data`) — pure, no server.

What it must hold: only initData signed with THIS bot's token verifies; any
edit to any field breaks it; it expires; and the identity it yields is the
bot's own `telegram:<id>` (one graph for the chat and the screen)."""
import json
import time
import urllib.parse

import pytest

from relation_os import miniapp
from relation_os.db import Identity

TOKEN = "123456:TEST-token"


def init_data(uid=7, token=TOKEN, auth_date=None, **extra) -> str:
    fields = {"auth_date": str(int(auth_date or time.time())), "query_id": "AAH",
              "user": json.dumps({"id": uid, "first_name": "Ann"}), **extra}
    fields["hash"] = miniapp.sign(fields, token)
    return urllib.parse.urlencode(fields)


def test_signed_init_data_is_the_bots_own_identity():
    assert miniapp.verify_init_data(init_data(7), TOKEN) == Identity("telegram", "7")


def test_the_signature_follows_telegrams_published_algorithm():
    """Recomputed independently from the documented steps, so `sign` cannot
    be wrong in the same way as the verifier."""
    import hashlib
    import hmac
    raw = init_data(9)
    fields = dict(urllib.parse.parse_qsl(raw))
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()) if k != "hash")
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    assert fields["hash"] == hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()


@pytest.mark.parametrize("tamper", [
    lambda raw: raw.replace("%22id%22%3A+7", "%22id%22%3A+8"),       # another user
    lambda raw: raw.replace("query_id=AAH", "query_id=AAX"),          # any field
    lambda raw: raw + "&extra=1",                                     # an added one
    lambda raw: raw.replace("hash=", "hash=0"),                       # the hash
])
def test_any_edit_breaks_the_signature(tamper):
    raw = init_data(7)
    edited = tamper(raw)
    assert edited != raw
    with pytest.raises(ValueError, match="signature"):
        miniapp.verify_init_data(edited, TOKEN)


def test_another_bots_init_data_does_not_verify():
    with pytest.raises(ValueError, match="signature"):
        miniapp.verify_init_data(init_data(7, token="999:OTHER"), TOKEN)


def test_init_data_expires_and_cannot_come_from_the_future():
    now = time.time()
    old = init_data(7, auth_date=now - miniapp.INIT_DATA_MAX_AGE_S - 60)
    ahead = init_data(7, auth_date=now + miniapp.CLOCK_SKEW_S + 60)
    fresh = init_data(7, auth_date=now - miniapp.INIT_DATA_MAX_AGE_S + 60)
    for raw in (old, ahead):
        with pytest.raises(ValueError, match="expired"):
            miniapp.verify_init_data(raw, TOKEN, now=now)
    assert miniapp.verify_init_data(fresh, TOKEN, now=now).subject == "7"


@pytest.mark.parametrize("raw", [
    "", "garbage", "a=1&a=2&hash=x", "x" * (miniapp.MAX_INIT_DATA + 1)])
def test_malformed_init_data_is_refused(raw):
    with pytest.raises(ValueError):
        miniapp.verify_init_data(raw, TOKEN)


@pytest.mark.parametrize("user", [None, "not json", '{"name": "x"}', '{"id": "7"}',
                                  '{"id": 0}', '{"id": true}'])
def test_a_signed_payload_without_a_real_user_is_refused(user):
    fields = {"auth_date": str(int(time.time()))}
    if user is not None:
        fields["user"] = user
    fields["hash"] = miniapp.sign(fields, TOKEN)
    with pytest.raises(ValueError, match="no user"):
        miniapp.verify_init_data(urllib.parse.urlencode(fields), TOKEN)


def test_without_a_bot_token_nothing_verifies():
    with pytest.raises(ValueError, match="not configured"):
        miniapp.verify_init_data(init_data(7, token=""), "")
