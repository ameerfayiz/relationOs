"""The save-ack is a write-receipt (Phase 5 / ARCH-5).

A note writes more than facts — gifts, edges, contacts and declared aliases all
carry the same note. The old ack read only `fact` rows, so a saved gift looked
lost (B6) and a note that saved only a gift/alias rendered the CLAUDE.md-mocked
"saved 0 fact(s):" (B8). The receipt reports the FULL write set of the note
(facts/gifts/edges/contacts from source_note_id — invariant 2 provenance — plus
the declared aliases the ingest applied), and an empty set says so honestly.

Each case reconstructs the exact 2026-07-19 Telegram trace failure:
  B6  "Got disha a silk scarf for the birthday" ack'd "saved 1 fact: [Disha]
      has a birthday" — the gift row was invisible.
  B8  "Heading into shopping now" rendered "saved 0 fact(s):".
  B9  the aamir/ameer name correction showed no 🚫 supersession line.
  B10 with two Arjuns in context, answers said bare "Arjun".
"""
from __future__ import annotations

import json

from relation_os.answer import PROMPT
from relation_os.correct import RuleCorrector
from relation_os.extract import EntityOut, Extraction, FactOut
from relation_os.llm_extract import LLMExtractor
from relation_os.telegram_bot import Bot
from relation_os.config import Config
from tests.conftest import make_engine


class MapExtractor:
    """Transcript-keyed LLM stand-in — robust to a note being re-extracted."""

    def __init__(self, mapping: dict[str, Extraction]):
        self.mapping = mapping

    def extract(self, transcript, note_ts):
        import copy
        for key, ext in self.mapping.items():
            if key in transcript:
                return copy.deepcopy(ext)
        return Extraction()


def _mock_llm(extractor, payload: dict):
    extractor._call = lambda _p: json.dumps(payload)


def _bot():
    return Bot(Config())


# --------------------------------------------------------------------------- #
# B6 — a saved gift is named in the receipt, not swallowed by the fact count
# --------------------------------------------------------------------------- #

_SCARF = {
    "entities": [{"mention": "Disha", "kind": "person"}],
    "facts": [{"person": "Disha", "text": "has a birthday", "category": "fam",
               "event_date": None, "event_time": None, "recurrence": None}],
    "open_loops": [], "edges": [], "contacts": [],
    "gifts": [{"person": "Disha", "item": "silk scarf", "direction": "given",
               "occasion": "birthday", "event_date": None}],
}


def test_b6_note_writeset_reports_the_gift():
    ex = LLMExtractor(provider="groq", api_key="x")
    _mock_llm(ex, _SCARF)
    eng = make_engine(extractor=ex)
    res = eng.defer_or_ingest("Got disha a silk scarf for the birthday")
    ws = eng.note_writeset(res["note_id"], res.get("applied_aliases", []))
    assert any("silk scarf" in g["item"] for g in ws["gifts"]), \
        "the saved gift must be in the write set, not invisible"
    assert any("Disha" == g["canonical_name"] for g in ws["gifts"])


def test_b6_notes_endpoint_and_bot_ack_name_the_gift(tmp_path, monkeypatch):
    """End-to-end through the real HTTP path: the /notes response carries the
    gift, and the bot ack built from that response names it. Grammar mode keeps
    it deterministic (no LLM), exercising the same server->engine->receipt wiring
    the live scarf note took."""
    from fastapi.testclient import TestClient
    from relation_os.server import create_app
    from tests.conftest import tenant_headers
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    resp = c.post("/v1/notes", json={"text": "person: Disha; gift: silk scarf"},
                  headers=h).json()
    assert any("silk scarf" in g["item"] for g in resp["gifts"])
    ack = _bot()._render_note(resp).text
    assert "🎁" in ack and "silk scarf" in ack
    assert "saved 0" not in ack


def test_b6_bot_ack_names_the_gift():
    r = {"note_id": 1, "pending_confirms": [], "pending_references": [],
         "facts": [{"canonical_name": "Disha", "text": "has a birthday",
                    "event_date": None, "event_time": None}],
         "gifts": [{"canonical_name": "Disha", "item": "silk scarf",
                    "direction": "given", "occasion": "birthday",
                    "event_date": None}],
         "edges": [], "contacts": [], "aliases": []}
    ack = _bot()._render_note(r).text
    assert "🎁" in ack and "silk scarf" in ack


# --------------------------------------------------------------------------- #
# B8 — an empty write set says so, never "saved 0 fact(s):"
# --------------------------------------------------------------------------- #

