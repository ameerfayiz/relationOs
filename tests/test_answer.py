from relation_os import db
from relation_os.answer import Synthesizer
from relation_os.engine import Engine
from tests.conftest import make_engine, tenant_headers
from relation_os.extract import RuleExtractor
from relation_os.llm import LLMClient


def engine():
    e = make_engine()
    e.ingest("person: Arjun; alias: AJ; int: collects vintage fountain pens; "
             "fam: daughter got into medical school; "
             "hea: knee surgery, stressed @2026-08-15; "
             "loop: ask about knee surgery outcome @2026-08-15")
    e.ingest("person: Meera; wrk: works at Infosys; edge: Arjun spouse Meera")
    return e


def synth(e):
    c = LLMClient(provider="groq", api_key="x")
    return Synthesizer(e, c)


def names(people):
    return [name for _, name in people]


def test_detect_people_exact_alias_and_typo():
    """Returns (entity_id, canonical_name): ids, because names are not unique."""
    s = synth(engine())
    assert s.detect_people("What gift should I get Arjun?") == [(1, "Arjun")]
    assert names(s.detect_people("gift for AJ?")) == ["Arjun"]          # alias
    assert names(s.detect_people("what about arjoon?")) == ["Arjun"]    # JW typo
    assert s.detect_people("best laptop under 50k?") == []


def test_context_is_slice_when_person_detected():
    s = synth(engine())
    ctx = s.context("gift for Arjun?", [(1, "Arjun")])
    assert ctx.startswith("P1 Arjun")
    assert "fountain pens" in ctx and "!loop" in ctx
    assert "spouse" in ctx                                       # 1-hop edge


def test_prompt_demands_brief_plain_answers():
    """Answers were leaking the internal line format ('person with ID P11',
    'categorized as an event', 'saved today') and padding when they knew nothing."""
    from relation_os.answer import PROMPT
    assert "1-2 short sentences" in PROMPT
    assert "never mention fact ids, person ids, categories" in PROMPT
    assert "no restating the question" in PROMPT
    assert "Do not pad" in PROMPT
    assert "siblings of a sibling" in PROMPT
    assert "do not stop at the first" in PROMPT


def test_prompt_forbids_time_arithmetic_and_defines_dayparts():
    """B2 (ARCH-2): invariant 11 ('never let the model do date arithmetic')
    applied to synthesis. The header carries a precomputed Now: clock and each
    fact line an (…ago) age; the rules forbid computing a time/date/duration and
    pin day-parts to the clock so a 1:16 PM fact is never called 'this morning'."""
    from relation_os.answer import PROMPT
    assert "Now: {now}" in PROMPT
    assert "copy the listed value" in PROMPT
    assert "Never compute a time, date, or duration" in PROMPT
    assert "Morning = before 12:00" in PROMPT
    assert "afternoon = 12:00-17:00" in PROMPT
    assert "evening = after 17:00" in PROMPT


def test_context_falls_back_to_rrf():
    s = synth(engine())
    ctx = s.context("who works at infosys", [])
    assert "Infosys" in ctx and "[Meera]" in ctx


def test_context_leads_a_first_person_question_with_self():
    """SELF's own facts lead a first-person question; anything else is only
    the bounded "# also relevant" net every anchor has (a second brain files
    the user's life on other nodes too — see the life dumper in
    test_messy_users.py)."""
    e = engine()
    e.ingest("person: user; evt: had a haircut at Naturals @2026-07-14")
    s = synth(e)

    assert s.detect_people("When did I have a haircut lately?") == []
    ctx = s.context("When did I have a haircut lately?", [])

    own, _, also = ctx.partition("# also relevant:")
    assert "haircut at Naturals" in own
    assert "@2026-07-14" in own            # structured date survives RRF path
    assert "[me]" in own.splitlines()[0]
    assert "[me]" not in also              # SELF's lines are not repeated
    assert len(also.strip().splitlines()) <= 4   # AUGMENT_TOP_K
    assert "\nE " not in ctx


def test_rrf_fallback_context_includes_event_date():
    """Whole-graph RRF answers must surface event_date too — otherwise
    'how many visits this year' never sees January/March when those dates
    only live in fact.event_date, not in fact.text."""
    e = make_engine()
    e.ingest("person: user; evt: went to naturals saloon @2026-01-25")
    e.ingest("person: user; evt: went to naturals saloon @2026-03-15")
    e.ingest("person: Meera; wrk: works at Infosys @2026-02-01")
    s = synth(e)

    ctx = s.context("who works at infosys", [])
    assert "works at Infosys" in ctx and "@2026-02-01" in ctx

    self_ctx = s.context("How many times did I go to naturals this year?", [])
    assert "@2026-01-25" in self_ctx and "@2026-03-15" in self_ctx
    assert "went to naturals saloon" in self_ctx


