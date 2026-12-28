"""Phase 1: no network I/O under the DB lock.

CLAUDE.md's invariant "the LLM call happens OUTSIDE the db lock" was a comment
honored only for synthesis. These tests turn it into an enforced contract for
/notes, /correct, and the reference-select flow: the extractor (a network call
under LLMExtractor) and the correction LLM call must never run while the single
global SQLite lock is held — otherwise one slow provider call freezes every
tenant, including /health.
"""
import json

from fastapi.testclient import TestClient

from relation_os import db
from relation_os import config as cfg_mod
from relation_os import embed as embed_mod
from relation_os.config import Config, LLMConfig
from relation_os.extract import (EdgeOut, EntityOut, Extraction, FactOut,
                                 RuleExtractor)
from relation_os.media import MediaStore
from relation_os.server import create_app
from tests.conftest import JPEG, tenant_headers


class LockAwareExtractor:
    """Wraps an inner extractor and asserts the DB lock is NOT held when the
    (network) extraction runs. `holder['lock']` is filled after app creation."""

    def __init__(self, inner, holder):
        self.inner = inner
        self.holder = holder

    def extract(self, transcript, note_ts):
        assert not self.holder["lock"].locked(), \
            f"extraction ran under the DB lock: {transcript!r}"
        return self.inner.extract(transcript, note_ts)


class ReferenceOrGrammarExtractor:
    """Grammar notes go through RuleExtractor; one fixed marriage sentence yields
    a dated relationship with an omitted spouse (to trigger a pending reference)."""

    def __init__(self):
        self.rule = RuleExtractor()

    def extract(self, transcript, note_ts):
        if transcript == "Abhijith married on June 23, 2025":
            return Extraction(facts=[FactOut(
                "Abhijith", "married on June 23, 2025", "fam",
                event_date="2025-06-23", relation="spouse")])
        return self.rule.extract(transcript, note_ts)


def test_extraction_never_runs_under_the_lock(tmp_path, monkeypatch):
    holder: dict = {}
    monkeypatch.setattr(
        cfg_mod, "build_extractor",
        lambda c: LockAwareExtractor(ReferenceOrGrammarExtractor(), holder))
    app = create_app(Config(db_path=str(tmp_path / "t.db")))
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()

    # Seed two spouses directly (explicit extraction bypasses the extractor).
    eng = app.state.make_engine(str(db.CLI_IDENTITY))
    eng.ingest("seed", extraction=Extraction(
        entities=[EntityOut("Abhijith"), EntityOut("Archana"), EntityOut("Riya")],
        edges=[EdgeOut("Abhijith", "spouse", "Archana"),
               EdgeOut("Abhijith", "spouse", "Riya")]))

    # 1. /notes (plain grammar note) — extractor must run outside the lock.
    r = c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
               headers=h)
    assert r.status_code == 200

    # 2. /notes (marriage sentence) -> a held reference; extractor outside lock.
    r = c.post("/v1/notes", json={"text": "Abhijith married on June 23, 2025"},
               headers=h).json()
    refs = r["pending_references"]
    assert refs, "expected an ambiguous-spouse pending reference"
    ref_id = refs[0]["id"]
    archana = next(cand["id"] for cand in refs[0]["candidates"]
                   if cand["name"] == "Archana")

    # 3. /references/{id}/select re-extracts — also outside the lock.
    r = c.post(f"/v1/references/{ref_id}/select", json={"candidate_id": archana},
               headers=h)
    assert r.status_code == 200 and r.json()["pending_references"] == []

    # 4. /correct (provider=rule -> RuleCorrector) prepares the note outside lock.
    r = c.post("/v1/message", json={
        "text": "person: Arjun; wrk: works at Voicestack, not Infosys"}, headers=h)
    assert r.status_code == 200 and r.json()["intent"] == "correction"


class LockAwareEmbedder:
    """Wraps the real embedder and asserts the DB lock is NOT held while it runs.
    Under GeminiEmbedder every embed() is a network call."""

    def __init__(self, inner, holder):
        self.inner = inner
        self.holder = holder
        self.tag = inner.tag

    def _check(self) -> None:
        assert not self.holder["lock"].locked(), "embedding ran under the DB lock"

    def embed(self, text):
        self._check()
        return self.inner.embed(text)

    def embed_batch(self, texts):
        self._check()
        return self.inner.embed_batch(texts)