def test_b8_empty_write_set_is_not_saved_zero_facts():
    r = {"note_id": 1, "pending_confirms": [], "pending_references": [],
         "facts": [], "gifts": [], "edges": [], "contacts": [], "aliases": []}
    ack = _bot()._render_note(r).text
    assert "saved 0" not in ack
    assert "nothing worth saving" in ack


def test_parking_still_asks_not_reports_nothing():
    """A parked note has written nothing YET, on purpose — it must still read as
    a question, never as an empty save."""
    r = {"note_id": 1, "pending_confirms": [], "facts": [], "gifts": [],
         "edges": [], "contacts": [], "aliases": [],
         "pending_references": [{"id": 1, "reference": "Arjun", "kind": "person",
                                 "allow_new": True, "candidates": [],
                                 "suspected_new": False, "pronoun": False,
                                 "conflict": None}]}
    ack = _bot()._render_note(r).text
    assert "hold on" in ack and "nothing worth saving" not in ack


# --------------------------------------------------------------------------- #
# edge / contact / alias receipt completeness
# --------------------------------------------------------------------------- #

def test_edge_and_contact_receipt_from_provenance():
    eng = make_engine()      # RuleExtractor / grammar mode
    res = eng.defer_or_ingest(
        "person: Rashid; edge: Rashid flatmate user; contact: phone 98765")
    ws = eng.note_writeset(res["note_id"], res.get("applied_aliases", []))
    assert any(e["relation"] == "flatmate" for e in ws["edges"])
    assert any(c["value"] == "98765" for c in ws["contacts"])

    ack = _bot()._render_note({"note_id": res["note_id"], "pending_confirms": [],
                               "pending_references": [], **ws}).text
    assert "↔" in ack and "flatmate" in ack
    assert "98765" in ack


def test_declared_alias_receipt_and_promotion_is_not_echoed():
    """A declared nickname ("shootu") is reported as an alias; a role-placeholder
    promotion ("Arjun's daughter is Nisha" — where the node's name BECOMES the
    alias) is not echoed as "Nisha also means Nisha"."""
    eng = make_engine(extractor=MapExtractor({
        "shootu": Extraction(entities=[EntityOut("Sahal")],
                             aliases={"Sahal": ["shootu"]}),
    }))
    res = eng.defer_or_ingest("everyone calls the photographer sahal 'shootu'")
    ws = eng.note_writeset(res["note_id"], res.get("applied_aliases", []))
    assert any(a["alias"] == "shootu" and a["canonical_name"] == "Sahal"
               for a in ws["aliases"])
    ack = _bot()._render_note({"note_id": res["note_id"], "pending_confirms": [],
                               "pending_references": [], **ws}).text
    assert "✎" in ack and "shootu" in ack


# --------------------------------------------------------------------------- #
# B9 — the aamir/ameer name correction supersedes and renders a 🚫 line
# --------------------------------------------------------------------------- #

def _self_name(alias: str, text: str) -> Extraction:
    return Extraction(entities=[EntityOut("user")], aliases={"user": [alias]},
                      facts=[FactOut("user", text, "pre")])


def test_b9_name_correction_supersedes_and_renders_forgot():
    from relation_os.db import SELF_ID
    eng = make_engine(extractor=MapExtractor({
        "Ameer": _self_name("Ameer", "name is Ameer"),
        "aamir": _self_name("aamir", "name is aamir"),
    }))
    eng.ingest("My name is Ameer")
    old = eng.con.execute(
        "SELECT id FROM fact WHERE tenant_id=? AND text='name is Ameer'",
        (eng.tenant_id,)).fetchone()["id"]

    r = RuleCorrector(eng).apply("actually my name is aamir")
    assert old in r.retracted_facts, "the old name fact must be superseded"
    assert eng.con.execute("SELECT status FROM fact WHERE id=?",
                           (old,)).fetchone()[0] == "stale"

    # The bot renders a visible retraction line — a silent miss is now a missing
    # 🚫, which is the whole point of the receipt work.
    rendered = _bot()._render_correction({
        "facts": [{"canonical_name": "me", "text": "name is aamir",
                   "event_date": None, "event_time": None}],
        "retracted_facts": [{"id": old, "text": "name is Ameer"}],
        "retracted_edges": [], "pending_retractions": [],
        "reattributed": None, "hint": None})
    assert "🚫" in rendered and "name is Ameer" in rendered


# --------------------------------------------------------------------------- #
# B10 — the synthesis prompt disambiguates same-named people in prose
# --------------------------------------------------------------------------- #

def test_b10_prompt_carries_the_namesake_disambiguation_rule():
    low = PROMPT.lower()
    assert "same" in low and "name" in low
    # The rule must instruct qualifying each same-named mention distinctively.
    assert "share the same name" in low or "same canonical name" in low
    assert "distinguish" in low or "tell them apart" in low or "which one" in low
