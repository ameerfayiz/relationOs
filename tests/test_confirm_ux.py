"""Pins the confirm-chip UX: a chip must be answerable without reading the DB.

The live failure: the bot printed "'Zoho' may be person #4 → /confirm 7 4".
Two defects — the id pair identifies nothing a human can recognise, and #4 was
an ORG (Zohi), not a person. ER was right; the chip was lying about the kind.
"""
import relation_os.telegram_bot as tb
from fastapi.testclient import TestClient

from relation_os import db
from relation_os.config import Config
from relation_os.engine import Engine
from tests.conftest import make_engine, tenant_headers
from relation_os.extract import RuleExtractor
from relation_os.server import create_app
from relation_os.telegram_bot import Bot, Reply, describe


def test_describe_entity_gives_a_recognisable_hint():
    e = make_engine()
    e.ingest("org: Zohi; wrk: Doshak works here")
    e.ingest("person: Riswan; fam: was a hostelmate of user")
    zohi = e.con.execute("SELECT id FROM entity WHERE kind='org'").fetchone()[0]
    ris = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Riswan'").fetchone()[0]

    d = e.describe_entity(zohi)
    assert d["kind"] == "org" and d["name"] == "Zohi"
    assert "Doshak" in d["hint"]              # the distinguishing fact

    assert e.describe_entity(ris)["kind"] == "person"
    assert "hostelmate" in e.describe_entity(ris)["hint"]


def test_describe_entity_falls_back_to_a_relationship():
    """An entity with no facts is still identifiable by who it's linked to."""
    e = make_engine()
    e.ingest("person: Aravind; org: MACE; edge: Aravind studied_at MACE")
    mace = e.con.execute("SELECT id FROM entity WHERE kind='org'").fetchone()[0]
    d = e.describe_entity(mace)
    assert d["hint"] and "Aravind" in d["hint"]


def test_describe_entity_prefers_a_fact_over_generic_knows():
    """A bare "knows" self-edge is true of nearly everyone, so "your knows"
    neither reads well nor tells two duplicates apart — a real fact wins."""
    e = make_engine()
    e.ingest("person: Sahal; int: photographer from Kochi; edge: user knows Sahal")
    sahal = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Sahal'").fetchone()[0]
    hint = e.describe_entity(sahal)["hint"]
    assert hint and "photographer" in hint
    assert "your knows" not in hint            # the generic relation yielded


def test_describe_entity_falls_back_to_generic_knows_as_last_resort():
    """When "knows" is genuinely all we hold — no facts, no other edge — a weak
    hint still beats None (the chip is only unrecognisable without any hint)."""
    e = make_engine()
    e.ingest("person: Ravi; edge: user knows Ravi")
    ravi = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Ravi'").fetchone()[0]
    assert e.describe_entity(ravi)["hint"] == "your knows"


def test_describe_label_names_the_kind_for_non_people():
    """The live bug: an org was announced as 'person #4'."""
    assert describe({"name": "Zohi", "kind": "org", "kind_word": "organisation", "hint": "Doshak works here"}) \
        == "Zohi (organisation, Doshak works here)"
    # a person is not labelled 'person' — that's just noise
    assert describe({"name": "Riswan", "kind": "person", "hint": "hostelmate"}) \
        == "Riswan (hostelmate)"
    assert describe({"name": "X", "kind": "person", "hint": None}) == "X"


def test_server_ask_carries_identity(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "org: Zohi; wrk: Doshak works here"}, headers=h)
    r = c.post("/v1/notes", json={"text": "org: Zoho; wrk: Sreedar Vembu is CEO"},
               headers=h).json()
    ref = r["pending_references"][0]
    assert ref["reference"] == "Zoho" and ref["kind"] == "org"
    target = ref["candidates"][0]
    assert target["kind"] == "org"                # not "person"
    assert target["name"] == "Zohi"
    assert target["hint"]                         # something recognisable
    assert ref["allow_new"] is True               # "no, Zoho is its own org"


def test_bot_renders_confirm_as_tappable_buttons(monkeypatch):
    """No more '/confirm 7 4': the chip is a button naming what it will merge."""
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "note", "facts": [],
        "pending_confirms": [{
            "mention": "Zoho", "entity_id": 4, "dup_id": 7, "p": 0.66,
            "target": {"id": 4, "name": "Zohi", "kind": "org", "kind_word": "organisation",
                       "hint": "Doshak works here"},
            "dup": {"id": 7, "name": "Zoho", "kind": "org", "kind_word": "organisation", "hint": None}}]})
    reply = Bot(Config()).handle(1, "Doshak knows Sreedar Vembu", user_id=1)

    assert isinstance(reply, Reply)
    assert "Zohi (organisation, Doshak works here)" in reply.text
    merge, keep = reply.buttons[0]
    assert merge["callback_data"] == "m:7:4"      # dup -> target
    assert keep["callback_data"] == "k:7"
    assert len(merge["text"]) <= 64               # Telegram button-text cap


def test_bot_renders_reference_choices_one_per_row(monkeypatch):
    """A role phrase can only mean someone already in the graph, so no
    'someone else' option: it would create a person called "Disha's father"."""
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "note", "facts": [], "pending_confirms": [],
        "pending_references": [{
            "id": 12, "reference": "Disha", "kind": "person", "allow_new": False,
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


def test_bot_offers_someone_else_for_a_named_mention(monkeypatch):
    """A named mention CAN be someone new — and that node is created only if
    this button is tapped, never speculatively when the question is asked."""
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "note", "facts": [], "pending_confirms": [],
        "pending_references": [{
            "id": 12, "reference": "Sahal", "kind": "person", "allow_new": True,
            "candidates": [
                {"id": 4, "name": "Ma Hst Sahal", "kind": "person", "hint": None},
                {"id": 9, "name": "CSIQ Sahal bro", "kind": "person", "hint": None},
            ],
        }]})
    reply = Bot(Config()).handle(1, "Sahal is in trivandrum", user_id=1)

    assert reply.buttons[:2] == [
        [{"text": "• Ma Hst Sahal", "callback_data": "r:12:4"}],
        [{"text": "• CSIQ Sahal bro", "callback_data": "r:12:9"}],
    ]
    new = reply.buttons[2][0]
    assert new["callback_data"] == "r:12:n"
    assert "someone else" in new["text"] and "Sahal" in new["text"]
    assert len(new["text"]) <= 64                 # Telegram button-text cap


def test_bot_someone_else_tap_sends_a_null_candidate(monkeypatch):
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append((url, payload))
        if "answerCallbackQuery" in url:
            return {}
        return {"facts": [{"canonical_name": "Sahal", "text": "is in trivandrum"}],
                "pending_confirms": [], "pending_references": []}

    monkeypatch.setattr(tb, "_http", fake_http)
    out = Bot(Config()).handle_callback(
        {"id": "cq1", "data": "r:12:n", "from": {"id": 99}})
    assert isinstance(out, Reply)
    assert ("http://127.0.0.1:8321/v1/references/12/select",
            {"candidate_id": None}) in calls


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
    assert ("http://127.0.0.1:8321/v1/confirm",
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
    assert ("http://127.0.0.1:8321/v1/references/12/select",
            {"candidate_id": 4}) in calls


def test_run_loop_no_longer_discards_button_taps(monkeypatch):
    """The loop used to skip every callback_query, so buttons could never work."""
    sent, polls = [], []

    class Stop(BaseException):          # poll-side loop exit; the pool joins workers
        pass

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates" in url:
            polls.append(1)
            if len(polls) > 1:         # exit once the tap has been dispatched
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
