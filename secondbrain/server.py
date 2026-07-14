"""HTTP API over the engine. One process owns the SQLite file; every
client (Telegram bot, future phone app, curl) goes through this.

  python -m secondbrain.server [config.yaml]

Endpoints:
  GET  /health
  POST /notes            {"text": "..."}        -> saved facts + pending confirms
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

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import config as cfg_mod
from . import db
from .answer import Synthesizer
from .cli import slice_person
from .engine import Engine


class NoteIn(BaseModel):
    text: str


class ConfirmIn(BaseModel):
    dup_id: int
    target_id: int


def create_app(cfg: cfg_mod.Config | None = None) -> FastAPI:
    cfg = cfg or cfg_mod.load()
    con = db.connect(cfg.db_path, check_same_thread=False)
    con.execute("PRAGMA busy_timeout=5000")
    eng = Engine(con, cfg_mod.build_extractor(cfg))
    stt = cfg_mod.build_transcriber(cfg)
    llm = cfg_mod.build_llm(cfg)
    synth = Synthesizer(eng, llm) if llm else None
    os.makedirs(cfg.media_dir, exist_ok=True)
    lock = threading.Lock()          # single SQLite conn, serialized access
    app = FastAPI(title="secondbrain", version="0.1")

    @app.get("/health")
    def health():
        with lock:
            n = con.execute("SELECT COUNT(*) FROM person").fetchone()[0]
        return {"ok": True, "people": n, "provider": cfg.llm.provider}

    @app.post("/notes")
    def add_note(body: NoteIn):
        with lock:
            pending = eng.ingest(body.text, auto_confirm=False)
            nid = con.execute("SELECT MAX(id) FROM note").fetchone()[0]
            facts = con.execute(
                "SELECT f.id, f.text, f.category, f.is_loop, p.canonical_name "
                "FROM fact f JOIN person p ON p.id=f.person_id "
                "WHERE f.source_note_id=?", (nid,)).fetchall()
        return {
            "note_id": nid,
            "facts": [dict(f) for f in facts],
            "pending_confirms": [
                {"mention": p.mention, "person_id": p.person_id, "p": round(p.p, 2)}
                for p in pending],
        }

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

    @app.get("/answer")
    def answer(q: str):
        if synth is None:
            raise HTTPException(
                501, "synthesis needs llm.provider anthropic|groq in config.yaml")
        with lock:                       # detection+context read the DB
            people = synth.detect_people(q)
            ctx = synth.context(q, people)
        import time as _t
        from .answer import PROMPT
        text = synth.client.complete(          # LLM call OUTSIDE the db lock
            PROMPT.format(date=_t.strftime("%Y-%m-%d"), context=ctx, question=q),
            temperature=0.3)
        return {"answer": text, "people": people}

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
                "SELECT p.id, p.canonical_name, COUNT(f.id) facts, "
                "SUM(CASE WHEN f.is_loop=1 AND f.status='active' THEN 1 ELSE 0 END) open_loops "
                "FROM person p LEFT JOIN fact f ON f.person_id=p.id "
                "GROUP BY p.id ORDER BY p.canonical_name").fetchall()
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
