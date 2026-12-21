"""Phase 4.1: proactive briefing push. The server computes what's coming due
(dated facts + open loops, yearly by nearest occurrence, capped at 3 per person)
and dedups per fact per local day; the bot renders and pushes."""
import time
from datetime import date, timedelta

from fastapi.testclient import TestClient

import relation_os.telegram_bot as tb
from relation_os.config import BriefingConfig, Config
from relation_os.server import create_app
from tests.conftest import make_engine, tenant_headers


def test_due_briefings_picks_upcoming_and_caps_at_three():
    e = make_engine()
    ts = time.time()
    today = e.today_date(ts)

    def at(days):
        return (today + timedelta(days=days)).isoformat()

    e.ingest(f"person: Arjun; hea: knee surgery @{at(2)}")     # due (<=3)
    e.ingest(f"person: Arjun; evt: conference @{at(10)}")      # too far
    e.ingest(f"person: Arjun; wrk: review @{at(1)}")
    e.ingest(f"person: Arjun; int: gym @{at(0)}")              # today
    e.ingest(f"person: Arjun; pre: dinner @{at(3)}")           # 4th due -> capped out

    due = [d.as_dict() for d in e.due_items(within_days=3, now=ts)]
    arjun = next(d for d in due if d["entity"] == "Arjun")
    texts = [f["text"] for f in arjun["briefing"]]
    assert len(arjun["briefing"]) == 3                         # invariant 4 hard cap
    assert "conference" not in " ".join(texts)                 # 10 days out excluded
    assert arjun["briefing"][0]["days_until"] == 0             # soonest first


def test_due_briefings_yearly_uses_nearest_occurrence():
    e = make_engine()
    ts = time.time()
    tomorrow = e.today_date(ts) + timedelta(days=1)
    bday = f"2000-{tomorrow.month:02d}-{tomorrow.day:02d}"     # years ago, recurs yearly
    e.ingest(f"person: Meera; fam: birthday @{bday} !yearly")
    due = [d.as_dict() for d in e.due_items(within_days=3, now=ts)]
    meera = next(d for d in due if d["entity"] == "Meera")
    assert meera["briefing"][0]["days_until"] == 1             # nearest occurrence, not 25 years


def test_a_lease_is_granted_once_per_day():
    e = make_engine()
    e.ingest("person: Arjun; hea: surgery @2026-07-17")
    fid = e.con.execute("SELECT id FROM fact").fetchone()["id"]
    first = e._lease("date", "2026-07-16", fact_id=fid, now=1000.0)
    assert first is not None                                    # first push
    e.ack_notifications([first], now=1001.0)
    assert e._lease("date", "2026-07-16", fact_id=fid, now=5000.0) is None
    assert e._lease("date", "2026-07-17", fact_id=fid, now=5000.0)  # a new day


def _seed_due(c, h):
    due_date = (date.today() + timedelta(days=1)).isoformat()
    c.post("/v1/notes", json={"text": f"person: Arjun; hea: surgery @{due_date}"},
           headers=h)


# Pushes open at any hour: these tests are about the ledger, not the clock.
ALWAYS = BriefingConfig(hour=0, quiet_start=0, quiet_end=0)


def test_get_due_briefings_is_a_pure_read(tmp_path):
    """The manual peek must never consume that day's proactive push."""
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"),
                                     briefing=ALWAYS)))
    h = tenant_headers()
    _seed_due(c, h)
    first = c.get("/v1/due-briefings", headers=h).json()["due"]
    assert first and first[0]["entity"] == "Arjun"
    assert first[0]["briefing"][0]["text"] == "surgery"
    # repeatable: no recording, so the same read returns the same thing
    assert c.get("/v1/due-briefings", headers=h).json()["due"] == first
    # and the push is still available afterwards
    assert c.post("/v1/due-briefings/claim", headers=h).json()["due"]


