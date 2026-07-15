"""HTTP API over the engine. One process owns the SQLite file; every
client (Telegram bot, future phone app, curl) goes through this.

  run the server:
  python -m relation_os.server [config.yaml]
  
  Answer context and question are logged at INFO with their size.


Multi-tenant: every request must identify the Telegram sender via
  X-Telegram-User-Id: <numeric id|cli>
and, when configured, prove bot identity via
  X-Internal-Token: <server.internal_token>
The server auto-provisions a tenant (+ SELF node) on first sight and
scopes every Engine to that tenant. Clients never share graphs.

Endpoints:
  GET  /health
  POST /message          {"text": "..."}        -> intent-classified + routed
  POST /notes            {"text": "..."}        -> saved facts + pending confirms
  POST /correct          {"text": "..."}        -> supersede wrong facts/edges
  POST /forget/{fact_id}                        -> retract one fact by id
  POST /forget-edge/{edge_id}                   -> retract one edge by id
  POST /confirm          {"dup_id": 2, "target_id": 1}
  GET  /ask?q=...&person=...&top=5
  GET  /brief/{person}
  GET  /slice/{person}
  GET  /people
  GET  /facts                                    -> active facts with ids (for /forget)
  GET  /graph                                    -> nodes + active edges (with edge ids)
  POST /loops/{fact_id}/resolve
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import sys
import threading
import time

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import answer as answer_mod
from . import config as cfg_mod
from . import db
from . import intent as intent_mod
from .answer import Synthesizer
from .cli import slice_person
from .engine import Engine

TENANT_HEADER = "X-Telegram-User-Id"
TOKEN_HEADER = "X-Internal-Token"
logger = logging.getLogger(__name__)


class NoteIn(BaseModel):
    text: str


class ConfirmIn(BaseModel):
    dup_id: int
    target_id: int


class ReferenceSelectionIn(BaseModel):
    candidate_id: int


def create_app(cfg: cfg_mod.Config | None = None) -> FastAPI:
    cfg = cfg or cfg_mod.load()
    con = db.connect(cfg.db_path, check_same_thread=False)
    con.execute("PRAGMA busy_timeout=5000")
    extractor = cfg_mod.build_extractor(cfg)
    stt = cfg_mod.build_transcriber(cfg)
    llm = cfg_mod.build_llm(cfg)
    classifier = cfg_mod.build_intent_classifier(cfg)
    os.makedirs(cfg.media_dir, exist_ok=True)
    lock = threading.Lock()          # single SQLite conn, serialized access
    app = FastAPI(title="relationOs", version="0.1")

    # Uvicorn configures only its own loggers. Attach directly to this module's
    # logger so the answer context is always visible in the server terminal.
    if not logger.handlers:
        _h = logging.StreamHandler()
        _h.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
        logger.addHandler(_h)
    logger.setLevel(logging.INFO)

    def _log_llm_input(operation: str, context: str, question: str) -> None:
        """Log only the dynamic answer input, not the static prompt instructions."""
        question_bytes = len(question.encode("utf-8"))
        context_bytes = len(context.encode("utf-8"))
        # Tokenization is provider/model-specific; four UTF-8 bytes per token is
        # deliberately labeled as an estimate rather than presenting it as exact.
        logger.info(
            "LLM input for %s: context=%d chars/%d bytes (~%d tokens); "
            "question=%d chars/%d bytes (~%d tokens)\n"
            "Context:\n%s\nQuestion:\n%s",
            operation, len(context), context_bytes, max(1, context_bytes // 4),
            len(question), question_bytes, max(1, question_bytes // 4),
            context, question)

    def _require_tenant(
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ) -> Engine:
        """Resolve/auto-provision the caller's tenant and return a scoped Engine.

        Must be called under `lock` (or by a route that then acquires the lock
        before using the returned Engine) — Engine holds the shared connection.
        """
        if cfg.server.internal_token:
            if x_internal_token != cfg.server.internal_token:
                raise HTTPException(401, "invalid or missing internal token")
        if not x_telegram_user_id or not str(x_telegram_user_id).strip():
            raise HTTPException(401, f"missing {TENANT_HEADER} header")
        tid = db.ensure_tenant(con, str(x_telegram_user_id).strip())
        return Engine(con, extractor, tid)

    def _eng(
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ) -> Engine:
        with lock:
            # ensure_tenant commits; Engine construction is pure.
            return _require_tenant(x_telegram_user_id, x_internal_token)

    @app.get("/health")
    def health():
        with lock:
            n = con.execute("SELECT COUNT(*) FROM tenant").fetchone()[0]
        return {"ok": True, "tenants": n, "provider": cfg.llm.provider}

    def _note_response(eng: Engine, result: dict):
        """Render either a completed ingest or one pending reference choice."""
        nid = result["note_id"]
        facts = eng.con.execute(
            "SELECT f.id, f.text, f.category, f.is_loop, p.canonical_name "
            "FROM fact f JOIN person p ON p.id=f.person_id "
            "WHERE f.tenant_id=? AND f.source_note_id=?",
            (eng.tenant_id, nid)).fetchall()
        confirms = [                           # describe_entity reads the DB
            {"mention": p.mention, "person_id": p.person_id,
             "p": round(p.p, 2), "dup_id": p.dup_id,
             "target": eng.describe_entity(p.person_id),
             "dup": eng.describe_entity(p.dup_id)}
            for p in result["pending_confirms"]]
        ref = result["pending_reference"]
        references = ([] if ref is None else [{
            "id": ref.id, "reference": ref.reference,
            "candidates": [eng.describe_entity(pid) for pid in ref.candidate_ids],
        }])
        return {"note_id": nid, "facts": [dict(f) for f in facts],
                "pending_confirms": confirms, "pending_references": references}

    @app.post("/notes")
    def add_note(
            body: NoteIn,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            return _note_response(eng, eng.defer_or_ingest(body.text))

    @app.post("/references/{reference_id}/select")
    def select_reference(
            reference_id: int, body: ReferenceSelectionIn,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        """Choose one existing entity for a held contextual reference."""
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            try:
                return _note_response(eng, eng.select_reference(
                    reference_id, body.candidate_id))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

    @app.post("/message")
    def message(
            body: NoteIn,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        """Free-form utterance -> classified intent -> routed result.

        The one place intent is decided. Clients (bot, phone) render the
        result; they never re-guess what the user meant. The classifier is an
        LLM call, so it runs OUTSIDE the db lock — same rule as synthesis.
        """
        intent = classifier.classify(body.text)     # LLM call, outside the lock
        if intent.kind == intent_mod.PHOTO:
            return {"intent": intent.kind, "person": intent.person}
        if intent.kind == intent_mod.CHITCHAT:
            return {"intent": intent.kind}
        if intent.kind == intent_mod.QUESTION:
            return {"intent": intent.kind,
                    **_synthesize(intent.text, x_telegram_user_id, x_internal_token)}
        if intent.kind == intent_mod.CORRECTION:
            return {"intent": intent.kind,
                    **correct(NoteIn(text=intent.text),
                              x_telegram_user_id, x_internal_token)}
        return {"intent": intent_mod.NOTE,
                **add_note(NoteIn(text=intent.text),
                           x_telegram_user_id, x_internal_token)}

    @app.post("/correct")
    def correct(
            body: NoteIn,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        """Retract what the correction contradicts, assert what it says.
        Nothing is deleted — superseded facts flip to 'stale' and keep their
        provenance. Uncertain targets come back as pending_retractions for the
        user to confirm; never silently retract."""
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            synth = Synthesizer(eng, llm) if llm else None
            corrector = cfg_mod.build_corrector(cfg, eng, synth)
            r = corrector.apply(body.text)
            facts = con.execute(
                "SELECT f.id, f.text, p.canonical_name FROM fact f "
                "JOIN person p ON p.id=f.person_id "
                "WHERE f.tenant_id=? AND f.source_note_id=?",
                (eng.tenant_id, r.note_id)).fetchall()
            retracted = [dict(x) for x in con.execute(
                "SELECT id, text FROM fact WHERE tenant_id=? AND id IN (%s)"
                % (",".join("?" * len(r.retracted_facts)) or "NULL"),
                (eng.tenant_id, *r.retracted_facts))] if r.retracted_facts else []
        return {
            "note_id": r.note_id,
            "facts": [dict(f) for f in facts],
            "retracted_facts": retracted,
            "retracted_edges": [{"a": a, "relation": rel, "b": b}
                                for a, rel, b in r.retracted_edges],
            "pending_retractions": [
                {"fact_id": p.fact_id, "text": p.text, "score": p.score,
                 "new_fact_id": p.new_fact_id} for p in r.pending],
        }

    @app.post("/forget/{fact_id}")
    def forget(
            fact_id: int,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        """Unambiguous manual retraction — briefings already show fact ids."""
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            row = con.execute(
                "SELECT id, text FROM fact WHERE id=? AND tenant_id=?",
                (fact_id, eng.tenant_id)).fetchone()
            if row is None:
                raise HTTPException(404, f"unknown fact: {fact_id}")
            eng.supersede_fact(fact_id)
        return {"forgotten": fact_id, "text": row["text"]}

    @app.post("/forget-edge/{edge_id}")
    def forget_edge(
            edge_id: int,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        """Manual edge retraction by id (GET /graph lists edge_id). Append-only:
        status flips to stale — never DELETE."""
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            names = con.execute(
                "SELECT e.rowid AS id, e.relation, pa.canonical_name na, "
                "pb.canonical_name nb FROM edge e "
                "JOIN person pa ON pa.id=e.person_a "
                "JOIN person pb ON pb.id=e.person_b "
                "WHERE e.rowid=? AND e.tenant_id=? AND e.status='active'",
                (edge_id, eng.tenant_id)).fetchone()
            if names is None or eng.retract_edge_by_id(edge_id) is None:
                raise HTTPException(404, f"unknown edge: {edge_id}")
        return {
            "forgotten": edge_id,
            "a": names["na"], "relation": names["relation"], "b": names["nb"],
            "text": f"{names['na']} -{names['relation']}-> {names['nb']}",
        }

    @app.post("/notes/audio")
    async def add_audio_note(
            file: UploadFile = File(...),
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        data = await file.read()
        text = stt.transcribe(data, file.filename or "audio.ogg")
        if not text:
            raise HTTPException(422, "empty transcription")
        return {"transcript": text,
                **add_note(NoteIn(text=text), x_telegram_user_id, x_internal_token)}

    @app.post("/media")
    async def add_media(
            person: str = Form(...), tg_file_id: str | None = Form(None),
            caption: str | None = Form(None),
            file: UploadFile = File(...),
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            tenant_media = os.path.join(cfg.media_dir, str(eng.tenant_id))
            os.makedirs(tenant_media, exist_ok=True)
            ext = os.path.splitext(file.filename or "")[1] or ".jpg"
            path = os.path.join(tenant_media, secrets.token_hex(8) + ext)
            with open(path, "wb") as f:
                f.write(await file.read())
            mid, pid = eng.attach_media(person, path, tg_file_id, caption)
            name = con.execute(
                "SELECT canonical_name FROM person WHERE id=? AND tenant_id=?",
                (pid, eng.tenant_id)).fetchone()[0]
        return {"media_id": mid, "person_id": pid, "person": name}

    @app.get("/media/{person}")
    def list_media(
            person: str,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            rows = eng.get_media(person)
        if not rows:
            raise HTTPException(404, f"no photos for: {person}")
        return {"person": rows[0]["canonical_name"], "media": [
            {"media_id": r["id"], "tg_file_id": r["tg_file_id"],
             "caption": r["caption"], "url": f"/media/file/{r['id']}"}
            for r in rows]}

    @app.get("/media/file/{media_id}")
    def media_file(
            media_id: int,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            r = con.execute(
                "SELECT local_path FROM media WHERE id=? AND tenant_id=?",
                (media_id, eng.tenant_id)).fetchone()
        if not r or not os.path.exists(r["local_path"]):
            raise HTTPException(404, "not found")
        return FileResponse(r["local_path"])

    @app.post("/confirm")
    def confirm(
            body: ConfirmIn,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            try:
                eng.merge_person(body.dup_id, body.target_id)
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from exc
        return {"merged": body.dup_id, "into": body.target_id}

    @app.get("/ask")
    def ask(
            q: str, person: str | None = None, top: int = 5,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            rows = eng.ask(q, person=person, top=top)
        return {"results": [
            {"fact_id": r["id"], "person": r["canonical_name"],
             "category": r["category"], "text": r["text"],
             "is_loop": bool(r["is_loop"])} for r in rows]}

    def _synthesize(q: str, x_telegram_user_id: str | None,
                    x_internal_token: str | None) -> dict:
        """Answer a question: DB reads under the lock, LLM call outside it."""
        if llm is None:
            raise HTTPException(
                501, "synthesis needs llm.provider anthropic|groq in config.yaml")
        with lock:                       # detection+context read the DB
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            synth = Synthesizer(eng, llm)
            people = synth.detect_people(q)
            ctx = synth.context(q, people)
        prompt = answer_mod.PROMPT.format(
            date=time.strftime("%Y-%m-%d"), context=ctx, question=q)
        _log_llm_input("question synthesis", ctx, q)
        text = llm.complete(prompt, temperature=0.3)  # LLM call outside the db lock
        return {"answer": text, "people": [name for _, name in people]}

    @app.get("/answer")
    def answer(
            q: str,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        return _synthesize(q, x_telegram_user_id, x_internal_token)

    @app.get("/brief/{person}")
    def brief(
            person: str,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            items = eng.briefing(person)
        if not items:
            raise HTTPException(404, f"unknown person: {person}")
        return {"person": person, "briefing": [
            {"fact_id": f["id"], "score": round(s, 2), "text": f["text"],
             "is_loop": bool(f["is_loop"]), "event_date": f["event_date"],
             "event_time": f["event_time"]}
            for s, f in items]}

    @app.get("/slice/{person}")
    def slc(
            person: str,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            return {"slice": slice_person(eng, person)}

    @app.get("/people")
    def people(
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            rows = con.execute(
                "SELECT p.id, p.canonical_name, p.kind, "
                "(SELECT COUNT(*) FROM fact f WHERE f.tenant_id=p.tenant_id "
                "AND f.status='active' AND (f.person_id=p.id OR EXISTS ("
                "SELECT 1 FROM fact_participant fp WHERE fp.tenant_id=f.tenant_id "
                "AND fp.fact_id=f.id AND fp.person_id=p.id))) facts, "
                "(SELECT COUNT(*) FROM fact f WHERE f.tenant_id=p.tenant_id "
                "AND f.status='active' AND f.is_loop=1 AND (f.person_id=p.id OR EXISTS ("
                "SELECT 1 FROM fact_participant fp WHERE fp.tenant_id=f.tenant_id "
                "AND fp.fact_id=f.id AND fp.person_id=p.id))) open_loops "
                "FROM person p "
                "WHERE p.tenant_id=? AND p.kind != 'self' "
                "ORDER BY p.kind='person' DESC, p.canonical_name",
                (eng.tenant_id,)).fetchall()
        return {"people": [dict(r) for r in rows]}

    @app.get("/facts")
    def facts(
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        """Active facts with ids — the lookup list for POST /forget/{fact_id}."""
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            rows = con.execute(
                "SELECT f.id, f.text, f.category, f.is_loop, p.canonical_name "
                "FROM fact f JOIN person p ON p.id=f.person_id "
                "WHERE f.tenant_id=? AND f.status='active' "
                "ORDER BY f.id DESC",
                (eng.tenant_id,)).fetchall()
        return {"facts": [
            {"fact_id": r["id"], "person": r["canonical_name"],
             "category": r["category"], "text": r["text"],
             "is_loop": bool(r["is_loop"])} for r in rows]}

    @app.get("/graph")
    def graph(
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        """Full tenant graph for inspection: every node + every active edge.

        Unlike /slice (token-lean LLM context for one person), this is the
        human dump — including SELF as 'me' so friend-of-a-friend chains are
        visible."""
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            nodes = con.execute(
                "SELECT id, canonical_name, kind, importance FROM person "
                "WHERE tenant_id=? ORDER BY kind='self' DESC, kind='person' DESC, "
                "canonical_name",
                (eng.tenant_id,)).fetchall()
            edges = con.execute(
                "SELECT e.rowid AS id, e.person_a, e.person_b, e.relation, e.attrs, "
                "pa.canonical_name na, pb.canonical_name nb "
                "FROM edge e "
                "JOIN person pa ON pa.id=e.person_a "
                "JOIN person pb ON pb.id=e.person_b "
                "WHERE e.tenant_id=? AND e.status='active' "
                "ORDER BY e.person_a, e.relation, e.person_b",
                (eng.tenant_id,)).fetchall()
        out_edges = []
        for e in edges:
            try:
                attrs = json.loads(e["attrs"]) if e["attrs"] else None
            except (ValueError, TypeError):
                attrs = None
            out_edges.append({
                "edge_id": e["id"],
                "a": e["person_a"], "a_name": e["na"],
                "relation": e["relation"],
                "b": e["person_b"], "b_name": e["nb"],
                "attrs": attrs or None,
            })
        return {
            "nodes": [{"id": n["id"], "name": n["canonical_name"],
                       "kind": n["kind"],
                       "importance": n["importance"]} for n in nodes],
            "edges": out_edges,
        }

    @app.post("/loops/{fact_id}/resolve")
    def resolve(
            fact_id: int,
            x_telegram_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
    ):
        with lock:
            eng = _require_tenant(x_telegram_user_id, x_internal_token)
            if not eng._owns_fact(fact_id):
                raise HTTPException(404, f"unknown fact: {fact_id}")
            eng.resolve_loop(fact_id)
        return {"resolved": fact_id}

    # Expose for tests that need to inject tenant without going through Depends.
    app.state.make_engine = _require_tenant  # type: ignore[attr-defined]
    app.state.lock = lock                    # type: ignore[attr-defined]
    return app


def main():
    import uvicorn
    cfg = cfg_mod.load(sys.argv[1] if len(sys.argv) > 1 else None)
    uvicorn.run(create_app(cfg), host=cfg.server.host, port=cfg.server.port)


if __name__ == "__main__":
    main()
