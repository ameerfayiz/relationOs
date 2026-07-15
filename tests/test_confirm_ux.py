"""Pins the confirm-chip UX: a chip must be answerable without reading the DB.

The live failure: the bot printed "'Zoho' may be person #4 → /confirm 7 4".
Two defects — the id pair identifies nothing a human can recognise, and #4 was
an ORG (Zohi), not a person. ER was right; the chip was lying about the kind.
"""
import secondbrain.telegram_bot as tb
from fastapi.testclient import TestClient

from secondbrain import db
from secondbrain.config import Config
from secondbrain.engine import Engine
from tests.conftest import make_engine, tenant_headers
from secondbrain.extract import RuleExtractor
from secondbrain.server import create_app
from secondbrain.telegram_bot import Bot, Reply, describe


def test_describe_entity_gives_a_recognisable_hint():
    e = make_engine()
    e.ingest("org: Zohi; wrk: Doshak works here")
    e.ingest("person: Riswan; fam: was a hostelmate of user")
    zohi = e.con.execute("SELECT id FROM person WHERE kind='org'").fetchone()[0]
    ris = e.con.execute(
        "SELECT id FROM person WHERE canonical_name='Riswan'").fetchone()[0]

    d = e.describe_entity(zohi)
    assert d["kind"] == "org" and d["name"] == "Zohi"
    assert "Doshak" in d["hint"]              # the distinguishing fact

    assert e.describe_entity(ris)["kind"] == "person"
    assert "hostelmate" in e.describe_entity(ris)["hint"]


def test_describe_entity_falls_back_to_a_relationship():
    """An entity with no facts is still identifiable by who it's linked to."""
    e = make_engine()
    e.ingest("person: Aravind; org: MACE; edge: Aravind studied_at MACE")
    mace = e.con.execute("SELECT id FROM person WHERE kind='org'").fetchone()[0]
    d = e.describe_entity(mace)
    assert d["hint"] and "Aravind" in d["hint"]


def test_describe_label_names_the_kind_for_non_people():
    """The live bug: an org was announced as 'person #4'."""
    assert describe({"name": "Zohi", "kind": "org", "hint": "Doshak works here"}) \
        == "Zohi (org, Doshak works here)"
    # a person is not labelled 'person' — that's just noise
    assert describe({"name": "Riswan", "kind": "person", "hint": "hostelmate"}) \
        == "Riswan (hostelmate)"
    assert describe({"name": "X", "kind": "person", "hint": None}) == "X"


def test_server_confirm_chip_carries_identity(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/notes", json={"text": "org: Zohi; wrk: Doshak works here"}, headers=h)
    r = c.post("/notes", json={"text": "org: Zoho; wrk: Sreedar Vembu is CEO"},
               headers=h).json()
    chip = r["pending_confirms"][0]
    assert chip["target"]["kind"] == "org"        # not "person"
    assert chip["target"]["name"] == "Zohi"
    assert chip["target"]["hint"]                 # something recognisable
    assert chip["dup"]["name"] == "Zoho"


def test_bot_renders_confirm_as_tappable_buttons(monkeypatch):
    """No more '/confirm 7 4': the chip is a button naming what it will merge."""
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "note", "facts": [],
        "pending_confirms": [{
            "mention": "Zoho", "person_id": 4, "dup_id": 7, "p": 0.66,
            "target": {"id": 4, "name": "Zohi", "kind": "org",
                       "hint": "Doshak works here"},
            "dup": {"id": 7, "name": "Zoho", "kind": "org", "hint": None}}]})
    reply = Bot(Config()).handle(1, "Doshak knows Sreedar Vembu", user_id=1)

    assert isinstance(reply, Reply)
    assert "Zohi (org, Doshak works here)" in reply.text
    merge, keep = reply.buttons[0]
    assert merge["callback_data"] == "m:7:4"      # dup -> target
    assert keep["callback_data"] == "k:7"
    assert len(merge["text"]) <= 64               # Telegram button-text cap


def test_bot_renders_reference_choices_one_per_row(monkeypatch):
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "note", "facts": [], "pending_confirms": [],
        "pending_references": [{
            "id": 12, "reference": "Disha",
            "candidates": [
                {"id": 4, "name": "Disha", "kind": "person", "hint": "your spouse"},
                {"id": 9, "name": "Disha", "kind": "person", "hint": "works at Zoho"},
            ],
        }]})
    reply = Bot(Config()).handle(1, "Disha's father has a brother", user_id=1)

    assert isinstance(reply, Reply)
    assert "Which Disha did you mean?" in reply.text
    assert reply.buttons == [
        [{"text": "• Disha (your spouse)", "callback_data": "r:12:4"}],
        [{"text": "• Disha (works at Zoho)", "callback_data": "r:12:9"}],
    ]


def test_callback_data_within_telegram_64_byte_cap():
    assert len("m:999999:999999".encode()) <= 64


def test_bot_handles_button_tap(monkeypatch):
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append((url, payload))
        return {"merged": 7, "into": 4}

    monkeypatch.setattr(tb, "_http", fake_http)
    bot = Bot(Config())

    out = bot.handle_callback({"id": "cq1", "data": "m:7:4", "from": {"id": 99}})
    assert "merged" in out
    assert any("answerCallbackQuery" in u for u, _ in calls)   # stop the spinner
    assert ("http://127.0.0.1:8321/confirm",
            {"dup_id": 7, "target_id": 4}) in calls

    calls.clear()
    out = bot.handle_callback({"id": "cq2", "data": "k:7", "from": {"id": 99}})
    assert "separate" in out
    assert not any("/confirm" in u for u, _ in calls)   # 'no' merges nothing


def test_bot_reference_choice_calls_server_and_renders_next_state(monkeypatch):
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append((url, payload))
        if "answerCallbackQuery" in url:
            return {}
        return {"facts": [{"canonical_name": "Sameer", "text": "is a pharmacist"}],
                "pending_confirms": [], "pending_references": []}

    monkeypatch.setattr(tb, "_http", fake_http)
    out = Bot(Config()).handle_callback(
        {"id": "cq1", "data": "r:12:4", "from": {"id": 99}})
    assert isinstance(out, Reply)
    assert "pharmacist" in out.text
    assert ("http://127.0.0.1:8321/references/12/select",
            {"candidate_id": 4}) in calls


def test_run_loop_no_longer_discards_button_taps(monkeypatch):
    """The loop used to skip every callback_query, so buttons could never work."""
    sent = []

    class Stop(Exception):
        pass

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates" in url:
            if sent:
                raise Stop()
            return {"result": [{"update_id": 1, "callback_query": {
                "id": "cq1", "data": "k:7", "from": {"id": 99},
                "message": {"chat": {"id": 555}}}}]}
        if "answerCallbackQuery" in url:
            return {}
        sent.append(payload)
        return {}

    monkeypatch.setattr(tb, "_http", fake_http)
    bot = Bot(Config())
    try:
        bot.run()
    except Stop:
        pass
    assert sent and sent[0]["chat_id"] == 555      # the tap produced a reply