def test_first_person_scope_does_not_add_self_slice_to_named_question():
    e = engine()
    e.ingest("person: user; evt: had a haircut at Naturals @2026-07-14")
    s = synth(e)
    people = s.detect_people("What gift did I give Arjun?")

    assert names(people) == ["Arjun"]
    ctx = s.context("What gift did I give Arjun?", people)
    assert ctx.startswith("P1 Arjun")
    assert "P0 me" not in ctx


def test_mentions_self_uses_pronouns_not_extractor_labels():
    from relation_os.extract import mentions_self

    assert mentions_self("When did I get my haircut?")
    assert mentions_self("What did we decide?")
    assert not mentions_self("Which bluetooth speaker did Arjun buy?")


def test_graph_question_tracks_full_relation_vocabulary():
    """The graph/fact split must key off the whole relation vocabulary, not a
    hand-kept subset that silently drops 'roommate'/'coworker'/'boyfriend' and
    routes those relationship questions to a self-fact scope that has no edge.
    Inflections (plurals, 'connected') must match too."""
    from relation_os.answer import _is_graph_question
    from relation_os.extract import RELATIONS

    for q in ("Who is my roommate?", "Who are my coworkers?",
              "Who is my boyfriend?", "Where am I from?",
              "How am I connected to Priya?", "Who are my relatives?"):
        assert _is_graph_question(q), q
    for q in ("When did I have a haircut lately?", "What are my interests?"):
        assert not _is_graph_question(q), q

    # No single-token role word the extractor recognizes may be unreachable.
    vocab = {w for words in RELATIONS.values() for w in words if "_" not in w}
    for word in vocab:
        assert _is_graph_question(f"who is my {word}"), word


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
    from relation_os.config import Config, LLMConfig
    from relation_os.server import create_app
    import relation_os.llm as llm_mod
    monkeypatch.setattr(llm_mod.LLMClient, "complete",
                        lambda self, p, max_tokens=1000, temperature=0.2:
                        "Get him something fountain-pen related.")
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 llm=LLMConfig(provider="groq", groq_api_key="x"))
    # groq extractor would need network; swap to rule AFTER app builds synth
    import relation_os.config as cfg_mod
    from relation_os.extract import RuleExtractor
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: RuleExtractor())
    c = TestClient(create_app(cfg))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    r = c.get("/v1/answer", params={"q": "gift for Arjun?"}, headers=h)
    assert r.status_code == 200
    assert r.json()["people"] == ["Arjun"]
    assert "fountain-pen" in r.json()["answer"]


def _answer_logs(tmp_path, monkeypatch, caplog, **server):
    import logging
    from fastapi.testclient import TestClient
    from relation_os.config import Config, LLMConfig, ServerConfig
    from relation_os.server import create_app
    import relation_os.config as cfg_mod
    import relation_os.llm as llm_mod

    monkeypatch.setattr(llm_mod.LLMClient, "complete",
                        lambda self, p, max_tokens=1000, temperature=0.2: "A pen.")
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: RuleExtractor())
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 llm=LLMConfig(provider="groq", groq_api_key="x"),
                 server=ServerConfig(**server))
    c = TestClient(create_app(cfg))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)

    with caplog.at_level(logging.DEBUG, logger="relation_os"):
        r = c.get("/v1/answer", params={"q": "gift for Arjun?"}, headers=h)
    assert r.status_code == 200
    return caplog.text


def test_server_logs_prompt_size_but_never_a_users_graph(tmp_path, monkeypatch,
                                                          caplog):
    """A hosted server's log is read by operators and shipped to log stores:
    the size of what went to the model is logged, a tenant's facts, names and
    question are not — at any level."""
    text = _answer_logs(tmp_path, monkeypatch, caplog)
    assert "LLM input for question synthesis" in text
    assert "tokens" in text
    assert "fountain pens" not in text
    assert "gift for Arjun" not in text


def test_log_prompts_opts_in_to_the_context_and_question(tmp_path, monkeypatch,
                                                         caplog):
    """Debugging a prompt is an explicit operator choice (server.log_prompts):
    then the dynamic input is logged — and still never the static instructions."""
    text = _answer_logs(tmp_path, monkeypatch, caplog, log_prompts=True)
    assert "Context:" in text
    assert "fountain pens" in text
    assert "Question:\ngift for Arjun?" in text
    assert "You are relationOs" not in text