def test_graph_import_embeds_outside_the_lock(tmp_path, monkeypatch):
    """A restore re-embeds every fact in the dump (vectors aren't exported). On a
    semantic embedder that is one network call per fact — a 500-fact dump would
    freeze every tenant, including /health, for the whole restore."""
    holder: dict = {}
    monkeypatch.setattr(
        cfg_mod, "build_embedder",
        lambda c: LockAwareEmbedder(embed_mod.HashEmbedder(), holder))
    app = create_app(Config(db_path=str(tmp_path / "t.db")))
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()

    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"}, headers=h)
    dump = c.get("/v1/export", headers=h).json()
    r = c.post("/v1/import/graph",
               files={"file": ("dump.json", json.dumps(dump), "application/json")},
               headers=tenant_headers(777))
    assert r.status_code == 200 and r.json()["restored"]["facts"] == len(dump["facts"])


def test_contact_import_embeds_outside_the_lock(tmp_path, monkeypatch):
    """Every imported name is scored by ER, whose s_ctx needs the name's vector.
    Embedded row by row inside the import, a 2k-row book on a semantic embedder
    was 2k network calls with every tenant frozen behind them; prepare_contacts
    embeds the whole file before the lock is taken."""
    holder: dict = {}
    monkeypatch.setattr(
        cfg_mod, "build_embedder",
        lambda c: LockAwareEmbedder(embed_mod.HashEmbedder(), holder))
    app = create_app(Config(db_path=str(tmp_path / "t.db")))
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()

    c.post("/v1/notes", json={"text": "person: Arjun Rao; wrk: works at Infosys"},
           headers=h)
    csv = "Name,Phone\nArjun R,+91 98765 43210\nMa Clg Meenu,+91 91234 56789\n"
    r = c.post("/v1/import/contacts", files={"file": ("c.csv", csv, "text/csv")},
               headers=h)
    assert r.status_code == 200, r.text
    assert len(r.json()["created"]) == 2


class LockAwareLLM:
    """A correction target-selection client that must be called outside the lock."""

    def __init__(self, holder):
        self.holder = holder

    def complete(self, prompt, **kw):
        assert not self.holder["lock"].locked(), "LLM call ran under the DB lock"
        return '{"retract_fact_ids":[]}'


def test_synthesis_llm_call_runs_outside_the_lock(tmp_path, monkeypatch):
    """The question path is two-phase: prepare() (DB reads) under the lock,
    the completion outside it, record_turn (a DB write) under it again. The
    completion itself must never run while the lock is held — including on a
    follow-up, where prepare() additionally reads conversation_turn."""
    holder: dict = {}
    monkeypatch.setattr(
        cfg_mod, "build_extractor",
        lambda c: LockAwareExtractor(RuleExtractor(), holder))
    monkeypatch.setattr(cfg_mod, "build_llm", lambda c: LockAwareLLM(holder))
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 llm=LLMConfig(provider="groq", groq_api_key="x"))
    app = create_app(cfg)
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()

    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
           headers=h)
    assert c.get("/v1/answer", params={"q": "what does Arjun do?"},
                 headers=h).status_code == 200
    # The follow-up exercises recent_turns + the history block as well.
    assert c.get("/v1/answer", params={"q": "how do you know?"},
                 headers=h).status_code == 200


def test_correction_llm_call_runs_outside_the_lock(tmp_path, monkeypatch):
    """...and so does the text's embedding: the context's content retrieval
    ranks by the vector the note was prepared with, never embedding under
    the lock (it used to, through `ask`)."""
    holder: dict = {}
    monkeypatch.setattr(
        cfg_mod, "build_extractor",
        lambda c: LockAwareExtractor(RuleExtractor(), holder))
    monkeypatch.setattr(
        cfg_mod, "build_embedder",
        lambda c: LockAwareEmbedder(embed_mod.HashEmbedder(), holder))
    monkeypatch.setattr(cfg_mod, "build_llm", lambda c: LockAwareLLM(holder))
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 llm=LLMConfig(provider="groq", groq_api_key="x"))
    app = create_app(cfg)
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()

    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"}, headers=h)
    # LLMCorrector: phase_b runs the target-selection LLM + extraction, both
    # outside the lock; the assertions inside the fakes would fire otherwise.
    r = c.post("/v1/correct", json={
        "text": "person: Arjun; wrk: works at Voicestack, not Infosys"}, headers=h)
    assert r.status_code == 200


