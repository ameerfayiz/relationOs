from relation_os.answer import Synthesizer
from relation_os.cli import slice_person_id
from relation_os.extract import (EdgeOut, EntityOut, Extraction, FactOut,
                                 FactParticipantOut, RuleExtractor)
from relation_os.llm import LLMClient
from tests.conftest import make_engine


def _id(e, name):
    return e.con.execute(
        "SELECT p.id FROM person p JOIN alias a ON a.person_id=p.id "
        "WHERE p.tenant_id=? AND a.name=?", (e.tenant_id, name)).fetchone()["id"]


def test_shared_fact_is_visible_from_every_participant():
    e = make_engine()
    e.ingest(
        "Abhijith married Archana on June 23, 2025",
        extraction=Extraction(
            entities=[EntityOut("Abhijith"), EntityOut("Archana")],
            facts=[FactOut(
                "Abhijith", "married on June 23, 2025", "fam",
                event_date="2025-06-23", recurrence="yearly",
                participants=[FactParticipantOut("Archana", "spouse")],
                relation="spouse")],
            edges=[EdgeOut("Abhijith", "spouse", "Archana")],
        ))

    abhijith, archana = _id(e, "Abhijith"), _id(e, "Archana")
    fact_id = e.con.execute("SELECT id FROM fact").fetchone()["id"]
    participants = e.con.execute(
        "SELECT person_id, role FROM fact_participant WHERE fact_id=? ORDER BY person_id",
        (fact_id,)).fetchall()
    assert [(r["person_id"], r["role"]) for r in participants] == [
        (abhijith, "subject"), (archana, "spouse")]

    # The same row (not a copied fact) ranks in each participant's memory.
    assert [f["id"] for _, f in e.briefing_by_id(archana)] == [fact_id]
    ctx = slice_person_id(e, archana)
    assert "married on June 23, 2025 @2025-06-23" in ctx
    assert "shared with:P2(Archana) as spouse" in slice_person_id(e, abhijith)


def test_shared_event_can_include_people_and_non_people():
    e = make_engine()
    e.ingest(
        "Disha and Aravind attended the Kochi meetup",
        extraction=Extraction(
            entities=[EntityOut("Disha"), EntityOut("Aravind"),
                      EntityOut("Kochi meetup", "event")],
            facts=[FactOut(
                "Disha", "attended the Kochi meetup", "evt",
                event_date="2026-07-14",
                participants=[FactParticipantOut("Aravind", "attendee"),
                              FactParticipantOut("Kochi meetup", "event")])],
        ))

    aravind, meetup = _id(e, "Aravind"), _id(e, "Kochi meetup")
    assert e.briefing_by_id(aravind)[0][1]["text"] == "attended the Kochi meetup"
    assert e.briefing_by_id(meetup)[0][1]["text"] == "attended the Kochi meetup"


class MarriageDateExtractor:
    """Models a dated relationship assertion with an omitted spouse."""

    def extract(self, transcript, note_ts):
        return Extraction(facts=[FactOut(
            "Abhijith", "married on June 23, 2025", "fam",
            event_date="2025-06-23", relation="spouse")])


def _spouse_graph(e, *spouses):
    entities = [EntityOut("Abhijith")] + [EntityOut(name) for name in spouses]
    edges = [EdgeOut("Abhijith", "spouse", name) for name in spouses]
    e.ingest("seed", extraction=Extraction(entities=entities, edges=edges))


def test_omitted_shared_participant_uses_unique_known_relationship():
    e = make_engine(extractor=MarriageDateExtractor())
    _spouse_graph(e, "Archana")

    result = e.defer_or_ingest("Abhijith married on June 23, 2025")
    assert result["pending_reference"] is None
    archana = _id(e, "Archana")
    fact = e.con.execute("SELECT id FROM fact WHERE text LIKE 'married on%'").fetchone()
    participant_ids = {
        r["person_id"] for r in e.con.execute(
            "SELECT person_id FROM fact_participant WHERE fact_id=?", (fact["id"],))}
    assert archana in participant_ids


def test_ambiguous_shared_participant_requires_reference_confirmation():
    e = make_engine(extractor=MarriageDateExtractor())
    _spouse_graph(e, "Archana", "Riya")
    archana, riya = _id(e, "Archana"), _id(e, "Riya")

    result = e.defer_or_ingest("Abhijith married on June 23, 2025")
    ref = result["pending_reference"]
    assert ref is not None
    assert ref.candidate_ids == [archana, riya]
    assert e.con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 0

    result = e.select_reference(ref.id, archana)
    assert result["pending_reference"] is None
    fact = e.con.execute("SELECT id FROM fact").fetchone()
    participant_ids = {
        r["person_id"] for r in e.con.execute(
            "SELECT person_id FROM fact_participant WHERE fact_id=?", (fact["id"],))}
    assert archana in participant_ids and riya not in participant_ids


def test_llm_extractor_parses_shared_participants_and_marriage_relation():
    from relation_os.llm_extract import LLMExtractor

    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda prompt: """{
      "entities": [{"mention":"Abhijith","kind":"person","aliases":[]},
                   {"mention":"Archana","kind":"person","aliases":[]}],
      "facts": [{"person":"Abhijith","text":"married on June 23, 2025",
                 "category":"fam","event_date":"2025-06-23",
                 "event_time":null,"recurrence":"yearly",
                 "participants":[{"person":"Archana","role":"spouse"}],
                 "relation":"spouse"}],
      "open_loops": [], "edges": [], "contacts": [], "gifts": []
    }"""
    fact = ex.extract("Abhijith married Archana on June 23, 2025", 0).facts[0]
    assert fact.relation == "spouse"
    assert [(p.person, p.role) for p in fact.participants] == [("Archana", "spouse")]


def test_rule_grammar_supports_shared_event_participants():
    e = make_engine()
    e.ingest(
        "person: Disha; evt: lunch at cafe @2026-07-14 | with: Aravind (attendee), cafe")
    aravind = _id(e, "Aravind")
    assert e.briefing_by_id(aravind)[0][1]["text"] == "lunch at cafe"