def test_server_answer_501_without_llm(tmp_path):
    from fastapi.testclient import TestClient
    from relation_os.config import Config
    from relation_os.server import create_app
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    assert c.get("/v1/answer", params={"q": "x?"},
                 headers=tenant_headers()).status_code == 501


def test_bot_delegates_plain_text_to_message_endpoint(monkeypatch):
    """The bot no longer guesses intent: plain text goes to /message and the
    bot renders whatever kind the server routed it to."""
    from relation_os.config import Config
    import relation_os.telegram_bot as tb
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append(url)
        return {"intent": "question", "answer": "A pen.", "people": ["Arjun"]}

    monkeypatch.setattr(tb, "_http", fake_http)
    bot = tb.Bot(Config())
    out = bot.handle(1, "What gift should I get Arjun?", user_id=1)
    assert "/message" in calls[0]
    assert "A pen." in out and "based on: Arjun" in out

    # /note is the explicit override: straight to /notes, never classified.
    calls.clear()
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: calls.append(u) or
                        {"facts": [], "pending_confirms": []})
    bot.handle(1, "/note met someone new?", user_id=1)
    assert "/notes" in calls[0] and "/message" not in calls[0]


def test_edge_only_person_answerable():
    """'arjuns wife sara works at infosys' -> both question shapes get
    the spouse edge in context, even though Arjun has zero facts."""
    from relation_os.llm_extract import LLMExtractor
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: (
        '{"people":[{"mention":"Arjun","aliases":[]},{"mention":"Sara","aliases":[]}],'
        '"facts":[{"person":"Sara","text":"software developer at Infosys",'
        '"category":"wrk","event_date":null}],"open_loops":[],'
        '"edges":[{"a":"Arjun","relation":"spouse","b":"Sara"}]}')
    e = make_engine(extractor=ex)
    e.ingest("arjuns wife sara is working as software developer at infosys")
    s = synth(e)

    # "what was arjuns wife's name?" -> slice(Arjun) must carry the edge
    people = s.detect_people("what was arjuns wife's name?")
    assert names(people) == ["Arjun"]
    ctx = s.context("what was arjuns wife's name?", people)
    assert "spouse" in ctx and "Sara" in ctx

    # "whom do i know from infosys?" -> fallback carries fact AND edge
    ctx = s.context("whom do i know from infosys?", [])
    assert "Infosys" in ctx and "spouse" in ctx


def test_same_moment_enrichment():
    """'me and disha went to park, met aravind with his kids' -> asking
    about Aravind must also surface Disha's same-note fact."""
    from relation_os.llm_extract import LLMExtractor
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: (
        '{"people":[{"mention":"Disha","aliases":[]},{"mention":"Aravind","aliases":[]}],'
        '"facts":['
        '{"person":"Disha","text":"went to the park with user","category":"evt","event_date":"2026-07-14"},'
        '{"person":"Aravind","text":"met at the park, was with his kids","category":"evt","event_date":"2026-07-14"}],'
        '"open_loops":[],"edges":[]}')
    e = make_engine(extractor=ex)
    e.ingest("me and disha went to park today, met aravind there, he was with his kids")
    s = synth(e)
    people = s.detect_people("when did i meet aravind for the last time?")
    assert names(people) == ["Aravind"]
    ctx = s.context("when did i meet aravind for the last time?", people)
    assert "met at the park" in ctx and "@2026-07-14" in ctx
    assert "same moment" in ctx and "[Disha]" in ctx      # sibling fact included


def test_same_moment_from_edge_self_meeting():
    """SELF-owned dated meeting + same-note edge to Aravind must appear in
    Aravind's context — the fact never hangs on Aravind, only the edge does."""
    e = make_engine()
    e.ingest("person: user; evt: went to hotel with Aravind @2026-07-15 04:00; "
             "person: Aravind; edge: user knows Aravind")
    s = synth(e)
    people = s.detect_people("when did i last meet Aravind?")
    assert names(people) == ["Aravind"]
    ctx = s.context("when did i last meet Aravind?", people)
    assert "same moment" in ctx
    assert "[me]" in ctx and "went to hotel with Aravind" in ctx
    assert "@2026-07-15 04:00" in ctx


