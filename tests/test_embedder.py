"""Phase 2: semantic retrieval — the Embedder interface, space identity +
backfill, config wiring, the Gemini adapter, and the 'ask anything' acceptance
probe. The hashing default keeps every other test byte-identical."""
import json

import pytest
import re

from fastapi.testclient import TestClient

from relation_os import config as cfg_mod
from relation_os import db
from relation_os import embed as embed_mod
from relation_os.config import Config, EmbedConfig, LLMConfig
from relation_os.embed import Embedder, GeminiEmbedder, HashEmbedder
from relation_os.engine import Engine
from relation_os.extract import RuleExtractor
from relation_os.server import create_app
from tests.conftest import tenant_headers


def _engine(embedder=None):
    con = db.connect(":memory:")
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    return Engine(con, RuleExtractor(), tid, embedder=embedder)


# ---- interface + backward compatibility ----
def test_hash_embedder_matches_module_default():
    # HashEmbedder must reproduce the pinned lexical space exactly.
    assert HashEmbedder().embed("works at Zoho") == embed_mod.embed("works at Zoho")


def test_embedder_tags_are_distinct():
    assert HashEmbedder().tag != GeminiEmbedder().tag


# ---- space identity + backfill ----
class ConceptEmbedder(Embedder):
    """Tiny semantic stand-in: each concept group lights one basis dimension, so
    finance terms cluster together and away from hobbies — enough to prove
    semantic ranking without a network model."""

    tag = "concept-test-v1"
    GROUPS = {
        0: {"finance", "goldman", "sachs", "analyst", "bank", "investment"},
        1: {"fountain", "pens", "pen", "collects", "vintage"},
        2: {"medical", "surgery", "knee", "hospital", "doctor"},
    }

    def embed(self, text):
        v = [0.0] * db.EMBED_DIM
        toks = set(re.findall(r"[a-z]+", text.lower()))
        for dim, words in self.GROUPS.items():
            if toks & words:
                v[dim] = 1.0
        return embed_mod._l2(v)


def test_reconcile_reembeds_only_on_tag_change():
    e = _engine(HashEmbedder())
    e.ingest("person: Ravi; wrk: works at Goldman Sachs")
    e.ingest("person: Arjun; int: collects vintage fountain pens")
    con = e.con

    # First reconcile stamps the tag (recomputing identical hash vectors).
    assert embed_mod.reconcile_embedder(con, HashEmbedder()) == 2
    assert db.get_meta(con, "embedder") == "hash-256-v1"
    # Same tag -> no work.
    assert embed_mod.reconcile_embedder(con, HashEmbedder()) == 0

    before = con.execute("SELECT embedding FROM fact_vec ORDER BY fact_id").fetchall()
    # A different embedder re-embeds everything and moves the vectors.
    assert embed_mod.reconcile_embedder(con, ConceptEmbedder()) == 2
    assert db.get_meta(con, "embedder") == "concept-test-v1"
    after = con.execute("SELECT embedding FROM fact_vec ORDER BY fact_id").fetchall()
    assert [r["embedding"] for r in before] != [r["embedding"] for r in after]


# ---- config wiring ----
def test_build_embedder_and_thresholds():
    assert isinstance(cfg_mod.build_embedder(Config()), HashEmbedder)
    gem = cfg_mod.build_embedder(Config(embed=EmbedConfig(provider="gemini"),
                                        llm=LLMConfig(gemini_api_key="k")))
    assert isinstance(gem, GeminiEmbedder) and gem.api_key == "k"

    # hash defaults are the pinned 0.45/0.25; gemini has its own defaults.
    assert cfg_mod.correction_thresholds(Config()) == (0.45, 0.25)
    assert cfg_mod.correction_thresholds(
        Config(embed=EmbedConfig(provider="gemini"))) == (0.72, 0.55)
    # explicit overrides win.
    assert cfg_mod.correction_thresholds(
        Config(embed=EmbedConfig(t_retract=0.6, t_ask=0.3))) == (0.6, 0.3)