def test_claim_due_briefings_dedups_within_a_day(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"),
                                     briefing=ALWAYS)))
    h = tenant_headers()
    _seed_due(c, h)
    first = c.post("/v1/due-briefings/claim", headers=h).json()["due"]
    assert first and first[0]["entity"] == "Arjun"
    c.post("/v1/notifications/ack", json={"ids": first[0]["ledger_ids"]},
           headers=h)
    # a second claim the same day returns nothing (already notified)
    assert c.post("/v1/due-briefings/claim", headers=h).json()["due"] == []
    # but the pure read still shows it
    assert c.get("/v1/due-briefings", headers=h).json()["due"]


def test_bot_push_due_briefings_claims_and_sends(monkeypatch):
    sent, calls = [], []

    def fake_http(method, url, payload=None, headers=None):
        calls.append((method, url))
        return {"due": [{"entity_id": 1, "entity": "Arjun", "briefing": [
            {"fact_id": 5, "text": "knee surgery", "is_loop": False,
             "days_until": 1, "event_date": "2026-07-17", "event_time": None}]}]}

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.Bot, "send",
                        lambda self, chat, text: sent.append((chat, text)))
    n = tb.Bot(Config()).push_due_briefings(999)
    assert n == 1
    # pushing CLAIMS (records), it does not use the pure read
    assert calls[0][0] == "POST" and calls[0][1].endswith("/due-briefings/claim")
    chat, text = sent[0]
    assert chat == 999                        # chat_id == user_id for private chats
    text = text.text                          # a Reply: the push carries chips
    assert "Arjun" in text and "knee surgery" in text and "in 1 day" in text


def test_bot_briefings_command_uses_the_pure_read(monkeypatch):
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append((method, url))
        return {"due": [{"entity_id": 1, "entity": "Arjun", "briefing": [
            {"fact_id": 5, "text": "knee surgery", "is_loop": True,
             "days_until": 0, "event_date": "2026-07-16", "event_time": None}]}]}

    monkeypatch.setattr(tb, "_http", fake_http)
    out = tb.Bot(Config()).handle(1, "/briefings", user_id=1).text
    assert calls[0][0] == "GET" and calls[0][1].endswith("/due-briefings")
    assert "Arjun" in out and "knee surgery" in out and "today" in out


def test_open_signup_bot_pushes_to_every_tenant(monkeypatch):
    """A hosted bot serves everyone (empty allow-list). It used to push to
    nobody — the loop iterated the allow-list. The roster now comes from the
    server, fetched with the bot's own credential, and one user's failure
    (blocked the bot) never stops the others."""
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append((method, url, headers))
        if "/tenants/push-roster" in url:
            return {"provider": "telegram", "subjects": ["111", "222", "333"]}
        if headers["X-User-Id"] == "telegram:222":
            raise RuntimeError("Forbidden: bot was blocked by the user")
        return {"due": [{"entity_id": 1, "entity": "Arjun", "briefing": [
            {"fact_id": 5, "text": "knee surgery", "is_loop": False,
             "days_until": 1, "event_date": "2026-07-17", "event_time": None}]}]}

    sent = []
    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.Bot, "send", lambda self, chat, text: sent.append(chat))
    cfg = Config()
    cfg.server.internal_token = "t" * 32
    assert tb.Bot(cfg).push_all_due() == 2
    assert sent == [111, 333]
    roster_call = calls[0]
    assert roster_call[1].endswith("/v1/tenants/push-roster?provider=telegram&due=true")
    assert roster_call[2] == {"X-Internal-Token": "t" * 32}   # no tenant identity


def test_allow_list_narrows_the_due_roster(monkeypatch):
    """An allow-listed bot used to claim for every listed user every cycle,
    due or not. It now asks the server who is due, like an open bot, and the
    allow-list only narrows that: a listed user with nothing due costs no
    claim, an unlisted one is never pushed to."""
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append(url)
        if "/tenants/push-roster" in url:
            return {"provider": "telegram", "subjects": ["42", "77"]}
        return {"due": []}

    monkeypatch.setattr(tb, "_http", fake_http)
    cfg = Config()
    cfg.telegram.allowed_user_ids = [42, 43]
    tb.Bot(cfg).push_all_due()
    assert calls[0].endswith("/tenants/push-roster?provider=telegram&due=true")
    assert calls[1:] == ["http://127.0.0.1:8321/v1/due-briefings/claim"]