def test_facts_person_lookup_embeds_outside_the_lock(tmp_path, monkeypatch):
    """'/facts <person>' resolves the name through ER, which scores s_ctx against
    the mention's vector. Embedding that name is a network call on a semantic
    embedder, so it happens at the /ask seam — before the lock, not under it."""
    holder: dict = {}
    monkeypatch.setattr(
        cfg_mod, "build_embedder",
        lambda c: LockAwareEmbedder(embed_mod.HashEmbedder(), holder))
    app = create_app(Config(db_path=str(tmp_path / "t.db")))
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()

    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"}, headers=h)
    r = c.get("/v1/facts", params={"person": "Arjun"}, headers=h)
    assert r.status_code == 200 and len(r.json()["facts"]) == 1


def test_a_photo_for_a_name_embeds_and_is_filed_outside_the_lock(tmp_path, monkeypatch):
    """Whose photo it is is a lookup by name like any other, both ways; and
    writing megabytes to disk under the lock would freeze everyone too."""
    holder: dict = {}
    monkeypatch.setattr(
        cfg_mod, "build_embedder",
        lambda c: LockAwareEmbedder(embed_mod.HashEmbedder(), holder))
    real = MediaStore.save

    def save(self, tid, data):
        assert not holder["lock"].locked(), "a photo was written under the DB lock"
        return real(self, tid, data)

    monkeypatch.setattr(MediaStore, "save", save)
    app = create_app(Config(db_path=str(tmp_path / "t.db"), media_dir=str(tmp_path / "m")))
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"}, headers=h)
    r = c.post("/v1/media", data={"person": "Arjun"}, headers=h,
               files={"file": ("a.jpg", JPEG)})
    assert r.status_code == 200, r.text
    assert len(c.get("/v1/media/Arjun", headers=h).json()["media"]) == 1


def test_a_question_embeds_and_ranks_outside_the_lock(tmp_path, monkeypatch):
    """A question used to embed its query and score every active fact under
    the lock (`ask` with no query_vec, inside `prepare`): on a semantic
    embedder a network call per question with every tenant frozen behind it,
    and on a large graph the costliest CPU step of the request. Synthesis now
    reads under the lock (`plan`), embeds and ranks off it (`rank`), and
    builds the context under it again (`prepare`)."""
    holder: dict = {}
    monkeypatch.setattr(
        cfg_mod, "build_embedder",
        lambda c: LockAwareEmbedder(embed_mod.HashEmbedder(), holder))
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: RuleExtractor())
    monkeypatch.setattr(cfg_mod, "build_llm", lambda c: LockAwareLLM(holder))
    ranked: list = []
    real = embed_mod.Vectors.nearest

    def nearest(self, query, k):
        assert not holder["lock"].locked(), "vectors ranked under the DB lock"
        ranked.append(len(self))
        return real(self, query, k)

    monkeypatch.setattr(embed_mod.Vectors, "nearest", nearest)
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 llm=LLMConfig(provider="groq", groq_api_key="x"))
    app = create_app(cfg)
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()

    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
           headers=h)
    c.post("/v1/notes", json={"text": "person: me; int: plays chess"}, headers=h)
    for q in ("what does Arjun do?", "how do you know?", "what do I like?",
              "anything about chess"):
        assert c.get("/v1/answer", params={"q": q}, headers=h).status_code == 200
    # every question ranks the tenant's vectors; a self-anchored one ("what
    # do I like?", and the follow-up that inherits it) SELF's too — from one
    # embedding, all of it off the lock
    assert ranked == [2, 2, 2, 1, 2, 1]
