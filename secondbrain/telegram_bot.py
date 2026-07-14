"""Telegram bot -> HTTP server -> engine. Long-polling, stdlib only.

  python -m secondbrain.telegram_bot [config.yaml]

Usage in chat:
  (any plain text)        -> POST /message: the server classifies the intent
                             (note | question | photo | chitchat) and routes it.
                             The bot renders the result; it never guesses.
  (voice/audio message)   -> transcribed (whisper-large-v3-turbo) and saved as note
  (photo + caption)       -> photo attached to the person named in the caption
  /photo <person>         -> sends that person's latest photo
  /note <text>            -> force-save as a note (bypass classification)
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
import sys
import urllib.parse
import urllib.request

from . import config as cfg_mod
from .stt import multipart

_HELP_TEXT = (
    "Second Brain bot\n"
    "\n"
    "Just talk to me — I work out what you meant:\n"
    "• 'Rashid is my flatmate' -> I remember it\n"
    "• 'who is rashid' -> I answer from what I remember\n"
    "• 'actually he works at Zoho, not Infosys' -> I correct it\n"
    "• 'show me a picture of Arjun' -> I send the photo\n"
    "• Voice or audio -> I transcribe and remember it\n"
    "• Photo with a person's name in the caption -> attached to that person\n"
    "\n"
    "Commands (when you want to be explicit):\n"
    "/help or /start - show this help\n"
    "/note <text> - force-save text as a note\n"
    "/answer <question> - ask the LLM directly\n"
    "/ask <query> - search stored facts\n"
    "/brief <person> - show the top-3 briefing for a person\n"
    "/people - list everyone in the graph\n"
    "/photo <person> - send that person's latest photo\n"
    "/confirm <dup_id> <target_id> - merge a gray-zone duplicate\n"
    "/done <fact_id> - resolve an open loop\n"
    "/forget <fact_id> - retract a fact I got wrong"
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
        return f"🎙 \"{r['transcript']}\"\n" + self._render_note(r)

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

    def _render_note(self, r: dict) -> str:
        lines = [f"saved {len(r['facts'])} fact(s):"]
        lines += [f"• [{f['canonical_name']}] {f['text']}" for f in r["facts"]]
        for p in r["pending_confirms"]:
            lines.append(f"⚠️ '{p['mention']}' may be person #{p['person_id']} "
                         f"(P={p['p']}) → /confirm {p['dup_id']} {p['person_id']}")
        return "\n".join(lines)

    def _render_correction(self, r: dict) -> str:
        lines = []
        for f in r["retracted_facts"]:
            lines.append(f"🚫 forgot: {f['text']}  (#{f['id']})")
        for e in r["retracted_edges"]:
            lines.append(f"🚫 unlinked: {e['relation']}")
        for f in r["facts"]:
            lines.append(f"✅ [{f['canonical_name']}] {f['text']}")
        for p in r["pending_retractions"]:
            lines.append(f"❓ also forget '{p['text']}'? (#{p['fact_id']}) "
                         f"→ /forget {p['fact_id']}")
        return "\n".join(lines) or "nothing to correct — I had no record of that"

    def _render_answer(self, r: dict) -> str:
        tail = ("\n\n(based on: " + ", ".join(r["people"]) + ")"
                if r.get("people") else "")
        return r["answer"] + tail

    def handle(self, chat_id: int, text: str) -> str | None:
        try:
            if text.startswith("/note "):     # explicit override: force ingest
                return self._render_note(
                    _http("POST", f"{self.api}/notes", {"text": text[6:]}))
            if text.startswith("/answer "):
                return self.answer(text[8:])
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
                    f"{p['canonical_name']}"
                    + (f" [{p['kind']}]" if p.get("kind", "person") != "person" else "")
                    + f" — {p['facts']} facts"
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
            if text.startswith("/forget "):
                fid = int(text.split()[1])
                r = _http("POST", f"{self.api}/forget/{fid}")
                return f"🚫 forgot: {r['text']}"
            if text.startswith("/start") or text.startswith("/help"):
                return _HELP_TEXT
            # default: the server classifies the intent and routes it. The bot
            # never guesses what plain text meant — it only renders the result.
            r = _http("POST", f"{self.api}/message", {"text": text})
            kind = r["intent"]
            if kind == "photo":
                return self.photo_of(chat_id, r["person"])
            if kind == "chitchat":
                return "👋 tell me about someone, or ask me what I remember."
            if kind == "question":
                return self._render_answer(r)
            if kind == "correction":
                return self._render_correction(r)
            return self._render_note(r)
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
                msg = u.get("message") or u.get("edited_message") or {}
                chat = (msg.get("chat") or {}).get("id")
                if chat is None:      # my_chat_member, callback_query, ...
                    continue
                uid = (msg.get("from") or {}).get("id")
                if not allow_all and uid not in allowed:
                    continue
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
        return self.handle(chat_id, text)


def main():
    cfg = cfg_mod.load(sys.argv[1] if len(sys.argv) > 1 else None)
    if not cfg.telegram.bot_token:
        sys.exit("telegram.bot_token missing in config.yaml")
    Bot(cfg).run()


if __name__ == "__main__":
    main()
