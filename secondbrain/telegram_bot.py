"""Telegram bot -> HTTP server -> engine. Long-polling, stdlib only.

  python -m secondbrain.telegram_bot [config.yaml]

Usage in chat:
  (any plain text)        -> saved as a note; replies with extracted facts
  (voice/audio message)   -> transcribed (whisper-large-v3-turbo) and saved as note
  (photo + caption)       -> photo attached to the person named in the caption
  /photo <person>         -> sends that person's latest photo
  "show me picture of X"  -> same, natural phrasing
  (text ending in "?")    -> answered by LLM reasoning over the graph
  /note <text>            -> force-save as a note (even if it ends in "?")
  /ask <query>            -> hybrid retrieval
  /brief <person>         -> top-3 briefing
  /people                 -> everyone in the graph
  /confirm <dup> <target> -> merge gray-zone match
  /done <fact_id>         -> resolve an open loop

Auth: if telegram.allowed_user_ids is non-empty, only those Telegram user ids
are served. An empty list allows everyone.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.parse
import urllib.request

from . import config as cfg_mod
from .stt import multipart

_PHOTO_ASK = re.compile(r"(?:photo|picture|pic|image)s?\s+of\s+(.+)", re.I)
_HELP_TEXT = (
    "Second Brain bot\n"
    "\n"
    "What you can send:\n"
    "• Plain text -> save it as a note\n"
    "• Text ending with '?' -> ask a question over your memory graph\n"
    "• /note <text> -> force-save text as a note\n"
    "• Voice or audio -> transcribe and save it\n"
    "• Photo with a person's name in the caption -> attach it to that person\n"
    "\n"
    "Commands:\n"
    "/help or /start - show this help\n"
    "/answer <question> - ask the LLM directly\n"
    "/ask <query> - search stored facts\n"
    "/brief <person> - show the top-3 briefing for a person\n"
    "/people - list everyone in the graph\n"
    "/photo <person> - send that person's latest photo\n"
    "/confirm <dup_id> <target_id> - merge a gray-zone duplicate\n"
    "/done <fact_id> - resolve an open loop\n"
    "\n"
    "Natural language shortcuts:\n"
    "• 'show me picture of Arjun' works like /photo Arjun"
)


def _http(method: str, url: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read())


def _http_multipart(url: str, fields: dict, files: dict) -> dict:
    body, ctype = multipart(fields, files)
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()


class Bot:
    def __init__(self, cfg: cfg_mod.Config):
        self.cfg = cfg
        self.tg = f"https://api.telegram.org/bot{cfg.telegram.bot_token}"
        self.api = cfg.telegram.server_url.rstrip("/")
        self.offset = 0

    def send(self, chat_id: int, text: str) -> None:
        _http("POST", f"{self.tg}/sendMessage",
              {"chat_id": chat_id, "text": text})

    def send_photo(self, chat_id: int, media: dict) -> None:
        if media.get("tg_file_id"):                 # zero-bandwidth resend
            _http("POST", f"{self.tg}/sendPhoto",
                  {"chat_id": chat_id, "photo": media["tg_file_id"]})
        else:
            data = _download(f"{self.api}{media['url']}")
            _http_multipart(f"{self.tg}/sendPhoto", {"chat_id": str(chat_id)},
                            {"photo": ("photo.jpg", data, "image/jpeg")})

    def _tg_file(self, file_id: str) -> bytes:
        info = _http("GET", f"{self.tg}/getFile?file_id={file_id}")
        path = info["result"]["file_path"]
        return _download(f"https://api.telegram.org/file/"
                         f"bot{self.cfg.telegram.bot_token}/{path}")

    def handle_voice(self, file_id: str, filename: str) -> str:
        audio = self._tg_file(file_id)
        r = _http_multipart(f"{self.api}/notes/audio", {},
                            {"file": (filename, audio, "application/octet-stream")})
        lines = [f"🎙 \"{r['transcript']}\"", f"saved {len(r['facts'])} fact(s):"]
        lines += [f"• [{f['canonical_name']}] {f['text']}" for f in r["facts"]]
        for p in r["pending_confirms"]:
            lines.append(f"⚠️ '{p['mention']}' same as person #{p['person_id']}? "
                         f"(P={p['p']}) → /confirm <dup_id> {p['person_id']}")
        return "\n".join(lines)

    def handle_photo(self, file_id: str, caption: str) -> str:
        person = caption.replace("person:", "").strip()
        if not person:
            return "add a caption with the person's name to attach the photo"
        img = self._tg_file(file_id)
        r = _http_multipart(f"{self.api}/media",
                            {"person": person, "tg_file_id": file_id,
                             "caption": caption},
                            {"file": ("photo.jpg", img, "image/jpeg")})
        return f"📷 photo attached to {r['person']}"

    def photo_of(self, chat_id: int, person: str) -> str | None:
        try:
            r = _http("GET", f"{self.api}/media/"
                      + urllib.parse.quote(person.strip()))
        except Exception:                                          # noqa: BLE001
            return f"no photos of {person}"
        self.send_photo(chat_id, r["media"][0])
        return None

    # ---- command handlers ----
    def answer(self, question: str) -> str:
        r = _http("GET", f"{self.api}/answer?"
                  + urllib.parse.urlencode({"q": question}))
        tail = ("\n\n(based on: " + ", ".join(r["people"]) + ")"
                if r.get("people") else "")
        return r["answer"] + tail

    def handle(self, text: str) -> str:
        try:
            if text.startswith("/note "):
                text = text[6:]
            elif text.startswith("/answer "):
                return self.answer(text[8:])
            elif text.rstrip().endswith("?"):
                return self.answer(text)
            if text.startswith("/ask "):
                r = _http("GET", f"{self.api}/ask?"
                          + urllib.parse.urlencode({"q": text[5:]}))
                return "\n".join(f"• [{x['person']}] {x['text']}"
                                 for x in r["results"]) or "nothing found"
            if text.startswith("/brief "):
                r = _http("GET", f"{self.api}/brief/"
                          + urllib.parse.quote(text[7:].strip()))
                return "\n".join(
                    ("🔁 " if x["is_loop"] else "• ") + x["text"]
                    + (f"  (#{x['fact_id']})" if x["is_loop"] else "")
                    for x in r["briefing"])
            if text.startswith("/people"):
                r = _http("GET", f"{self.api}/people")
                return "\n".join(
                    f"{p['canonical_name']} — {p['facts']} facts"
                    + (f", {p['open_loops']} open" if p["open_loops"] else "")
                    for p in r["people"]) or "graph is empty"
            if text.startswith("/confirm "):
                dup, target = map(int, text.split()[1:3])
                _http("POST", f"{self.api}/confirm",
                      {"dup_id": dup, "target_id": target})
                return f"merged #{dup} → #{target}"
            if text.startswith("/done "):
                fid = int(text.split()[1])
                _http("POST", f"{self.api}/loops/{fid}/resolve")
                return f"loop #{fid} resolved ✓"
            if text.startswith("/start") or text.startswith("/help"):
                return _HELP_TEXT
            # default: plain text = ingest a note
            r = _http("POST", f"{self.api}/notes", {"text": text})
            lines = [f"saved {len(r['facts'])} fact(s):"]
            lines += [f"• [{f['canonical_name']}] {f['text']}" for f in r["facts"]]
            for p in r["pending_confirms"]:
                lines.append(f"⚠️ '{p['mention']}' same as person #{p['person_id']}? "
                             f"(P={p['p']}) → /confirm <dup_id> {p['person_id']}")
            return "\n".join(lines)
        except urllib.error.HTTPError as e:
            return f"error: {e.code} {e.read().decode()[:200]}"
        except Exception as e:                                    # noqa: BLE001
            return f"error: {e}"

    # ---- long-poll loop ----
    def run(self) -> None:
        allowed = set(self.cfg.telegram.allowed_user_ids)
        allow_all = not allowed
        print("bot up; allowed users: "
              + ("ALL" if allow_all else str(sorted(allowed))))
        while True:
            updates = _http("GET", f"{self.tg}/getUpdates?"
                            + urllib.parse.urlencode({
                                "offset": self.offset,
                                "timeout": self.cfg.telegram.poll_timeout}))
            for u in updates.get("result", []):
                self.offset = u["update_id"] + 1
                msg = u.get("message") or {}
                uid = (msg.get("from") or {}).get("id")
                if not allow_all and uid not in allowed:
                    continue
                chat = msg["chat"]["id"]
                try:
                    reply = self.route(chat, msg)
                except Exception as e:                             # noqa: BLE001
                    reply = f"error: {e}"
                if reply:
                    self.send(chat, reply)

    def route(self, chat_id: int, msg: dict) -> str | None:
        voice = msg.get("voice") or msg.get("audio")
        if voice:
            ext = ".ogg" if "voice" in msg else ".m4a"
            return self.handle_voice(voice["file_id"], "audio" + ext)
        if msg.get("photo"):
            biggest = max(msg["photo"], key=lambda p: p.get("file_size", 0))
            return self.handle_photo(biggest["file_id"], msg.get("caption", ""))
        text = msg.get("text")
        if not text:
            return None
        if text.startswith("/photo "):
            return self.photo_of(chat_id, text[7:])
        m = _PHOTO_ASK.search(text)
        if m and len(text) < 60:                 # natural ask, not a long note
            return self.photo_of(chat_id, m.group(1).rstrip("?. "))
        return self.handle(text)


def main():
    cfg = cfg_mod.load(sys.argv[1] if len(sys.argv) > 1 else None)
    if not cfg.telegram.bot_token:
        sys.exit("telegram.bot_token missing in config.yaml")
    Bot(cfg).run()


if __name__ == "__main__":
    main()