def test_same_moment_from_edge_place_coattendance():
    """Riswan fact on a later note + edge to beach must appear when asking
    about the place — beach itself has no fact from that note."""
    e = make_engine()
    e.ingest("place: beach; person: Aravind; "
             "evt: went to beach with user @2026-07-14; "
             "edge: Aravind knows beach; edge: user knows beach")
    e.ingest("place: beach; person: Riswan; "
             "evt: was with us at the beach @2026-07-14; "
             "edge: Riswan located_in beach")
    s = synth(e)
    people = s.detect_people("Who was with me Yesterday at beach")
    assert names(people) == ["beach"]
    ctx = s.context("Who was with me Yesterday at beach", people)
    assert "same moment" in ctx
    assert "[Riswan]" in ctx and "was with us at the beach" in ctx
    assert "@2026-07-14" in ctx


def test_orphan_place_anchor_still_surfaces_the_moment_fact():
    """B4 / ARCH-4: 'who was at beach' must find the SELF fact naming the beach,
    even though the beach entity is an ORPHAN (the extractor emitted no attended/
    located_in edge). The people-branch is a UNION: slices + graph + same-moment
    THEN a content-RRF augment, so a person/place anchor narrows but never
    suppresses a fact that plain FTS trivially finds."""
    e = make_engine()
    e.ingest("place: beach; person: Disha; person: Arjun; "
             "evt: went to the beach with Disha and Arjun @2026-07-18 "
             "| with: Disha, Arjun; "
             "edge: user knows Disha; edge: user knows Arjun")   # NO beach edge
    s = synth(e)
    people = s.detect_people("who was there in beach")
    assert names(people) == ["beach"]                 # the orphan place is the anchor
    ctx = s.context("who was there in beach", people)
    assert "went to the beach with Disha and Arjun" in ctx
    assert "# also relevant:" in ctx


def test_augment_does_not_repeat_a_fact_already_in_the_slice():
    """Dedupe by F-id: a rich slice pays ~nothing, the augment never doubles."""
    e = make_engine()
    e.ingest("person: Arjun; int: collects vintage fountain pens")
    s = synth(e)
    people = s.detect_people("what does arjun collect")
    assert names(people) == ["Arjun"]
    ctx = s.context("what does arjun collect", people)
    assert ctx.count("collects vintage fountain pens") == 1


def test_a_prefixed_contact_is_found_by_a_bare_first_name():
    """The question path had the same bug ER did: comparing a question word to
    the WHOLE alias string cannot see the name inside a label. JW("ma clg
    keerthana", "keerthana") is far under the cutoff and the first-token key is
    'M', so "who is Keerthana" detected nobody."""
    e = make_engine()
    e.import_contacts(
        [{"name": n, "contacts": []} for n in
         [f"Ma Clg Person{i}" for i in range(20)]
         + ["Ma Clg Keerthana", "Ins Meenu", "Meenu Moms", "Ma Cls Meenu"]],
        source="c.vcf")
    s = Synthesizer(e, None)
    assert [nm for _, nm in s.detect_people("who is Keerthana")] \
        == ["Ma Clg Keerthana"]
    # every Meenu, not the one that sorted first
    assert set(nm for _, nm in s.detect_people("who is Meenu")) \
        == {"Ins Meenu", "Meenu Moms", "Ma Cls Meenu"}


def test_a_label_is_not_a_mention_of_anyone():
    """'Ma Clg' names a category shared by 20 contacts. Matching on it would
    drag 20 slices into a 3-slice context budget."""
    e = make_engine()
    e.import_contacts(
        [{"name": n, "contacts": []} for n in
         [f"Ma Clg Person{i}" for i in range(20)] + ["Ma Clg Keerthana"]],
        source="c.vcf")
    s = Synthesizer(e, None)
    assert s.detect_people("who is in Ma Clg") == []
    assert s.detect_people("how are you") == []


def test_detect_people_reads_only_the_tokens_a_question_names():
    """Person detection scanned every alias token of the tenant (and JW'd each
    against every question word) per question. It now sweeps the token
    VOCABULARY once (index-only) and reads only the rows carrying a matched
    token, by `alias_token_tok`."""
    e = engine()
    for i in range(40):
        e.ingest(f"person: Ma Clg Friend{i}; int: chess")
    e.ingest("person: Ma Clg Keerthana; int: fountain pens")
    s = synth(e)
    sql: list[str] = []
    e.con.set_trace_callback(sql.append)
    people = s.detect_people("what does Keerthana like?")
    e.con.set_trace_callback(None)
    assert names(people) == ["Ma Clg Keerthana"]
    plans = {q: " | ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + q))
             for q in sql if "alias_token" in q}
    rows = [p for q, p in plans.items() if "t.entity_id" in q]
    assert rows and all("alias_token_tok (tenant_id=? AND token=?)" in p for p in rows)
    wide = [q for q, p in plans.items() if "(tenant_id=?)" in p]
    assert len(wide) == 1 and "DISTINCT token" in wide[0]