def test_embed_config_parsed_from_yaml(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("embed:\n  provider: gemini\n  t_retract: 0.7\n")
    cfg = cfg_mod.load(str(p))
    assert cfg.embed.provider == "gemini" and cfg.embed.t_retract == 0.7


# ---- Gemini adapter (mocked network) ----
def test_gemini_embedder_requests_and_normalizes(monkeypatch):
    import relation_os.llm as llm
    captured = {}

    def fake_post(url, body, headers):
        captured["url"], captured["headers"] = url, headers
        captured["body"] = json.loads(body)
        # the real response omits a zero index (proto3 default elision)
        return {"data": [{"embedding": [3.0, 4.0] + [0.0] * (db.EMBED_DIM - 2)}]}

    monkeypatch.setattr(llm, "post", fake_post)
    v = GeminiEmbedder(api_key="k").embed("hello")
    assert captured["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/openai/embeddings")
    assert captured["headers"]["Authorization"] == "Bearer k"
    assert captured["body"] == {"model": "gemini-embedding-001",
                                "input": ["hello"], "dimensions": db.EMBED_DIM}
    # (3,4,0...) L2-normalizes to (0.6, 0.8, 0...)
    assert abs(v[0] - 0.6) < 1e-6 and abs(v[1] - 0.8) < 1e-6


def test_gemini_embedder_batches_and_orders_by_index(monkeypatch):
    """A re-embed of N facts is ceil(N/BATCH) requests, not N; vectors are
    matched to texts by `index` (absent = 0), not by response order."""
    import relation_os.llm as llm
    calls = []

    def fake_post(url, body, headers):
        texts = json.loads(body)["input"]
        calls.append(len(texts))
        rows = []
        for i, t in enumerate(texts):
            vec = [0.0] * db.EMBED_DIM
            vec[int(t) % db.EMBED_DIM] = 1.0
            rows.append({"embedding": vec} if i == 0
                        else {"index": i, "embedding": vec})
        return {"data": rows[::-1]}                # out of order on purpose

    monkeypatch.setattr(llm, "post", fake_post)
    texts = [str(n) for n in range(250)]
    vecs = GeminiEmbedder(api_key="k").embed_batch(texts)
    assert calls == [100, 100, 50]
    assert all(v[int(t) % db.EMBED_DIM] == 1.0 for t, v in zip(texts, vecs))


def test_gemini_embedder_refuses_a_short_answer(monkeypatch):
    """A response with fewer vectors than texts must fail loudly: zipping it
    would silently give facts their neighbours' vectors."""
    import relation_os.llm as llm
    monkeypatch.setattr(llm, "post", lambda url, body, headers: {
        "data": [{"embedding": [1.0] + [0.0] * (db.EMBED_DIM - 1)}]})
    with pytest.raises(ValueError):
        GeminiEmbedder(api_key="k").embed_batch(["a", "b"])


# ---- the "ask anything" acceptance probe (audit failure) ----
def test_semantic_ask_ranks_finance_over_hobby():
    e = _engine(ConceptEmbedder())
    e.ingest("person: Ravi; wrk: works at Goldman Sachs as an analyst")
    e.ingest("person: Arjun; int: collects vintage fountain pens")
    rows = e.ask("whom do I know in finance")
    assert rows, "expected retrieval results"
    assert "Goldman Sachs" in rows[0]["text"]      # semantic beats lexical noise


# ---- query embedding happens outside the lock ----
class LockAwareEmbedder(Embedder):
    tag = "hash-256-v1"      # same tag as hash -> reconcile is a no-op on startup

    def __init__(self, holder):
        self.holder = holder
        self.inner = HashEmbedder()

    def embed(self, text):
        lock = self.holder.get("lock")
        assert lock is None or not lock.locked(), "embed ran under the DB lock"
        return self.inner.embed(text)


def test_query_embedding_runs_outside_the_lock(tmp_path, monkeypatch):
    holder: dict = {}
    monkeypatch.setattr(cfg_mod, "build_embedder", lambda c: LockAwareEmbedder(holder))
    app = create_app(Config(db_path=str(tmp_path / "t.db")))
    holder["lock"] = app.state.lock
    c = TestClient(app)
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Ravi; wrk: works at Goldman Sachs"},
           headers=h)
    r = c.get("/v1/ask", params={"q": "finance"}, headers=h)
    assert r.status_code == 200


# ---- calibration proposal ----
def test_calibrate_proposes_ordered_thresholds():
    from relation_os.calibrate import propose_thresholds
    t_retract, t_ask, _ = propose_thresholds(HashEmbedder())
    assert 0.0 < t_ask < t_retract < 1.0


def test_vectors_scored_is_the_ranking_nearest_reads():
    """`scored` hands back the cosine a thresholding caller needs; `nearest`
    is the same ranking without it, ties to the higher id."""
    from relation_os import embed
    h = embed.HashEmbedder()
    texts = {1: "get tripod back from Arun", 2: "pay the electricity bill",
             3: "get tripod back from Arun"}
    vs = embed.Vectors((i, embed.to_blob(h.embed(t))) for i, t in texts.items())
    q = h.embed("Arun returned the tripod")
    scored = vs.scored(q, 3)
    assert [i for _, i in scored] == vs.nearest(q, 3) == [3, 1, 2]
    assert abs(scored[0][0] - embed.cosine(q, h.embed(texts[3]))) < 1e-6
