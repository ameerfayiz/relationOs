"""HTTP API over the engine. One process owns the SQLite file; every
client (Telegram bot, future phone app, curl) goes through this.

  python -m secondbrain.server [config.yaml]

Endpoints:
  GET  /health
  POST /message          {"text": "..."}        -> intent-classified + routed
  POST /notes            {"text": "..."}        -> saved facts + pending confirms
  POST /correct          {"text": "..."}        -> supersede wrong facts/edges
  POST /forget/{fact_id}                        -> retract one fact by id
  POST /confirm          {"dup_id": 2, "target_id": 1}
  GET  /ask?q=...&person=...&top=5
  GET  /brief/{person}
  GET  /slice/{person}
  GET  /people
  POST /loops/{fact_id}/resolve
"""
from __future__ import annotations

import os
import secrets
import sys
import threading
import time

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import answer as answer_mod
from . import config as cfg_mod
from . import db
from . import intent as intent_mod
from .answer import Synthesizer
from .cli import slice_person
from .engine import Engine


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
    eng = Engine(con, cfg_mod.build_extractor(cfg))
    stt = cfg_mod.build_transcriber(cfg)
    llm = cfg_mod.build_llm(cfg)
    synth = Synthesizer(eng, llm) if llm else None
    classifier = cfg_mod.build_intent_classifier(cfg)
    corrector = cfg_mod.build_corrector(cfg, eng, synth)
    os.makedirs(cfg.media_dir, exist_ok=True)
    lock = threading.Lock()          # single SQLite conn, serialized access
    app = FastAPI(title="secondbrain", version="0.1")

    @app.get("/health")
    def health():
        with lock:
            n = con.execute("SELECT COUNT(*) FROM person").fetchone()[0]
        return {"ok": True, "people": n, "provider": cfg.llm.provider}

    def _note_response(result: dict):
        """Render either a completed ingest or one pending reference choice."""
        nid = result["note_id"]
        facts = con.execute(
            "SELECT f.id, f.text, f.category, f.is_loop, p.canonical_name "
            "FROM fact f JOIN person p ON p.id=f.person_id "
            "WHERE f.source_note_id=?", (nid,)).fetchall()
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
    def add_note(body: NoteIn):
        with lock:
            return _note_response(eng.defer_or_ingest(body.text))

    @app.post("/references/{reference_id}/select")
    def select_reference(reference_id: int, body: ReferenceSelectionIn):
        """Choose one existing entity for a held contextual reference."""
        with lock:
            try:
                return _note_response(eng.select_reference(
                    reference_id, body.candidate_id))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

    @app.post("/message")
    def message(body: NoteIn):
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
            return {"intent": intent.kind, **_synthesize(intent.text)}
        if intent.kind == intent_mod.CORRECTION:
            return {"intent": intent.kind, **correct(NoteIn(text=intent.text))}
        return {"intent": intent_mod.NOTE, **add_note(NoteIn(text=intent.text))}

    @app.post("/correct")
    def correct(body: NoteIn):
        """Retract what the correction contradicts, assert what it says.
        Nothing is deleted — superseded facts flip to 'stale' and keep their
        provenance. Uncertain targets come back as pending_retractions for the
        user to confirm; never silently retract."""
        with lock:
            r = corrector.apply(body.text)
            facts = con.execute(
                "SELECT f.id, f.text, p.canonical_name FROM fact f "
                "JOIN person p ON p.id=f.person_id WHERE f.source_note_id=?",
                (r.note_id,)).fetchall()
            retracted = [dict(x) for x in con.execute(
                "SELECT id, text FROM fact WHERE id IN (%s)"
                % (",".join("?" * len(r.retracted_facts)) or "NULL"),
                r.retracted_facts)] if r.retracted_facts else []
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
    def forget(fact_id: int):
        """Unambiguous manual retraction — briefings already show fact ids."""
        with lock:
            row = con.execute("SELECT id, text FROM fact WHERE id=?",
                              (fact_id,)).fetchone()
            if row is None:
                raise HTTPException(404, f"unknown fact: {fact_id}")
            eng.supersede_fact(fact_id)
        return {"forgotten": fact_id, "text": row["text"]}

    @app.post("/notes/audio")
    async def add_audio_note(file: UploadFile = File(...)):
        data = await file.read()
        text = stt.transcribe(data, file.filename or "audio.ogg")
        if not text:
            raise HTTPException(422, "empty transcription")
        return {"transcript": text, **add_note(NoteIn(text=text))}

    @app.post("/media")
    async def add_media(person: str = Form(...), tg_file_id: str | None = Form(None),
                        caption: str | None = Form(None),
                        file: UploadFile = File(...)):
        ext = os.path.splitext(file.filename or "")[1] or ".jpg"
        path = os.path.join(cfg.media_dir, secrets.token_hex(8) + ext)
        with open(path, "wb") as f:
            f.write(await file.read())
        with lock:
            mid, pid = eng.attach_media(person, path, tg_file_id, caption)
            name = con.execute("SELECT canonical_name FROM person WHERE id=?",
                               (pid,)).fetchone()[0]
        return {"media_id": mid, "person_id": pid, "person": name}

    @app.get("/media/{person}")
    def list_media(person: str):
        with lock:
            rows = eng.get_media(person)
        if not rows:
            raise HTTPException(404, f"no photos for: {person}")
        return {"person": rows[0]["canonical_name"], "media": [
            {"media_id": r["id"], "tg_file_id": r["tg_file_id"],
             "caption": r["caption"], "url": f"/media/file/{r['id']}"}
            for r in rows]}

    @app.get("/media/file/{media_id}")
    def media_file(media_id: int):
        with lock:
            r = con.execute("SELECT local_path FROM media WHERE id=?",
                            (media_id,)).fetchone()
        if not r or not os.path.exists(r["local_path"]):
            raise HTTPException(404, "not found")
        return FileResponse(r["local_path"])

    @app.post("/confirm")
    def confirm(body: ConfirmIn):
        with lock:
            eng.merge_person(body.dup_id, body.target_id)
        return {"merged": body.dup_id, "into": body.target_id}

    @app.get("/ask")
    def ask(q: str, person: str | None = None, top: int = 5):
        with lock:
            rows = eng.ask(q, person=person, top=top)
        return {"results": [
            {"fact_id": r["id"], "person": r["canonical_name"],
             "category": r["category"], "text": r["text"],
             "is_loop": bool(r["is_loop"])} for r in rows]}

    def _synthesize(q: str) -> dict:
        """Answer a question: DB reads under the lock, LLM call outside it."""
        if synth is None:
            raise HTTPException(
                501, "synthesis needs llm.provider anthropic|groq in config.yaml")
        with lock:                       # detection+context read the DB
            people = synth.detect_people(q)
            ctx = synth.context(q, people)
        text = synth.client.complete(          # LLM call OUTSIDE the db lock
            answer_mod.PROMPT.format(date=time.strftime("%Y-%m-%d"),
                                     context=ctx, question=q),
            temperature=0.3)
        return {"answer": text, "people": [name for _, name in people]}

    @app.get("/answer")
    def answer(q: str):
        return _synthesize(q)

    @app.get("/brief/{person}")
    def brief(person: str):
        with lock:
            items = eng.briefing(person)
        if not items:
            raise HTTPException(404, f"unknown person: {person}")
        return {"person": person, "briefing": [
            {"fact_id": f["id"], "score": round(s, 2), "text": f["text"],
             "is_loop": bool(f["is_loop"]), "event_date": f["event_date"],
             "event_time": f["event_time"]}
            for s, f in items]}

    @app.get("/slice/{person}")
    def slc(person: str):
        with lock:
            return {"slice": slice_person(eng, person)}

    @app.get("/people")
    def people():
        with lock:
            rows = con.execute(
                "SELECT p.id, p.canonical_name, p.kind, COUNT(f.id) facts, "
                "SUM(CASE WHEN f.is_loop=1 AND f.status='active' THEN 1 ELSE 0 END) open_loops "
                "FROM person p LEFT JOIN fact f ON f.person_id=p.id "
                "WHERE p.kind != 'self' "
                "GROUP BY p.id ORDER BY p.kind='person' DESC, p.canonical_name"
            ).fetchall()
        return {"people": [dict(r) for r in rows]}

    @app.post("/loops/{fact_id}/resolve")
    def resolve(fact_id: int):
        with lock:
            eng.resolve_loop(fact_id)
        return {"resolved": fact_id}

    return app


def main():
    import uvicorn
    cfg = cfg_mod.load(sys.argv[1] if len(sys.argv) > 1 else None)
    uvicorn.run(create_app(cfg), host=cfg.server.host, port=cfg.server.port)


if __name__ == "__main__":
    main()
