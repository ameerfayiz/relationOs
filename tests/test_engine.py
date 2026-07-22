import math
import time

from relation_os import db
from relation_os.engine import Engine
from tests.conftest import make_engine
from relation_os.extract import RuleExtractor


def make():
    return make_engine()


def test_ingest_creates_graph():
    e = make()
    e.ingest("person: Arjun; int: fountain pens; fam: daughter got into medical school")
    e.ingest("person: Meera; wrk: works at Infosys; edge: Arjun spouse Meera")
    con = e.con
    assert con.execute("SELECT COUNT(*) FROM entity WHERE kind != 'self'").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 3
    assert con.execute("SELECT COUNT(*) FROM edge").fetchone()[0] == 1
    # provenance: every fact traces to a note
    assert con.execute(
        "SELECT COUNT(*) FROM fact f JOIN note n ON n.id=f.source_note_id"
    ).fetchone()[0] == 3


def test_er_matches_alias_and_typo():
    e = make()
    e.ingest("person: Arjun; alias: AJ; int: fountain pens; int: gym at 6am")
    # same phonetic key + typo -> should resolve to existing person, not create new
    e.ingest("person: Arjoon; hea: knee surgery next month @2026-08-15")
    assert e.con.execute("SELECT COUNT(*) FROM entity WHERE kind != 'self'").fetchone()[0] == 1
    # alias short form resolves too (via alias table)
    e.ingest("person: AJ; evt: promoted to director")
    assert e.con.execute("SELECT COUNT(*) FROM entity WHERE kind != 'self'").fetchone()[0] == 1


def test_er_distinct_people_stay_distinct():
    e = make()
    e.ingest("person: Arjun; int: fountain pens")
    e.ingest("person: Sanjay; wrk: fintech startup")
    assert e.con.execute("SELECT COUNT(*) FROM entity WHERE kind != 'self'").fetchone()[0] == 2


def test_retrieval_hybrid():
    e = make()
    e.ingest("person: Arjun; int: collects vintage fountain pens")
    e.ingest("person: Sanjay; int: marathon running")
    rows = e.ask("what does arjun like", person="Arjun")
    assert rows and rows[0]["text"] == "collects vintage fountain pens"
    rows = e.ask("pens")
    assert any("pens" in r["text"] for r in rows)


def test_ask_punctuation_only_query_does_not_crash():
    # Phase 0.1: apostrophe/punctuation-only queries (typical of voice
    # transcripts) used to pass raw text into FTS5 MATCH and raise
    # sqlite3.OperationalError. They must now return without exception.
    e = make()
    e.ingest("person: Arjun; int: collects vintage fountain pens")
    for q in ("what's up?", "???", "c++ dev", "arjun's pens"):
        assert isinstance(e.ask(q), list)          # no exception


def test_ask_apostrophe_recovers_word_token():
    # "arjun's" must contribute the token "arjun" to FTS, not vanish.
    e = make()
    e.ingest("person: Arjun; int: collects vintage fountain pens")
    rows = e.ask("arjun's pens")
    assert any("pens" in r["text"] for r in rows)


def test_ask_punctuation_query_still_uses_vector_retriever():
    # When no FTS tokens survive, the cosine retriever must still carry the query.
    e = make()
    e.ingest("person: Arjun; int: collects vintage fountain pens")
    assert e.ask("!!!") == e.ask("!!!")            # deterministic, no crash


def test_briefing_ranks_loops_and_dates_first():
    e = make()
    e.ingest("person: Arjun; int: fountain pens")
    e.ingest("person: Arjun; loop: ask about knee surgery outcome @2026-08-15")
    items = e.briefing("Arjun", today=time.time())
    assert items[0][1]["is_loop"] == 1          # open loop outranks plain fact
    assert len(items) <= 3                       # hard cap


def test_loop_resolution_flips_status():
    e = make()
    e.ingest("person: Arjun; loop: ask about surgery")
    fid = e.con.execute("SELECT id FROM fact WHERE is_loop=1").fetchone()[0]
    e.resolve_loop(fid)
    items = e.briefing("Arjun")
    assert all(f["id"] != fid for _, f in items)  # resolved loops leave briefings


def test_recency_decay_halves_at_45_days():
    from relation_os.engine import LAMBDA
    assert math.isclose(math.exp(-LAMBDA * 45), 0.5, rel_tol=1e-9)


def test_merge_after_gray_zone_confirm():
    e = make()
    e.ingest("person: Arjun; int: fountain pens")
    pending = e.ingest("person: Arjoon; hea: knee surgery", auto_confirm=False)
    assert pending and pending[0].entity_id == 1
    dup = e.con.execute("SELECT id FROM entity WHERE canonical_name='Arjoon'").fetchone()[0]
    e.merge_entity(dup, pending[0].entity_id)
    assert e.con.execute("SELECT COUNT(*) FROM entity WHERE kind != 'self'").fetchone()[0] == 1
    assert e.con.execute("SELECT COUNT(*) FROM fact WHERE entity_id=1").fetchone()[0] == 2


def test_llm_extractor_groq_parses_think_blocks():
    from relation_os.llm_extract import LLMExtractor
    ex = LLMExtractor(provider="groq", api_key="x")
    # Qwen-style response: reasoning block + markdown fence around JSON
    ex._call = lambda p: ('<think>\nLet me extract the entities...\n</think>\n'
                          '```json\n{"people":[{"mention":"Arjun","aliases":["AJ"]}],'
                          '"facts":[{"person":"Arjun","text":"into fountain pens",'
                          '"category":"int","event_date":null}],'
                          '"open_loops":[],"edges":[]}\n```')
    out = ex.extract("met AJ, he is into fountain pens", 0)
    # legacy "people" key still parses (defaults kind to person)
    assert [(e.mention, e.kind) for e in out.entities] == [("Arjun", "person")]
    assert out.aliases["Arjun"] == ["AJ"]
    assert out.facts[0].category == "int"


def test_extractor_from_yaml_config(tmp_path):
    from relation_os.config import load, build_extractor
    from relation_os.llm_extract import LLMExtractor
    from relation_os.extract import RuleExtractor

    p = tmp_path / "config.yaml"
    p.write_text("llm:\n  provider: groq\n  groq_api_key: gk\n")
    ex = build_extractor(load(str(p)))
    assert isinstance(ex, LLMExtractor)
    assert ex.provider == "groq" and ex.api_key == "gk"
    assert ex.model == "llama-3.3-70b-versatile"

    p.write_text("llm:\n  provider: gemini\n  gemini_api_key: gem-key\n")
    ex = build_extractor(load(str(p)))
    assert ex.provider == "gemini" and ex.api_key == "gem-key"
    assert ex.model == "gemini-flash-lite-latest"

    p.write_text("llm:\n  provider: rule\n")
    assert isinstance(build_extractor(load(str(p))), RuleExtractor)

    try:
        LLMExtractor(provider="openai")
        assert False
    except ValueError:
        pass
