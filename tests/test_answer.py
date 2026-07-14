from secondbrain import db
from secondbrain.answer import Synthesizer
from secondbrain.engine import Engine
from secondbrain.extract import RuleExtractor
from secondbrain.llm import LLMClient


def engine():
    e = Engine(db.connect(":memory:"), RuleExtractor())
    e.ingest("person: Arjun; alias: AJ; int: collects vintage fountain pens; "
             "fam: daughter got into medical school; "
             "hea: knee surgery, stressed @2026-08-15; "
             "loop: ask about knee surgery outcome @2026-08-15")
    e.ingest("person: Meera; wrk: works at Infosys; edge: Arjun spouse Meera")
    return e


def synth(e):
    c = LLMClient(provider="groq", api_key="x")
    return Synthesizer(e, c)


def test_detect_people_exact_alias_and_typo():
    s = synth(engine())
    assert s.detect_people("What gift should I get Arjun?") == ["Arjun"]
    assert s.detect_people("gift for AJ?") == ["Arjun"]          # alias
    assert s.detect_people("what about arjoon?") == ["Arjun"]    # JW typo
    assert s.detect_people("best laptop under 50k?") == []


def test_context_is_slice_when_person_detected():
    s = synth(engine())
    ctx = s.context("gift for Arjun?", ["Arjun"])
    assert ctx.startswith("P1 Arjun")
    assert "fountain pens" in ctx and "!loop" in ctx
    assert "spouse" in ctx                                       # 1-hop edge


def test_context_falls_back_to_rrf():
    s = synth(engine())
    ctx = s.context("who works at infosys", [])
    assert "Infosys" in ctx and "[Meera]" in ctx


def test_answer_grounded_prompt_and_response():
    e = engine()
    c = LLMClient(provider="groq", api_key="x")
    captured = {}
    def fake_complete(prompt, max_tokens=1000, temperature=0.2):
        captured["prompt"] = prompt
        return "Fountain pen ink or a nice pen case — he collects vintage pens."
    c.complete = fake_complete
    s = Synthesizer(e, c)
    r = s.answer("What gift should I get Arjun?")
    assert r["people"] == ["Arjun"]
    assert "fountain pens" in captured["prompt"]         # slice fed to LLM
    assert "never invent" in captured["prompt"]          # grounding rule present
    assert "pen" in r["answer"]


def test_server_answer_endpoint(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from secondbrain.config import Config, LLMConfig
    from secondbrain.server import create_app
    import secondbrain.llm as llm_mod
    monkeypatch.setattr(llm_mod.LLMClient, "complete",
                        lambda self, p, max_tokens=1000, temperature=0.2:
                        "Get him something fountain-pen related.")
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 llm=LLMConfig(provider="groq", groq_api_key="x"))
    # groq extractor would need network; swap to rule AFTER app builds synth
    import secondbrain.config as cfg_mod
    from secondbrain.extract import RuleExtractor
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: RuleExtractor())
    c = TestClient(create_app(cfg))
    c.post("/notes", json={"text": "person: Arjun; int: fountain pens"})
    r = c.get("/answer", params={"q": "gift for Arjun?"})
    assert r.status_code == 200
    assert r.json()["people"] == ["Arjun"]
    assert "fountain-pen" in r.json()["answer"]


def test_server_answer_501_without_llm(tmp_path):
    from fastapi.testclient import TestClient
    from secondbrain.config import Config
    from secondbrain.server import create_app
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    assert c.get("/answer", params={"q": "x?"}).status_code == 501


def test_bot_routes_questions_to_answer(monkeypatch):
    from secondbrain.config import Config
    import secondbrain.telegram_bot as tb
    calls = []
    def fake_http(method, url, payload=None):
        calls.append(url)
        return {"answer": "A pen.", "people": ["Arjun"]}
    monkeypatch.setattr(tb, "_http", fake_http)
    bot = tb.Bot(Config())
    out = bot.handle("What gift should I get Arjun?")
    assert "/answer?" in calls[0] and "A pen." in out and "based on: Arjun" in out
    # /note forces ingest even with '?'
    calls.clear()
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None:
                        {"facts": [], "pending_confirms": []})
    bot.handle("/note met someone new?")
    # no /answer call happened; it went to /notes


def test_edge_only_person_answerable():
    """'arjuns wife sara works at infosys' -> both question shapes get
    the spouse edge in context, even though Arjun has zero facts."""
    from secondbrain.llm_extract import LLMExtractor
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: (
        '{"people":[{"mention":"Arjun","aliases":[]},{"mention":"Sara","aliases":[]}],'
        '"facts":[{"person":"Sara","text":"software developer at Infosys",'
        '"category":"wrk","event_date":null}],"open_loops":[],'
        '"edges":[{"a":"Arjun","relation":"spouse","b":"Sara"}]}')
    e = Engine(db.connect(":memory:"), ex)
    e.ingest("arjuns wife sara is working as software developer at infosys")
    s = synth(e)

    # "what was arjuns wife's name?" -> slice(Arjun) must carry the edge
    people = s.detect_people("what was arjuns wife's name?")
    assert people == ["Arjun"]
    ctx = s.context("what was arjuns wife's name?", people)
    assert "spouse" in ctx and "Sara" in ctx

    # "whom do i know from infosys?" -> fallback carries fact AND edge
    ctx = s.context("whom do i know from infosys?", [])
    assert "Infosys" in ctx and "spouse" in ctx


def test_same_moment_enrichment():
    """'me and disha went to park, met aravind with his kids' -> asking
    about Aravind must also surface Disha's same-note fact."""
    from secondbrain.llm_extract import LLMExtractor
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: (
        '{"people":[{"mention":"Disha","aliases":[]},{"mention":"Aravind","aliases":[]}],'
        '"facts":['
        '{"person":"Disha","text":"went to the park with user","category":"evt","event_date":"2026-07-14"},'
        '{"person":"Aravind","text":"met at the park, was with his kids","category":"evt","event_date":"2026-07-14"}],'
        '"open_loops":[],"edges":[]}')
    e = Engine(db.connect(":memory:"), ex)
    e.ingest("me and disha went to park today, met aravind there, he was with his kids")
    s = synth(e)
    people = s.detect_people("when did i meet aravind for the last time?")
    assert people == ["Aravind"]
    ctx = s.context("when did i meet aravind for the last time?", people)
    assert "met at the park" in ctx and "@2026-07-14" in ctx
    assert "same moment" in ctx and "[Disha]" in ctx      # sibling fact included
