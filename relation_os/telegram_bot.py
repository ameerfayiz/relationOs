"""Telegram bot -> HTTP server -> engine. Long-polling, stdlib only.

  python -m relation_os.telegram_bot [config.yaml]

Usage in chat:
  (any plain text)        -> POST /message: the server classifies the intent
                             (note | question | photo | chitchat) and routes it.
                             The bot renders the result; it never guesses.
  (voice/audio message)   -> transcribed (whisper-large-v3-turbo) and saved as note
  (photo + caption)       -> photo attached to the person named in the caption
  (.csv/.vcf attachment)  -> bulk contact import: ADDS people (one note per file)
  (.ics attachment)       -> calendar import: ADDS meetings (attendees as contacts)
  (.txt attachment)       -> WhatsApp chat export: the days you talked, as touches
  (.json attachment)      -> graph restore from an /export dump: REPLACES the
                             whole graph, so it always asks before it wipes
  /photo <person>         -> sends that person's latest photo
  /note <text>            -> force-save as a note (bypass classification)
  /answer <question>      -> ask the LLM directly (bypass classification)
  /ask <query>            -> hybrid retrieval
  /brief <person>         -> top-3 briefing
  /entities [page]        -> one page (50) of entities in the graph
  /facts [person]         -> active facts with ids (all, or one person's)
  /graph [person]         -> nodes + active edges (with edge ids); all, or
                             one person's connected neighborhood
  /merge <dup> <target>   -> merge gray-zone match
  /done <fact_id>         -> resolve an open loop
  /tag <names> = <circle> -> put people in a circle, new or old
  /circles [name]         -> your circles, or who is in one (tap to take out)
  /archive [name]         -> put someone or something away (bare: the shelf)
  /unarchive <name>       -> bring them back
  /delete <name>          -> forget someone or something whole (warns + confirms)
  /forget <fact_id>       -> retract a fact
  /delete-edge <edge_id>  -> retract an edge
  /briefings              -> what's coming up (pure read; never consumes a push)
  /week [next|last|date] [days] -> every occurrence day by day (GET /agenda), ◀ ▶ to browse
  /routines               -> repeating to-dos, done/missed per day (GET /routines)
  /export                 -> full tenant graph as a JSON document
  /import                 -> how to send a contact file or an export to restore
  /clear                  -> erase the whole graph (warns + confirms; no undo)
  /deleteaccount          -> erase the graph AND the account (warns + confirms)
  /timezone <IANA>        -> set your timezone (fixes "today"/"yesterday" for you)

Auth: if telegram.allowed_user_ids is non-empty, only those Telegram user ids
are served. An empty list allows everyone (a hosted bot with open signups).
Every request carries the sender's identity as X-User-Id: telegram:<user id>
(the bot is the `telegram` identity provider), so the server isolates that
user's graph; chat_id is only used for replies. The server's internal_token is
sent as X-Internal-Token on every call. Every call goes to the server's /v1 API.

Proactive briefings go to the allow-list, or, when signups are open, to every
Telegram identity the server knows (GET /v1/tenants/push-roster?provider=telegram).
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from . import config as cfg_mod
from .cli import event_suffix
from .stt import multipart

# The long-poll loop is a dispatcher; updates are handled on a worker pool so one
# user's slow synthesis never blocks another user (Phase 3.1). stdlib only.
_MAX_WORKERS = 8

# The wire contract for POST /clear (server.CLEAR_CONFIRM). Spelled out here
# rather than imported: this bot reaches the engine over HTTP only, and importing
# the server would pull FastAPI into the bot process. Pinned equal by
# test_clear_confirm_token_matches_the_server.
CLEAR_CONFIRM = "delete everything"
# Same rule for the API version this bot speaks (server.API_PREFIX), pinned
# equal by test_the_bot_speaks_the_servers_api_version.
API_PREFIX = "/v1"
# The identity namespace this client asserts users in (db.Identity.provider).
IDENTITY_PROVIDER = "telegram"
# An app links its account by opening t.me/<bot>?start=link_<code> (the code
# from POST /v1/auth/link): Telegram delivers it as "/start link_<code>", which
# is `/link <code>` — also typeable, for a phone without Telegram on it.
LINK_START_PREFIX = "link_"
# Sign-in providers as the user knows them (the server's provider names).
PROVIDER_NAMES = {"google": "Google", "telegram": "Telegram"}
# server.IDEMPOTENCY_HEADER, pinned equal by test. Every note-writing call
# carries "<chat_id>:<message_id>": one Telegram message is one request, so a
# retry of it can never save the note twice.
IDEMPOTENCY_HEADER = "Idempotency-Key"
# A request carrying an Idempotency-Key is safe to repeat, so it is retried on
# a transient failure (timeout, dropped connection, a restarting server behind
# a proxy); an unkeyed one never is. The policy of invariant 14, for this hop.
_RETRY_DELAYS = (1.0, 3.0)
_RETRY_STATUS = {502, 503, 504}
# The long poll against Telegram itself (invariant 14 for that hop): a dropped
# connection, a DNS failure, a 429 or a 5xx is transient and retried for as
# long as it lasts, waiting 1s, 2s, 4s … up to _POLL_MAX_WAIT_S (or longer when
# Telegram names its own `retry_after`), back to 1s after the next good poll.
# A fixed 1s retry logged a line a second for a whole outage. Anything else —
# 401 (a wrong bot_token), 404, 409 (another poller on this token) — is the
# operator's to fix and still stops the bot.
_POLL_MAX_WAIT_S = 60.0


def _poll_wait(failures: int, exc: BaseException | None = None) -> float | None:
    """Seconds to wait before poll attempt `failures`+1, or None when `exc`
    is not worth retrying (raise it)."""
    hint = 0.0
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code != 429 and exc.code < 500:
            return None
        try:
            hint = float(json.loads(exc.read() or b"{}")
                         .get("parameters", {}).get("retry_after", 0))
        except (ValueError, AttributeError, TypeError):
            hint = 0.0
    return max(hint, min(_POLL_MAX_WAIT_S, 2.0 ** max(0, failures - 1)))

# Page size the bot asks /entities for. The server clamps to its own ceiling
# (server.ENTITIES_MAX_PAGE) regardless — this is the readable-in-a-chat number,
# not the safety limit.
ENTITIES_PAGE = 50

# The week view's default span and ceiling. The ceiling is the server's
# (engine.AGENDA_MAX_DAYS — the bot never imports the engine; pinned equal by
# test): a larger ask is clamped here rather than refused there.
WEEK_DAYS = 7
WEEK_MAX_DAYS = 31
# A day of a routine's history strip, by the server's `state` (None = the
# routine does not occur that day).
ROUTINE_CELLS = {"done": "✅", "missed": "✗", "moved": "↷", "open": "○", None: "·"}
SHELF_CHIPS = 8                # bring-back chips one /archive reply offers
# Done chips one /week reply offers — a glanceable reply, not a form.
WEEK_CHIPS = 8

_HELP_TEXT = (
    "relationOs bot\n"
    "\n"
    "Just talk to me — I work out what you meant:\n"
    "• 'Rashid is my flatmate' -> I remember it\n"
    "• 'who is rashid' -> I answer from what I remember\n"
    "• 'actually he works at Zoho, not Infosys' -> I correct it\n"
    "• edit a message you sent -> I replace what I saved from it\n"
    "• 'show me a picture of Arjun' -> I send the photo\n"
    "• Voice or audio -> I transcribe and remember it\n"
    "• Photo with a person's name in the caption -> attached to that person\n"
    "• A .csv/.vcf contact file -> I import those contacts\n"
    "• A calendar .ics export -> I import your meetings (and brief you 30 min "
    "before the next ones)\n"
    "• A WhatsApp chat export (.txt) -> I log the days you talked (dates only, "
    "never what was said)\n"
    "• A .json file from /export -> I restore that backup (I ask first: a "
    "restore replaces everything)\n"
    "\n"
    "Same name, or the wrong person? I keep two people apart:\n"
    "• 'she just got promoted' -> lands on whoever we were last talking "
    "about (you don't have to repeat the name)\n"
    "• 'met another Sahal, he's a trainer' -> I ask if this is a NEW Sahal "
    "(not the one I already know) before saving\n"
    "• 'Sahal works at CultGym now' when I have him at StudioKochi -> I ask: "
    "job change, or a different Sahal?\n"
    "• 'that was another Sahal, not the photographer' -> I move that note "
    "onto a new Sahal (nothing is lost)\n"
    "• 'it was Shahal, not Sahal' -> I move it onto Shahal instead\n"
    "• 'my wife is Dishana, I call her Disha' -> both names now reach her\n"
    "\n"
    "Commands (when you want to be explicit):\n"
    "/help or /start - show this help\n"
    "/note <text> - force-save text as a note\n"
    "/answer <question> - ask the LLM directly\n"
    "/ask <query> - search stored facts\n"
    "/search <words> - search your own notes, word for word\n"
    "/brief <person> - show the top-3 briefing for a person\n"
    "/entities [page] - list entities, 50 per page (/entities 2 for the next)\n"
    "/facts [person] - list active facts with ids (all, or one person's)\n"
    "/me - what I know about you: what you told me, your people, how you "
    "keep in touch lately, who is slipping\n"
    "/graph [person] - show nodes and active edges (with edge ids; all, "
    "or one person's connected neighborhood)\n"
    "/photo <person> - send that person's latest photo\n"
    "/merge <dup_id> <target_id> - merge a gray-zone duplicate\n"
    "/split <fact_id> - that fact was a DIFFERENT person with the same name; "
    "move that note's facts onto a new person\n"
    "/alias <name> = <nickname> - teach me another name for someone "
    "(e.g. /alias Dishana = Disha)\n"
    "/done <fact_id> - resolve an open loop\n"
    "/every <name> <2w|1m|90d|off> - keep in touch: nudge me when it's been longer\n"
    "/tag <name>, <name> = <circle> - put people in a circle, new or old; me = you "
    "(/every <circle> <2m> sets a rhythm for all of them)\n"
    "/circles [name] - your circles, or who is in one (tap to take someone out)\n"
    "/archive [name] - put someone or something away: in no list, no nudges, "
    "still there when you ask (on its own: what you put away)\n"
    "/unarchive <name> - bring them back\n"
    "/delete <name> - forget someone or something completely (asks first; no undo)\n"
    "/forget <fact_id> - retract a fact I got wrong\n"
    "/delete-edge <edge_id> - retract a wrong relationship\n"
    "/briefings - what's coming up in the next few days\n"
    "/week [next|last|YYYY-MM-DD] [days] - your calendar, day by day: plans, "
    "birthdays, routines (/week next, /week 14 for two weeks; ◀ ▶ to browse)\n"
    "/routines - your repeating to-dos over the last week: what you did, "
    "what you missed\n"
    "/export - send my whole graph back to you as a JSON file\n"
    "/import - how to import contacts, or restore a whole graph from /export\n"
    "/clear - erase everything I remember about you (asks first; no undo)\n"
    "/deleteaccount - delete your account and all your data (asks first; no undo)\n"
    "/timezone <IANA> - set your timezone (e.g. Asia/Kolkata)\n"
    "/link <code> - open the same memories in the phone app (the app gives "
    "you the code — or just tap its 'Link Telegram' button)\n"
    "/devices - where you're signed in; sign a lost phone out"
)

# Every command's usage line IS its /help line: one source, so a command can
# never be answered with a usage the help does not show. A `<...>` right after
# the name is a required argument; `[...]` is optional.
_ALIASES = {"/start": "/help", "/graphs": "/graph"}
_USAGE = {line.split()[0]: line for line in _HELP_TEXT.splitlines()
          if line.startswith("/")}


def _parse_command(text: str) -> tuple[str, str] | None:
    """('/brief', 'disha') for a slash command, None for plain text. Telegram
    appends '@<botname>' to a command tapped in a group; it names the bot,
    not the command."""
    if not text.startswith("/"):
        return None
    head, _, arg = text.strip().partition(" ")
    cmd = head.split("@", 1)[0].lower()
    arg = arg.strip()
    if cmd == "/start" and arg.startswith(LINK_START_PREFIX):
        return "/link", arg[len(LINK_START_PREFIX):]      # a deep link from the app
    return _ALIASES.get(cmd, cmd), arg


def _needs_arg(cmd: str) -> bool:
    return _USAGE[cmd].startswith(f"{cmd} <")


def _usage_text(cmd: str) -> str:
    return f"ℹ️ usage: {_USAGE[cmd]}"


@dataclass
class Reply:
    """A bot reply, optionally with tappable inline-keyboard buttons."""
    text: str
    buttons: list[list[dict]] | None = None


# One-tap touch chips: (channel, label). The channel names are the server's
# interaction vocabulary (extract.INTERACTIONS) — the bot never imports it.
TOUCH_CHIPS = (("call", "📞"), ("met", "☕"), ("message", "💬"))


_CATEGORY_WORDS = {"wrk": "work", "int": "interests", "fam": "family",
                   "hea": "health", "pre": "preferences", "evt": "events"}


def _render_profile(r: dict) -> str:
    """Your own card (`/me`): the server's computed profile — and its grounded
    summary when one is on — in a few glanceable lines. Every value is the
    server's (counts, cadence phrases); nothing here is inferred."""
    p, lines = r["profile"], ["👤 You"]
    summary = r.get("summary")
    if summary:
        lines.append("✍️ " + " ".join(s["text"] for s in summary["sentences"]))
    by_cat: dict[str, list[str]] = {}
    for f in p["about"]:
        by_cat.setdefault(f["category"], []).append(f["text"])
    lines += [f"• {_CATEGORY_WORDS.get(c, c)}: {'; '.join(t)}"
              for c, t in by_cat.items()]
    if not by_cat:
        lines.append("• nothing about you yet — tell me ('I work at …', "
                     "'I love hiking')")
    if p["relationships"]:
        lines.append("people: " + ", ".join(
            (f"{e['relation'].replace('_', ' ')} {e['name']}"
             if e["direction"] == "out"
             else f"your {e['relation'].replace('_', ' ')} {e['name']}")
            for e in p["relationships"]))
    pat = p["pattern"]
    if pat["people"]:
        mix = ", ".join(f"{n} {c}" for c, n in pat["channels"].items())
        most = ", ".join(f"{t['name']} ({t['days']}d)" for t in pat["top"])
        lines.append(f"last {pat['days']} days: {pat['people']} people · {mix}"
                     f" · most: {most}")
    else:
        lines.append(f"last {pat['days']} days: no conversations logged")
    for s in p["slipping"]:
        lines.append(f"☕ {s['name']} — {s['days']} days (you aim for "
                     f"{s['phrase']})")
    return "\n".join(lines)


def _touch_row(entity_id: int, name: str | None = None) -> list[dict]:
    """"I just called / met / messaged them" as one row of chips
    (`t:<entity_id>:<channel>`). `name` labels the row when a message carries
    several people's chips."""
    return [{"text": (f"{icon} {name}" if name else f"{icon} {channel}")[:64],
             "callback_data": f"t:{entity_id}:{channel}"}
            for channel, icon in TOUCH_CHIPS]


# Keep-in-touch rhythm chips (days); 0 = none. One spelling with /every.
CADENCE_CHIPS = (("2w", 14), ("1m", 30), ("3m", 90))
_CADENCE_UNIT = {"d": 1, "w": 7, "m": 30, "y": 365}


def _cadence_row(entity_id: int) -> list[dict]:
    return [{"text": f"🔁 {label}", "callback_data": f"e:{entity_id}:{days}"}
            for label, days in CADENCE_CHIPS]


def _days_label(days: int) -> str:
    """A rhythm chip's label: 14 -> '2 weeks', 30 -> 'month', 90 -> '3 months'."""
    if days % 30 == 0:
        n = days // 30
        return "month" if n == 1 else f"{n} months"
    if days == 365:
        return "year"
    if days % 7 == 0:
        n = days // 7
        return "week" if n == 1 else f"{n} weeks"
    return f"{days} days"


def _cadence_days(spec: str) -> int | None:
    """'2w' -> 14, '1m' -> 30, '90d' -> 90, 'off' -> 0; else None."""
    spec = spec.strip().lower()
    if spec in ("off", "never", "none", "no"):
        return 0
    m = re.fullmatch(r"(\d{1,4})\s*([dwmy])", spec)
    return int(m.group(1)) * _CADENCE_UNIT[m.group(2)] if m else None


def chunk_text(text: str, limit: int = 4096) -> list[str]:
    """Split text into chunks of at most `limit` chars, preferring line
    boundaries. A single line longer than `limit` is hard-split. Telegram rejects
    sendMessage payloads over 4096 chars with HTTP 400 (Phase 0.2)."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    buf = ""
    for line in text.split("\n"):
        while len(line) > limit:               # a single overlong line: hard split
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(line[:limit])
            line = line[limit:]
        piece = f"{buf}\n{line}" if buf else line
        if len(piece) > limit:                 # flush and start a fresh chunk
            chunks.append(buf)
            buf = line
        else:
            buf = piece
    if buf:
        chunks.append(buf)
    return chunks


def _page_arg(arg: str) -> int:
    """Parse the page number off a listing command. Junk means page 1 — a
    listing is a read; refusing it over a typo helps nobody."""
    arg = arg.strip()
    if arg.isdigit() and int(arg) > 0:
        return int(arg)
    return 1


def _page_footer(r: dict, shown: int, page: int, cmd: str) -> str:
    """'showing 1-50 of 213 · /entities 2 for the next page', or "" when the
    whole list fits on one page and the count would just be noise."""
    total, limit, offset = r["total"], r["limit"], r["offset"]
    if total <= limit and offset == 0:
        return ""
    first, last = offset + 1, offset + shown
    more = f" · {cmd} {page + 1} for the next page" if last < total else ""
    return f"\nshowing {first}-{last} of {total}{more}"


def _kind_tag(d: dict) -> str:
    """' [organisation]' after a name in a listing; a person needs no word."""
    return f" [{d['kind_word']}]" if d.get("kind_word") else ""


def describe(d: dict) -> str:
    """Human-recognisable label for an entity: 'Zoho (organisation, CEO is Sreedar Vembu)'.
    A confirm chip that says '/confirm 7 4' is unanswerable; this is the whole
    point of the chip — the user must be able to tell WHICH one it means."""
    bits = [b for b in (d.get("kind_word"), d.get("hint")) if b]
    return d.get("name", "?") + (f" ({', '.join(bits)})" if bits else "")


def _which(amb: dict, data: str) -> Reply:
    """"Which Arjun?" for a command that names someone: one chip per candidate,
    `data` with the chosen id in its {}."""
    return Reply(f"❓ Which {amb['reference']} did you mean?",
                 [[{"text": f"• {describe(c)}"[:64],
                    "callback_data": data.format(c["id"])}]
                  for c in amb["candidates"]])


def _bring_back_chip(entity_id: int, name: str) -> dict:
    return {"text": f"📤 bring back {name}"[:64], "callback_data": f"ar:{entity_id}:0"}


def _tap_key(cq: dict, what: str) -> str | None:
    """A tap's idempotency key: the message the chip rides on and what it
    does, so a double tap or a retry is one request."""
    msg = cq.get("message") or {}
    if msg.get("message_id") is None:
        return None
    return f"{(msg.get('chat') or {}).get('id')}:{msg['message_id']}:{what}"


def _yearly_words(f: dict) -> str:
    """What someone's birthday or anniversary says beside its name (the
    server's words): " · turns 30 · last gift: … · remember: …"."""
    return "".join(f" · {f[k]}" for k in ("turns", "gift", "hint") if f.get(k))


def _week_days(arg: str) -> int:
    """`/week 14` = two weeks. Junk reads as the default (a listing is a read,
    like _page_arg); a span past the server's ceiling is clamped to it."""
    arg = arg.strip()
    if arg.isdigit() and int(arg) > 0:
        return min(int(arg), WEEK_MAX_DAYS)
    return WEEK_DAYS


# `/week next` / `/week last`: which neighbour of the current span to follow.
# The bot computes no date — it reads the server's `next`/`prev` start.
_WEEK_STEPS = {"next": "next", "last": "prev", "prev": "prev", "previous": "prev"}
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _week_args(arg: str) -> tuple[str | None, str | None, int]:
    """`/week [next|last|YYYY-MM-DD] [days]` -> (step, start, days), in any
    order. A date is passed through for the server to validate (it owns the
    calendar); a step names a neighbour the server computes; anything else is
    junk and reads as the default, like `_week_days`."""
    step = start = None
    days = WEEK_DAYS
    for word in arg.split():
        w = word.lower()
        if w in _WEEK_STEPS:
            step = _WEEK_STEPS[w]
        elif _ISO_DAY.fullmatch(w):
            start = w
        elif w.isdigit():
            days = _week_days(w)
    return step, start, days


def _week_nav(r: dict) -> list[dict]:
    """◀ ▶ under a /week reply: the server's own `prev`/`next` starts, the same
    span. `wk:<start>:<days>` is a read — a stale tap just shows that week."""
    row = [{"text": "◀ earlier", "callback_data": f"wk:{r['prev']}:{r['days']}"},
           {"text": "later ▶", "callback_data": f"wk:{r['next']}:{r['days']}"}]
    if r["start"] != r["today"]:
        row.insert(1, {"text": "today", "callback_data": f"wk:{r['today']}:{r['days']}"})
    return row


def _done_chip(fact_id: int, text: str) -> dict:
    """The reminder push's own `d:` callback: every loop closes by one route.
    For a routine it settles the occurrence nearest today — so the chip is
    offered only on a one-shot or on today's occurrence."""
    return {"text": f"✅ {text}"[:40], "callback_data": f"d:{fact_id}"}


def _next_time(resolved: dict) -> str:
    """A repeating loop done for this time says when it comes back."""
    nxt = resolved.get("next")
    return f" — next{event_suffix({'event_date': nxt})}" if nxt else ""


def _http(method: str, url: str, payload: dict | None = None,
          headers: dict | None = None) -> dict:
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    return _open(req, timeout=90, retry=IDEMPOTENCY_HEADER in hdrs)


def _http_multipart(url: str, fields: dict, files: dict,
                    headers: dict | None = None) -> dict:
    body, ctype = multipart(fields, files)
    hdrs = {"Content-Type": ctype}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs)
    return _open(req, timeout=180, retry=IDEMPOTENCY_HEADER in hdrs)


def _open(req: urllib.request.Request, timeout: float, retry: bool) -> dict:
    """Send once — or, for a keyed (idempotent) request, up to
    1 + len(_RETRY_DELAYS) times while the failure is transient. The last
    failure is raised unchanged, so callers render it as before."""
    delays = _RETRY_DELAYS if retry else ()
    for attempt in range(len(delays) + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:      # before URLError: a subclass
            if attempt == len(delays) or e.code not in _RETRY_STATUS:
                raise
        except (TimeoutError, urllib.error.URLError):
            if attempt == len(delays):
                raise
        time.sleep(delays[attempt])
    raise AssertionError("unreachable")


def _message_key(chat_id: int, msg: dict) -> str | None:
    """One Telegram message = one request: message_id is unique within its
    chat, so "<chat_id>:<message_id>" names this message for good. An EDIT keeps
    the message id but is a new request (new text): it is named by its edit
    time too, so the server never answers it with the original's receipt."""
    mid = msg.get("message_id")
    if mid is None:
        return None
    edited = msg.get("edit_date")
    return f"{chat_id}:{mid}" + ("" if edited is None else f":e{edited}")


def _revised_key(chat_id: int, msg: dict) -> str | None:
    """The key of the message an edit revises — always the ORIGINAL message's:
    the server follows the chain of earlier edits from there. None for a
    message that is not an edit."""
    mid = msg.get("message_id")
    if mid is None or msg.get("edit_date") is None:
        return None
    return f"{chat_id}:{mid}"


def _key_header(key: str | None) -> dict:
    return {IDEMPOTENCY_HEADER: key} if key else {}


def _error_detail(e: urllib.error.HTTPError) -> str:
    """The server's reason, unwrapped from FastAPI's {"detail": ...} envelope.

    urllib drops the body on raise, and the body is where the reason lives.
    Reads the stream once — never call twice on the same error.
    """
    raw = e.read().decode(errors="replace")[:500].strip()
    try:
        j = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(j, dict):
        return raw
    detail = j.get("detail", raw)
    if isinstance(detail, list):          # pydantic validation errors
        return "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d)
                         for d in detail) or raw
    return str(detail).strip()


# The user speaks English, not HTTP. Map the server's reason to a sentence.
# {rest} is whatever follows the first ": " in the reason ("unknown person: Ravi").
_FRIENDLY: list[tuple[str, str]] = [
    ("empty transcription",
     "🎙 I couldn't make out any speech in that recording — try again, "
     "a little closer to the mic."),
    ("try a shorter note",
     "😅 Couldn't process that — try a shorter note."),
    ("no contacts found in file",
     "📇 I couldn't find any contacts in that file.\nSend a contacts export with "
     "a name column (Name / Full Name / First Name) — a Google Contacts CSV or "
     "an iOS .vcf works as-is."),
    ("not a relation_os export",
     "♻️ That .json isn't one of my exports, so I left your graph alone.\n"
     "Send back a file I produced with /export — {rest}"),
    ("ai allowance", "🪫 {detail}. Nothing was saved."),          # this user's own daily limit
    ("not a photo", "📷 {detail}."),
    ("unknown timezone", "🕑 {detail}"),
    ("unknown person", "🤷 I don't know anyone called {rest} yet."),
    ("no photos for", "📷 I don't have any photos of {rest}."),
    ("unknown fact", "🤷 I don't have a fact #{rest} — /facts lists what I have."),
    ("unknown edge", "🤷 I don't have a relationship #{rest} — /graph lists them."),
    ("already resolved reference",
     "🤷 that choice isn't open any more — it's already been answered."),
    ("candidate is not offered", "🤷 that isn't one of the options I offered."),
    ("synthesis needs llm.provider",
     "⚙️ I need an LLM provider for that — set llm.provider in config.yaml."),
]

_BY_STATUS = {
    401: "🔒 I don't recognise you — this bot is restricted.",
    413: "📦 That file is too big for me — nothing was saved.",
    429: "⏳ I'm being rate-limited right now. Give it a moment and try again.",
    501: "⚙️ I need an LLM provider for that — set llm.provider in config.yaml.",
    # The server's model-provider boundary: the request wrote nothing.
    502: "⚙️ My language model refused that request — the server's LLM "
         "settings need a look. Nothing was saved.",
    503: "⏳ My language model is busy right now — nothing was saved. "
         "Send it again in a minute.",
}


def friendly_error(status: int, detail: str) -> str:
    """A failure the user can act on, instead of 'error: 422 {"detail":...}'."""
    low = detail.lower()
    rest = detail.split(": ", 1)[1].strip() if ": " in detail else detail
    for needle, template in _FRIENDLY:
        if needle in low:
            return template.format(detail=detail, rest=rest)
    if status in _BY_STATUS:
        return _BY_STATUS[status]
    if status == 404:
        return f"🤷 I don't have that — {detail}"
    if status == 422:
        return f"⚠️ I can't process this — {detail}"
    if status >= 500:
        return f"💥 Something broke on my side — {detail}. Try again in a moment?"
    return f"⚠️ {detail}"


def _http_error_text(e: urllib.error.HTTPError) -> str:
    return friendly_error(e.code, _error_detail(e))


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()


def _photo_person(caption: str) -> str:
    """Return an attachment target from a Telegram photo caption.

    ``person: Name`` remains the explicit way to attach a photo to somebody
    else. A photo inherently comes from its sender, so captions referring to
    "me", "my", or "myself" attach to the tenant's reserved SELF node via the
    literal ``user`` rather than creating a person called "This is me".
    """
    text = caption.strip()
    if text.lower().startswith("person:"):
        return text[len("person:"):].strip()
    if re.search(r"\b(?:me|my|myself)\b", text, re.I):
        return "user"
    return text


class Bot:
    def __init__(self, cfg: cfg_mod.Config):
        self.cfg = cfg
        self.tg = f"https://api.telegram.org/bot{cfg.telegram.bot_token}"
        self.server = cfg.telegram.server_url.rstrip("/")
        self.api = self.server + API_PREFIX       # every engine call goes here
        self.offset = 0
        # One lock per chat: a worker takes its chat's lock so a single user's
        # messages stay serialized (never overlapping) while different users run
        # concurrently. defaultdict so any chat_id is lockable on first sight.
        self._chat_locks: dict[int, threading.Lock] = defaultdict(threading.Lock)
        # A sent export waits here (per sender, not per chat — it is that user's
        # graph at stake) until they tap the warning. file_id, name, parked_at.
        self._pending_restore: dict[int, tuple[str, str, float]] = {}
        # A chat export waiting for "which Meera?" — (file_id, name, parked_at).
        self._pending_chat: dict[int, tuple[str, str, float]] = {}
        # A photo waiting for "which Arjun?" — (file_id, caption, parked_at).
        self._pending_photo: dict[int, tuple[str, str, float]] = {}
        # Same idea for /clear and /deleteaccount: the tap, not the command, is
        # the decision. scope ("graph" | "account", the server's ClearIn.scope),
        # parked_at.
        self._pending_clear: dict[int, tuple[str, float]] = {}
        self._pending_link: dict[int, tuple[str, float]] = {}   # uid -> (code, parked_at)
        # And for /delete <name>: (entity_id, name, parked_at).
        self._pending_delete: dict[int, tuple[int, str, float]] = {}

    def internal_headers(self) -> dict:
        """The bot's own credential: proof the caller is this bot."""
        token = self.cfg.server.internal_token
        return {"X-Internal-Token": token} if token else {}

    def tenant_headers(self, user_id: int | str) -> dict:
        """Identity assertion forwarded to the server on every engine call:
        this Telegram user, in the telegram identity namespace."""
        return {"X-User-Id": f"{IDENTITY_PROVIDER}:{user_id}",
                **self.internal_headers()}

    def send(self, chat_id: int, reply) -> None:
        """reply: a plain string, or a Reply carrying inline keyboard buttons."""
        if isinstance(reply, Reply):
            text, buttons = reply.text, reply.buttons
        else:
            text, buttons = reply, None
        chunks = chunk_text(text)
        for i, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk}
            if buttons and i == len(chunks) - 1:   # buttons ride the last chunk only
                payload["reply_markup"] = {"inline_keyboard": buttons}
            _http("POST", f"{self.tg}/sendMessage", payload)

    def send_photo(self, chat_id: int, media: dict,
                   user_id: int | None = None) -> None:
        if media.get("tg_file_id"):                 # zero-bandwidth resend
            _http("POST", f"{self.tg}/sendPhoto",
                  {"chat_id": chat_id, "photo": media["tg_file_id"]})
        else:
            url = f"{self.server}{media['url']}"   # the server returns a full path
            if user_id is not None:
                # FileResponse endpoints are tenant-scoped too.
                req = urllib.request.Request(
                    url, headers=self.tenant_headers(user_id))
                with urllib.request.urlopen(req, timeout=120) as r:
                    data = r.read()
            else:
                data = _download(url)
            _http_multipart(f"{self.tg}/sendPhoto", {"chat_id": str(chat_id)},
                            {"photo": ("photo.jpg", data, "image/jpeg")})

    def send_document(self, chat_id: int, filename: str, data: bytes,
                      mime: str = "application/json", caption: str = "") -> None:
        """Send bytes as a file attachment. A full graph export is far past the
        4096-char message cap, so it goes as a document, not chunked chat text."""
        fields = {"chat_id": str(chat_id)}
        if caption:
            fields["caption"] = caption[:1024]      # Telegram caption cap
        _http_multipart(f"{self.tg}/sendDocument", fields,
                        {"document": (filename, data, mime)})

    def _tg_file(self, file_id: str) -> bytes:
        info = _http("GET", f"{self.tg}/getFile?file_id={file_id}")
        path = info["result"]["file_path"]
        return _download(f"https://api.telegram.org/file/"
                         f"bot{self.cfg.telegram.bot_token}/{path}")

    def handle_voice(self, file_id: str, filename: str, user_id: int,
                     key: str | None = None) -> Reply:
        audio = self._tg_file(file_id)
        r = _http_multipart(f"{self.api}/notes/audio", {},
                            {"file": (filename, audio, "application/octet-stream")},
                            headers={**self.tenant_headers(user_id),
                                     **_key_header(key)})
        note = self._render_note(r)
        return Reply(f"🎙 \"{r['transcript']}\"\n{note.text}", note.buttons)

    def handle_photo(self, file_id: str, caption: str,
                     user_id: int) -> str | Reply:
        person = _photo_person(caption)
        if not person:
            return "add a caption with the person's name to attach the photo"
        return self._attach_photo(file_id, caption, user_id, {"person": person})

    def _attach_photo(self, file_id: str, caption: str, user_id: int,
                      whose: dict) -> str | Reply:
        """Send a photo on, for `whose` page (`person` or `entity_id`). A name
        two people carry is asked about like a chat export's partner: the photo
        is parked until the tap says who it is."""
        img = self._tg_file(file_id)
        r = _http_multipart(f"{self.api}/media",
                            {**whose, "tg_file_id": file_id, "caption": caption},
                            {"file": ("photo.jpg", img, "image/jpeg")},
                            headers=self.tenant_headers(user_id))
        amb = r.get("ambiguous")
        if amb:
            self._pending_photo[user_id] = (file_id, caption, time.time())
            return _which(amb, "pa:{}")
        return f"📷 photo attached to {r['person']}"

    def _run_photo(self, user_id: int, entity_id: int) -> str | Reply:
        pending = self._pending_photo.pop(user_id, None)
        if pending is None or time.time() - pending[2] > self.RESTORE_TTL:
            return "✋ that photo isn't waiting any more — send it again."
        return self._attach_photo(pending[0], pending[1], user_id,
                                  {"entity_id": str(entity_id)})

    CONTACT_EXTS = (".csv", ".vcf", ".vcard")
    GRAPH_EXTS = (".json",)
    CALENDAR_EXTS = (".ics",)
    CHAT_EXTS = (".txt",)
    RESTORE_TTL = 600.0            # seconds a parked restore stays tappable

    def handle_document(self, file_id: str, filename: str, user_id: int):
        """Two different imports, never conflated: a .csv/.vcf is a CONTACT import
        (it only adds people), a .json from /export is a GRAPH restore (it wipes
        first). The destructive one is parked behind a confirm, never run on
        arrival. Other documents are left alone — guessing at an arbitrary
        attachment would write junk into the graph."""
        name = filename or "upload"
        if name.lower().endswith(self.GRAPH_EXTS):
            return self._offer_restore(file_id, name, user_id)
        if name.lower().endswith(self.CALENDAR_EXTS):
            return self._import_calendar(file_id, name, user_id)
        if name.lower().endswith(self.CHAT_EXTS):
            return self._import_chat(file_id, name, user_id)
        if not name.lower().endswith(self.CONTACT_EXTS):
            return ("send a .csv or .vcf to import contacts, an .ics calendar "
                    "export, a WhatsApp chat export (.txt), or a .json from "
                    "/export to restore your whole graph "
                    "(other files aren't something I can read yet)")
        data = self._tg_file(file_id)
        # Errors are rendered by route()'s handler (friendly_error) — one path.
        r = _http_multipart(f"{self.api}/import/contacts", {},
                            {"file": (name, data, "application/octet-stream")},
                            headers=self.tenant_headers(user_id))
        lines = [f"📇 imported {name}: {len(r['created'])} new, "
                 f"{len(r['merged'])} merged into existing"]
        # A batch must not fire a confirm chip per row; near-duplicates are listed
        # for a later /merge — but still named, never as a bare id pair.
        for x in r["needs_review"]:
            lines.append(f"❓ is '{x['name']}' the same as {describe(x['target'])}? "
                         f"→ /merge {x['dup_id']} {x['target_id']}")
        return "\n".join(lines)

    @staticmethod
    def _skipped(skipped: dict) -> str:
        parts = [f"{n} {why}" for why, n in skipped.items() if n]
        return f" · skipped: {', '.join(parts)}" if parts else ""

    def _import_calendar(self, file_id: str, filename: str, user_id: int) -> str:
        data = self._tg_file(file_id)
        r = _http_multipart(f"{self.api}/import/calendar", {},
                            {"file": (filename, data, "text/calendar")},
                            headers=self.tenant_headers(user_id))
        lines = [f"📅 imported {filename}: {r['events']} meeting(s) — "
                 f"{len(r['created'])} new people, {len(r['merged'])} I already "
                 f"knew{self._skipped(r['skipped'])}"]
        for x in r["needs_review"]:
            lines.append(f"❓ is '{x['name']}' the same as {describe(x['target'])}? "
                         f"→ /merge {x['dup_id']} {x['target_id']}")
        return "\n".join(lines)

    def _import_chat(self, file_id: str, filename: str, user_id: int,
                     entity_id: int | None = None):
        """A WhatsApp export: the days you talked become touches. A chat
        partner with namesakes is asked like /facts asks — the file is parked
        (like a restore) until the tap names who it is."""
        data = self._tg_file(file_id)
        r = _http_multipart(f"{self.api}/import/chat",
                            {} if entity_id is None else {"entity_id": str(entity_id)},
                            {"file": (filename, data, "text/plain")},
                            headers=self.tenant_headers(user_id))
        amb = r.get("ambiguous")
        if amb:
            self._pending_chat[user_id] = (file_id, filename, time.time())
            return Reply(f"❓ Which {amb['reference']} is this chat with?",
                         [[{"text": f"• {describe(c)}"[:64],
                            "callback_data": f"w:{c['id']}"}]
                          for c in amb["candidates"]])
        return (f"💬 {r['name']}: logged {r['days']} day(s) you talked"
                f"{self._skipped(r['skipped'])}")

    def _run_chat(self, user_id: int, entity_id: int) -> str:
        pending = self._pending_chat.pop(user_id, None)
        if pending is None or time.time() - pending[2] > self.RESTORE_TTL:
            return "✋ that import isn't open any more — send the chat again."
        return self._import_chat(pending[0], pending[1], user_id, entity_id)

    def _offer_restore(self, file_id: str, filename: str, user_id: int) -> Reply:
        """Park a sent export and ask first. A restore deletes everything this user
        has stored, so the warning has to land BEFORE the tap — the file is only
        fetched once they've said yes."""
        self._pending_restore[user_id] = (file_id, filename, time.time())
        return Reply(
            f"♻️ Restore your graph from {filename}?\n\n"
            "⚠️ This REPLACES everything: every entity, fact, note and "
            "relationship I currently hold for you is deleted first, then this "
            "file is loaded. That's how conflicts are avoided — nothing is merged. "
            "There is no undo, so send /export first if you want a copy of what "
            "I have now.",
            [[{"text": "♻️ Yes — replace everything", "callback_data": "gi"},
              {"text": "✋ Cancel", "callback_data": "gx"}]])

    def _offer_clear(self, user_id: int, scope: str = "graph") -> Reply:
        """/clear (and /deleteaccount) asks; the tap wipes. The warning has to
        say what's actually lost — 'are you sure?' is not a warning."""
        self._pending_clear[user_id] = (scope, time.time())
        if scope == "account":
            return Reply(
                "🗑 Delete your account?\n\n"
                "⚠️ This erases your whole graph — every entity, fact, note, "
                "relationship, photo and contact — and your account itself: your "
                "settings, your timezone and the link to your Telegram id. "
                "Reminders stop. It cannot be undone: I can't bring it back for "
                "you.\n\n"
                "Send /export first if you want a copy. Messaging me again later "
                "starts a brand-new, empty account.",
                [[{"text": "🗑 Yes — delete my account", "callback_data": "ci"},
                  {"text": "✋ Cancel", "callback_data": "cx"}]])
        return Reply(
            "🗑 Delete everything I remember about you?\n\n"
            "⚠️ This erases your whole graph: every entity, fact, note, "
            "relationship, photo and contact — including the history behind them. "
            "It cannot be undone: I can't bring it back for you.\n\n"
            "Send /export first if you want a copy: with that file you can "
            "restore all of this later.",
            [[{"text": "🗑 Yes — delete everything", "callback_data": "ci"},
              {"text": "✋ Cancel", "callback_data": "cx"}]])

    def _offer_link(self, user_id: int, code: str) -> str | Reply:
        """/link (or the app's deep link) asks; the tap links. A link code is
        a way into this user's memories, so the warning names the device and
        the match number the app shows: a link someone else sent shows a
        number their own phone does not. The server is only asked what WOULD
        be linked here — nothing changes before the tap."""
        r = _http("POST", f"{self.api}/auth/link/confirm",
                  {"code": code, "confirm": False},
                  headers=self.tenant_headers(user_id))
        if r["linked"]:
            return "🔗 that app already opens your memories — nothing to do."
        self._pending_link[user_id] = (code, time.time())
        device = f"“{r['device']}”" if r["device"] else "a phone"
        via = PROVIDER_NAMES.get(r["provider"], r["provider"])
        return Reply(
            f"🔗 Link the app on {device} (signed in with {via})?\n\n"
            f"Your app shows the number {r['match']}. Tap Link only if it shows "
            "that number and it is YOUR phone: it will open everything I "
            "remember about you, and what you tell either of us lands in one "
            "place.\n\n"
            "If you didn't just tap 'Link Telegram' in the app yourself, tap "
            "Cancel — someone may be trying to get into your memories.",
            [[{"text": f"🔗 Link — I see {r['match']}", "callback_data": "li"},
              {"text": "✋ Cancel", "callback_data": "lx"}]])

    def _run_link(self, user_id: int) -> str:
        """Consumed on the first tap, like a restore or a clear: a chip left in
        the scrollback must not link a code someone sent later."""
        parked = self._pending_link.pop(user_id, None)
        if parked is None or time.time() - parked[1] > self.RESTORE_TTL:
            return "✋ that isn't open any more — tap 'Link Telegram' in the app again."
        r = _http("POST", f"{self.api}/auth/link/confirm",
                  {"code": parked[0], "confirm": True},
                  headers=self.tenant_headers(user_id))
        if r["kept"] == "other":
            return ("🔗 linked — this chat now opens the memories you saved in "
                    "the app (it had none here yet).")
        return ("🔗 linked — the app now opens everything I remember about you. "
                "/devices shows where you're signed in.")

    def _devices(self, user_id: int) -> str | Reply:
        """Where this account is signed in, with a sign-out chip per device —
        a lost phone is cut off from the chat it is not in. Names the user's
        own id: what a test build of the app is told to open this account."""
        r = _http("GET", f"{self.api}/auth/sessions",
                  headers=self.tenant_headers(user_id))
        me = f"🪪 your id here: {IDENTITY_PROVIDER}:{user_id}"
        via = ", ".join(PROVIDER_NAMES.get(p, p) for p in r["providers"])
        if not r["sessions"]:
            return (f"📱 no app is signed in — you reach your memories through "
                    f"{via}.\n{me}")
        lines = [f"📱 signed in ({len(r['sessions'])}) — sign-ins: {via}"]
        chips = []
        for s in r["sessions"]:
            name = s["device"] or "a phone"
            lines.append(f"• {name} · {PROVIDER_NAMES.get(s['provider'], s['provider'])}"
                         f" · active {s['active']}")
            chips.append([{"text": f"📴 sign out {name}"[:60],
                           "callback_data": f"dv:{s['id']}"}])
        return Reply("\n".join([*lines, me]), chips)

    def _run_clear(self, user_id: int) -> str:
        """Consumed on the first tap, like a restore: a chip left in the scrollback
        must not wipe a graph the user has since rebuilt."""
        parked = self._pending_clear.pop(user_id, None)
        if parked is None or time.time() - parked[1] > self.RESTORE_TTL:
            return ("✋ that isn't open any more — send /clear (or /deleteaccount) "
                    "again if you still want to erase everything.")
        scope = parked[0]
        r = _http("POST", f"{self.api}/clear",
                  {"confirm": CLEAR_CONFIRM, "scope": scope},
                  headers=self.tenant_headers(user_id))
        old = r["removed"]
        erased = (f"{old['entity']} entities, {old['fact']} facts, "
                  f"{old['note']} notes, {old.get('files', 0)} photo file(s)")
        if scope == "account":
            return (f"🗑 account deleted — erased {erased}. Nothing of yours is "
                    "left with me. Goodbye — message me any time to start fresh.")
        return (f"🗑 erased: {erased}. I don't remember anything now — "
                "start talking and I'll begin again.")

    def _run_restore(self, user_id: int) -> str:
        """Fetch the parked export and hand it to the server. Consumed on the first
        tap: a stale chip must never wipe a graph the user has since rebuilt."""
        pending = self._pending_restore.pop(user_id, None)
        if pending is None or time.time() - pending[2] > self.RESTORE_TTL:
            return ("✋ that restore isn't open any more — send the .json again "
                    "if you still want it.")
        file_id, filename, _ = pending
        data = self._tg_file(file_id)
        r = _http_multipart(f"{self.api}/import/graph", {},
                            {"file": (filename, data, "application/json")},
                            headers=self.tenant_headers(user_id))
        new, old = r["restored"], r["removed"]
        return (f"♻️ restored from {filename}: {new['entities']} entities, "
                f"{new['facts']} facts, {new['edges']} relationships, "
                f"{new['notes']} notes.\n"
                f"(replaced what was here: {old['entity']} entities, "
                f"{old['fact']} facts)")

    def photo_of(self, chat_id: int, person: str,
                 user_id: int) -> str | Reply | None:
        try:
            r = _http("GET", f"{self.api}/media/"
                      + urllib.parse.quote(person.strip()),
                      headers=self.tenant_headers(user_id))
        except urllib.error.HTTPError as e:
            # A 404 becomes "I don't have any photos of X". Anything else says what
            # actually broke — a blanket "no photos" would be a lie when the real
            # problem is a 500 or an unreadable media directory.
            return _http_error_text(e)
        if r.get("ambiguous"):
            return _which(r["ambiguous"], "ps:{}")
        self.send_photo(chat_id, r["media"][0], user_id)
        return None

    def _photo_by_id(self, chat_id: int, entity_id: int, user_id: int) -> str:
        card = _http("GET", f"{self.api}/facts?entity_id={entity_id}&limit=1",
                     headers=self.tenant_headers(user_id))
        if not card["photos"]:
            return friendly_error(404, f"no photos for: {card['name']}")
        self.send_photo(chat_id, card["photos"][0], user_id)
        return f"📷 {card['name']}"

    # ---- command handlers ----
    def answer(self, question: str, user_id: int) -> str:
        r = _http("GET", f"{self.api}/answer?"
                  + urllib.parse.urlencode({"q": question}),
                  headers=self.tenant_headers(user_id))
        tail = ("\n\n(based on: " + ", ".join(r["people"]) + ")"
                if r.get("people") else "")
        return r["answer"] + tail

    @staticmethod
    def _gift_line(g: dict) -> str:
        """A saved gift as a one-line receipt: 'gave Disha a silk scarf (for
        birthday)'. 'given' means the user gave it; the log exists so nothing is
        ever re-gifted, so which way it went has to read plainly."""
        name, item = g["canonical_name"], g["item"]
        core = (f"gave {name} {item}" if g.get("direction", "given") == "given"
                else f"got {item} from {name}")
        if g.get("occasion"):
            core += f" (for {g['occasion']})"
        return core + event_suffix(g)

    def _render_facts(self, r: dict, who: str = ""):
        """A fact listing, or the question that has to come first.

        An ambiguous name is asked exactly like an ingest asks (invariant 3) —
        but the chip carries the entity id (`f:<id>`), not a reference id: a read
        parks nothing server-side, so there is no pending row to answer.
        """
        amb = r.get("ambiguous")
        if amb:
            buttons = [[{"text": f"• {describe(c)}"[:64],
                         "callback_data": f"f:{c['id']}"}]
                       for c in amb["candidates"]]
            return Reply(f"❓ Which {amb['reference']} did you mean?", buttons)
        text = "\n".join(
            ("🔁 " if f["is_loop"] else "• ")
            + f"#{f['fact_id']} [{f['entity']}] {f['text']}{event_suffix(f)}"
            for f in r["facts"]) or (
                f"no active facts for {who}" if who else "no active facts")
        if r.get("entity_id") is None:          # the whole graph's listing
            return text
        if r.get("profile") is not None:         # "/facts me": your own card
            return _render_profile(r)
        # The card's own details: how to reach them, what went between you.
        details = ([f"📇 {c['channel']}: {c['value']}" for c in r.get("contacts", [])]
                   + [f"👥 in {c['name']}" for c in r.get("circles", [])]
                   + [f"🎁 {self._gift_line({**g, 'canonical_name': r['name']})}"
                      for g in r.get("gifts", [])])
        if details:
            text = "\n".join([text, *details])
        if r.get("touchable") is False:          # not a person: no chips
            return text
        # One person's listing is their card: when you last talked, and the
        # one-tap log of the next time.
        touch = r.get("last_touch")
        head = (f"last touch: {touch['channel']} {touch['ago']}" if touch
                else "no conversation logged yet")
        return Reply(f"{head}\n{text}", [_touch_row(r["entity_id"])])

    def _set_cadence(self, entity_id: int, days: int, th: dict) -> str:
        r = _http("PUT", f"{self.api}/entities/{entity_id}/cadence",
                  {"every_days": days or None}, headers=th)
        if r.get("every_days") is None:
            return "🔕 no keep-in-touch rhythm for them"
        return f"🔁 I'll nudge you when it's been longer than {r['span']}"

    def _every(self, arg: str, th: dict):
        """/every <name> <2w|1m|90d|off>: a rhythm for one person, the name
        resolved exactly like /facts (an ambiguous one asks first)."""
        name, _, spec = arg.strip().rpartition(" ")
        days = _cadence_days(spec)
        if not name.strip() or days is None:
            return "usage: /every <name> <2w|1m|90d|off>"
        try:
            r = _http("GET", f"{self.api}/facts?"
                      + urllib.parse.urlencode({"person": name.strip()}),
                      headers=th)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            # Not a person: a circle's rhythm reaches all its members.
            r = _http("GET", f"{self.api}/facts?" + urllib.parse.urlencode(
                {"person": name.strip(), "kind": "group"}), headers=th)
        if r.get("ambiguous"):
            return _which(r["ambiguous"], "e:{}:%d" % days)
        return self._set_cadence(r["entity_id"], days, th)

    def _card(self, th: dict, **who) -> dict:
        """The card of whoever or whatever a command names — `person=` as
        typed, any kind, archived included — or its `ambiguous`."""
        return _http("GET", f"{self.api}/facts?"
                     + urllib.parse.urlencode({**who, "limit": 1}), headers=th)

    def _archive(self, name: str, archived: bool, th: dict) -> str | Reply:
        """/archive and /unarchive <name>: put away or bring back, any kind."""
        r = self._card(th, person=name)
        if r.get("ambiguous"):
            return _which(r["ambiguous"], "ar:{}:%d" % archived)
        if r["kind"] == "self":
            return "🙂 that's you — I can't put you away."
        return self._set_archived(r["entity_id"], archived, th)

    def _set_archived(self, entity_id: int, archived: bool, th: dict) -> str | Reply:
        r = _http("PUT", f"{self.api}/entities/{entity_id}/archived",
                  {"archived": archived}, headers=th)
        if not archived:
            return f"📤 {r['name']} is back"
        return Reply(f"🗄 put {r['name']} away — in no list and no nudges, still "
                     "there when you ask",
                     [[_bring_back_chip(entity_id, r["name"])]])

    def _shelf(self, th: dict) -> str | Reply:
        """What was put away, with a way back for each."""
        r = _http("GET", f"{self.api}/entities?" + urllib.parse.urlencode(
            {"view": "archived", "limit": ENTITIES_PAGE}), headers=th)
        if not r["entities"]:
            return "🗄 nothing put away — /archive <name> puts someone or something away"
        lines = [f"🗄 put away ({r['total']}):"] + [
            f"• {p['canonical_name']}{_kind_tag(p)}" for p in r["entities"]]
        return Reply("\n".join(lines), [
            [_bring_back_chip(p["id"], p["canonical_name"])]
            for p in r["entities"][:SHELF_CHIPS]])

    def _offer_delete(self, user_id: int, th: dict, **who) -> str | Reply:
        """/delete <name> asks; the tap deletes — the /clear gate, for one."""
        r = self._card(th, **who)
        if r.get("ambiguous"):
            return _which(r["ambiguous"], "dw:{}")
        if r["kind"] == "self":
            return "🙂 that's you — /clear erases everything I remember about you."
        self._pending_delete[user_id] = (r["entity_id"], r["name"], time.time())
        return Reply(
            f"🗑 Delete {r['name']}{_kind_tag(r)}?\n\n"
            f"⚠️ I forget everything about {r['name']}: every fact, date, "
            "reminder, contact, gift, photo and connection. There is no undo.\n\n"
            f"Only want it out of the way? /archive {r['name']} keeps it all.",
            [[{"text": f"🗑 Yes — delete {r['name']}"[:64], "callback_data": "di"},
              {"text": "✋ Cancel", "callback_data": "dx"}]])

    def _run_delete(self, user_id: int, key: str | None) -> str:
        """Consumed on the first tap, like a clear."""
        parked = self._pending_delete.pop(user_id, None)
        if parked is None or time.time() - parked[2] > self.RESTORE_TTL:
            return ("✋ that isn't open any more — send /delete <name> again if "
                    "you still want to.")
        _http("POST", f"{self.api}/forget-entity/{parked[0]}",
              headers={**self.tenant_headers(user_id), **_key_header(key)})
        return f"🗑 deleted {parked[1]} — I don't know them any more."

    def _tag(self, arg: str, th: dict, key: str | None):
        """/tag Arjun, Meera = college — saved as the note that says it, so a
        name resolves (and asks) like any note's and the receipt shows the
        links."""
        names, sep, circle = arg.partition("=")
        members = [n.strip() for n in names.split(",") if n.strip()]
        if not sep or not members or not circle.strip():
            return "usage: /tag <name>, <name> = <circle>"
        return self._render_note(_http(
            "POST", f"{self.api}/circles/tag",
            {"members": members, "circle": circle.strip()},
            headers={**th, **_key_header(key)}))

    def _circles(self, name: str, th: dict) -> str | Reply:
        """/circles: every circle, each a tap away; /circles <name>: that one."""
        if name:
            r = self._card(th, person=name, kind="group")
            return (_which(r["ambiguous"], "cm:{}") if r.get("ambiguous")
                    else self._circle(r["entity_id"], r["name"], th))
        r = _http("GET", f"{self.api}/entities?" + urllib.parse.urlencode(
            {"kind": "group", "limit": ENTITIES_PAGE}), headers=th)
        if not r["entities"]:
            return "👥 no circles yet — /tag <name>, <name> = <circle> makes one"
        return Reply(f"👥 your circles ({r['total']}) — tap to see who is in:", [
            [{"text": f"👥 {c['canonical_name']}"[:64], "callback_data": f"cm:{c['id']}"}]
            for c in r["entities"]])

    def _circle(self, circle_id: int, name: str, th: dict) -> str | Reply:
        """Who is in a circle, each with a way out of it (their `edge_id`)."""
        r = _http("GET", f"{self.api}/entities?" + urllib.parse.urlencode(
            {"circle": circle_id, "limit": ENTITIES_PAGE}), headers=th)
        add = f"add someone: /tag <name> = {name}"
        if not r["entities"]:
            return f"👥 nobody is in {name} — {add}"
        rows = [(m, "you" if m["kind"] == "self" else m["canonical_name"])
                for m in r["entities"]]
        lines = [f"👥 {name} ({r['total']}):"] + [
            f"• {who}" + (f" — {m['hint']}" if m.get("hint") else "") for m, who in rows]
        if r["total"] > len(rows):
            lines.append(f"…and {r['total'] - len(rows)} more")
        return Reply("\n".join([*lines, add]), [
            [{"text": f"✖ take {who} out"[:64],
              "callback_data": f"cr:{m['edge_id']}:{circle_id}"}] for m, who in rows])

    @staticmethod
    def _render_touch(r: dict) -> str:
        """The receipt of a one-tap touch: what was logged, about whom."""
        f = (r.get("facts") or [None])[0]
        if f is None:
            return "nothing was logged"
        name = f.get("canonical_name") or "them"
        if r.get("replayed"):
            return f"✓ already logged — {f['text']} {name}{event_suffix(f)}"
        return f"✓ logged — {f['text']} {name}{event_suffix(f)}"

    def _render_graph(self, r: dict, who: str = ""):
        """A graph dump — the whole tenant, or one entity's connected
        neighborhood ("/graph arjun" = arjun's own graph, not everyone's).

        An ambiguous name is asked exactly like /facts (invariant 3) — the
        chip carries the entity id (`g:<id>`), not a reference id: a read
        parks nothing server-side, so there is no pending row to answer.
        """
        amb = r.get("ambiguous")
        if amb:
            buttons = [[{"text": f"• {describe(c)}"[:64],
                         "callback_data": f"g:{c['id']}"}]
                       for c in amb["candidates"]]
            return Reply(f"❓ Which {amb['reference']} did you mean?", buttons)
        lines = [f"P{n['id']} {n['name']}"
                 + _kind_tag(n)
                 for n in r["nodes"]]
        if r["edges"]:
            lines.append("")
            for e in r["edges"]:
                attrs = ""
                if e.get("attrs"):
                    attrs = (" {"
                             + " ".join(f"{k}={v}"
                                        for k, v in sorted(e["attrs"].items()))
                             + "}")
                lines.append(
                    f"#{e['edge_id']} {e['a_name']} -{e['relation']}-> "
                    f"{e['b_name']}{attrs}")
        elif who:
            name = r["nodes"][0]["name"] if r["nodes"] else who
            return f"no relationships linked to {name} yet"
        elif len(r["nodes"]) <= 1:
            return "graph is empty"
        else:
            lines.append("\n(no edges)")
        return "\n".join(lines)

    def _render_note(self, r: dict):
        refs = r.get("pending_references", [])
        facts = r.get("facts", [])
        gifts, edges = r.get("gifts", []), r.get("edges", [])
        contacts, aliases = r.get("contacts", []), r.get("aliases", [])
        named, known = r.get("named", []), r.get("known", [])
        has_writes = bool(facts or gifts or edges or contacts or aliases or named)
        # A note writes more than facts: a gift, a relationship, a contact, a
        # nickname all count. Reporting only facts hid a saved gift behind the
        # count (B6) and rendered "saved 0 fact(s):" for a gift/alias-only note
        # (B8). A parked note has saved nothing YET, on purpose — it is a
        # question, not a failure — so it must not read as an empty save either.
        if refs and not has_writes:
            lines = ["🤔 hold on — I need one thing before I save this:"]
        elif facts:
            lines = [f"saved {len(facts)} fact(s):"]
        elif has_writes:
            lines = ["saved:"]
        elif known:                 # understood, and on record already
            lines = ["👍 I already have that:"]
        else:
            lines = ["🤷 nothing worth saving from that."]
        if r.get("revises_note_id"):
            # an edited message: what its earlier version saved is retired
            lines.insert(0, "✏️ updated — I replaced what your earlier "
                            "version of that message saved.")
        lines += [f"• [{f['canonical_name']}] {f['text']}{event_suffix(f)}"
                  for f in facts]
        lines += [f"🎁 {self._gift_line(g)}" for g in gifts]
        lines += [f"↔ {e['a_name']} {e['relation'].replace('_', ' ')} "
                  f"{e['b_name']}" for e in edges]
        lines += [f"📇 {c['canonical_name']} {c['channel']}: {c['value']}"
                  for c in contacts]
        lines += [f"✎ “{a['alias']}” also means {a['canonical_name']}"
                  for a in aliases]
        lines += [f"✎ {describe(p)}" for p in named]
        lines += [f"• {describe(p)}" for p in known]
        buttons = []
        offers = r.get("loop_offers", [])
        if offers:
            # A completion may have finished an open loop — offered, never
            # closed for the user: the chip is the existing reminder "done"
            # ('d:<fact_id>'), so one tap path resolves every loop.
            lines.append("\n🔁 does that finish "
                         + ("this?" if len(offers) == 1 else "any of these?"))
            lines += [f"• [{o['canonical_name']}] {o['text']}{event_suffix(o)}"
                      for o in offers]
            buttons += [[{"text": f"✅ done: {o['text']}"[:64],
                          "callback_data": f"d:{o['fact_id']}"}]
                        for o in offers]
        for p in r.get("pending_confirms", []):
            target, dup = p.get("target", {}), p.get("dup", {})
            lines.append(f"\n⚠️ Is '{p['mention']}' the same as "
                         f"{describe(target)}?")
            buttons.append([
                {"text": f"✅ Yes — same {describe(target)}"[:64],
                 "callback_data": f"m:{p['dup_id']}:{p['entity_id']}"},
                {"text": "🆕 No, someone else",
                 "callback_data": f"k:{p['dup_id']}"},
            ])
        for ref in refs:
            conflict = ref.get("conflict")
            if conflict:
                # A one-value relation clash: job change or a same-name
                # collision — say WHY before asking, or the question reads
                # as noise and gets tapped through blind.
                rel = conflict["relation"].replace("_", " ")
                claim = (f" — this note says {conflict['claimed']}"
                         if conflict.get("claimed") else "")
                lines.append(f"\n⚠️ {ref['reference']}'s {rel} on record is "
                             f"{describe(conflict['existing'])}{claim}.")
                lines.append(f"❓ Which {ref['reference']} is this?")
            elif ref.get("pronoun"):
                # "Which she?" is nonsense — name the antecedent question.
                lines.append(f"\n❓ Who do you mean by "
                             f"“{ref['reference']}”?")
            elif ref.get("suspected_new"):
                lines.append(f"\n🆕 Sounds like a different {ref['reference']} "
                             f"— which one is this?")
            else:
                lines.append(f"\n❓ Which {ref['reference']} did you mean?")
            # One row per option keeps a long candidate list readable and lets
            # the server ask any next ambiguity only after this choice.
            for candidate in ref["candidates"]:
                label = describe(candidate)
                buttons.append([{
                    "text": f"• {label}"[:64],
                    "callback_data": f"r:{ref['id']}:{candidate['id']}",
                }])
            if ref.get("allow_new", True):
                word = ref.get("kind_word")
                noun = f"another {word}" if word else "someone else"
                buttons.append([{
                    "text": f"🆕 {noun} — add '{ref['reference']}'"[:64],
                    "callback_data": f"r:{ref['id']}:n",
                }])
        return Reply("\n".join(lines), buttons or None)

    def _render_correction(self, r: dict) -> str:
        lines = []
        moved = r.get("reattributed")
        if moved:
            dest = (f"'{moved['name']}' (#{moved['new_entity_id']})"
                    if moved.get("target_existed")
                    else f"a new '{moved['name']}' (#{moved['new_entity_id']})")
            lines.append(f"✂️ got it — moved {moved['moved_facts']} fact(s) "
                         f"to {dest}.")
            if moved.get("namesake"):
                lines.append(f"I'll ask which {moved['name']} you mean "
                             f"from now on.")
        if r.get("hint"):
            lines.append(f"🤔 {r['hint']}")
        for f in r["retracted_facts"]:
            lines.append(f"🚫 forgot: {f['text']}  (#{f['id']})")
        for e in r["retracted_edges"]:
            lines.append(f"🚫 unlinked: {e['relation']}")
        for n in r.get("retired_names") or []:
            lines.append(f"🚫 removed the name: {n['name']} (now {n['entity']})")
        for f in r["facts"]:
            lines.append(f"✅ [{f['canonical_name']}] {f['text']}{event_suffix(f)}")
        for p in r["pending_retractions"]:
            lines.append(f"❓ also forget '{p['text']}'? (#{p['fact_id']}) "
                         f"→ /forget {p['fact_id']}")
        return "\n".join(lines) or "nothing to correct — I had no record of that"

    def _render_answer(self, r: dict) -> str:
        tail = ("\n\n(based on: " + ", ".join(r["people"]) + ")"
                if r.get("people") else "")
        return r["answer"] + tail

    # ---- proactive briefings (Phase 4.1) ----
    @staticmethod
    def _due_text(entity: dict) -> str:
        reason = entity.get("reason", "date")
        if reason == "reminder":
            f = entity["briefing"][0]
            return f"⏰ {entity['lead']}{event_suffix(f)}"
        if reason == "suggest":
            return f"💡 {entity['lead']}"
        if reason == "meeting":                   # the meeting, then its briefing
            return "\n".join([f"📅 {entity['lead']}"]
                             + [("🔁 " if f["is_loop"] else "• ") + f["text"]
                                + event_suffix(f) for f in entity["briefing"][1:]])
        if reason in ("overdue", "followup"):
            facts = entity["briefing"][reason == "followup":]   # a follow-up's lead names its first
            lines = [("☕ " if reason == "overdue" else "💬 ") + entity["lead"]]
            lines += [("🔁 " if f["is_loop"] else "• ") + f["text"]
                      + event_suffix(f) for f in facts]
            if entity.get("opener"):
                lines.append(f"✍️ {entity['opener']}")
            return "\n".join(lines)
        lines = [f"🔔 {entity.get('lead') or entity['entity'] + ' — coming up'}:"]
        for f in entity["briefing"]:
            d = f["days_until"]
            when = "today" if d == 0 else f"in {d} day{'s' if d != 1 else ''}"
            lines.append((("🔁 " if f["is_loop"] else "• ")
                          + f["text"] + event_suffix(f) + f"  ({when})"
                          + _yearly_words(f)))
        return "\n".join(lines)

    def _agenda(self, th: dict, start: str | None, days: int) -> dict:
        q = {"days": days} | ({"start": start} if start else {})
        return _http("GET", f"{self.api}/agenda?" + urllib.parse.urlencode(q),
                     headers=th)

    @staticmethod
    def _render_week(r: dict) -> str | Reply:
        """GET /agenda as the chat's calendar: a header per day (the server's
        label and distance — the bot computes no date), one line per
        occurrence. An open to-do the user can finish NOW — a one-shot, or a
        routine's occurrence today — carries the `d:` done chip; a routine's
        later day does not (the tap settles the occurrence nearest today)."""
        nav = [_week_nav(r)] if "prev" in r else []
        browsing = r.get("today", r["start"]) != r["start"]
        if not r["items"]:
            text = ("📅 nothing on your calendar for those days — tell me a "
                    "plan, a birthday or a routine and it lands here")
            if browsing:
                text = f"📅 {r['label']}: nothing on your calendar"
            return Reply(text, nav) if nav else text
        today = r.get("today", r["start"])
        lines, rows, day = ([f"🗓 {r['label']}"] if browsing else []), [], None
        for o in r["items"]:
            if o["date"] != day:
                day = o["date"]
                lines.append(("\n" if lines else "") + f"📅 {o['label']} — {o['when']}")
            # A routine's day that passed untapped was missed; an open one-shot
            # is still open, whenever it was due (ISO dates compare as text).
            missed = o["recurrence"] and not o["done"] and o["date"] < today
            mark = (("✅ " if o["done"] else "✗ " if missed else "☐ ")
                    if o["is_loop"] else "• ")
            lines.append(mark + (f"{o['time']} " if o["time"] else "")
                         + f"[{o['entity']}] {o['text']}"
                         + (f"  🔁 {o['repeat']}" if o["repeat"] else "")
                         + _yearly_words(o))
            if (o["is_loop"] and not o["done"] and len(rows) < WEEK_CHIPS
                    and (not o["recurrence"] or o["date"] == today)):
                rows.append([_done_chip(o["fact_id"], o["text"])])
        rows += nav
        return Reply("\n".join(lines), rows) if rows else "\n".join(lines)

    @staticmethod
    def _render_routines(r: dict) -> str | Reply:
        """GET /routines: each repeating to-do with its strip (oldest day
        first, ending today), done-of-due counted by the server, and when it
        last and next falls. Today's open occurrence carries the done chip."""
        if not r["routines"]:
            return ("🔁 no repeating to-dos yet — say 'remind me to take my "
                    "meds every day at 9'")
        lines, rows = [], []
        for x in r["routines"]:
            strip = "".join(ROUTINE_CELLS.get(c["state"], "·") for c in x["days"])
            head = (f"🔁 {x['time'] + ' ' if x['time'] else ''}{x['text']} "
                    f"({x['repeat']})")
            tail = []
            if x["due"]:
                tail.append(f"done {x['done']} of {x['due']}")
            if x["next"]:
                tail.append(f"next {x['next']['label']} ({x['next']['when']})")
            lines.append(f"{head}\n{strip}  " + " · ".join(tail))
            if x["days"] and x["days"][-1]["state"] == "open":
                rows.append([_done_chip(x["fact_id"], x["text"] + " — today")])
        lines.append("✅ done · ✗ missed · ↷ moved · ○ today · oldest day first")
        return Reply("\n\n".join(lines), rows) if rows else "\n\n".join(lines)

    @classmethod
    def _render_due(cls, entity: dict) -> Reply:
        """One push, by why it was made: a dated briefing or a keep-in-touch
        nudge carries the one-tap log of the conversation it prompts (the
        nudge also a "not now"); a reminder carries done / snooze; a rhythm
        suggestion its yes / no thanks (the `e:` cadence callback — "no" sets
        none, and the offer is never repeated)."""
        reason = entity.get("reason", "date")
        if reason == "suggest":
            eid = entity["entity_id"]
            return Reply(cls._due_text(entity), [[
                {"text": f"🔁 yes, every {_days_label(entity['every_days'])}",
                 "callback_data": f"e:{eid}:{entity['every_days']}"},
                {"text": "no thanks", "callback_data": f"e:{eid}:0"}]])
        if reason == "meeting":                   # a heads-up: nothing to tap yet
            return Reply(cls._due_text(entity))
        if reason == "reminder":
            fid = entity["briefing"][0]["fact_id"]
            rows = [[{"text": "✅ done", "callback_data": f"d:{fid}"},
                     {"text": "⏰ 1h", "callback_data": f"z:{fid}:1h"},
                     {"text": "⏰ tomorrow", "callback_data": f"z:{fid}:tomorrow"}]]
            if entity["briefing"][0].get("recurrence"):   # done = this time
                rows.append([{"text": "🛑 stop repeating",
                              "callback_data": f"ds:{fid}"}])
            return Reply(cls._due_text(entity), rows)
        rows = [_touch_row(entity["entity_id"])]
        if reason == "overdue":
            rows.append([{"text": "⏰ not this week",
                          "callback_data": f"q:{entity['entity_id']}"}])
        return Reply(cls._due_text(entity), rows)

    def push_due_briefings(self, user_id: int) -> int:
        """Claim and push this user's due briefings, one message per person. Uses
        the CLAIM endpoint (records to notification_log), so repeated polls never
        re-notify. For a private chat the chat_id equals the Telegram user_id."""
        th = self.tenant_headers(user_id)
        r = _http("POST", f"{self.api}/due-briefings/claim", headers=th)
        delivered, sent = [], 0
        for item in r.get("due", []):
            try:
                self.send(user_id, self._render_due(item))
            except Exception as e:                             # noqa: BLE001
                # Not acknowledged: the server offers it again after the lease.
                print(f"push failed for {user_id}: {e}")
                continue
            sent += 1
            delivered += item.get("ledger_ids", [])
        if delivered:
            _http("POST", f"{self.api}/notifications/ack", {"ids": delivered},
                  headers=th)
        return sent

    def push_roster(self) -> list[int]:
        """Who to claim pushes for THIS cycle: the Telegram identities whose
        tenant the server says may have something due now (`due=true` — the
        server keeps each tenant's next push moment, so a cycle costs the
        users with something to push, not every user), narrowed to the
        allow-list when there is one. Re-read every cycle so new users join.
        A Telegram subject is a user id, which is the private chat's id;
        anything else is not a chat this bot can push to."""
        r = _http("GET", f"{self.api}/tenants/push-roster?"
                  + urllib.parse.urlencode({"provider": IDENTITY_PROVIDER,
                                            "due": "true"}),
                  headers=self.internal_headers())
        due = [int(s) for s in r["subjects"] if s.isdigit()]
        allowed = set(self.cfg.telegram.allowed_user_ids)
        return [uid for uid in due if uid in allowed] if allowed else due

    def push_all_due(self) -> int:
        """One push cycle over the roster. A failure for one user (blocked the
        bot, transient error) never stops the others."""
        pushed = 0
        for uid in self.push_roster():
            try:
                pushed += self.push_due_briefings(uid)
            except Exception as e:                                 # noqa: BLE001
                print(f"briefing push failed for {uid}: {e}")
        return pushed

    def _briefing_loop(self) -> None:
        """Run a push cycle on a fixed cadence; an unreachable server (roster
        fetch fails) skips the cycle, never kills the loop."""
        while True:
            try:
                self.push_all_due()
            except Exception as e:                                 # noqa: BLE001
                print(f"briefing cycle failed: {e}")
            time.sleep(self.cfg.briefing.poll_seconds)

    def handle(self, chat_id: int, text: str, user_id: int,
               key: str | None = None, revises: str | None = None) -> str | None:
        """`key` is this message's idempotency key (see _message_key): sent
        with the calls that may save a note, so a retry never saves it twice.
        `revises` is set for an edited message: the key of its original."""
        th = self.tenant_headers(user_id)
        edit = {} if revises is None else {"revises": revises}
        # A slash command is never a note or a question: it is answered here,
        # or with its usage — never sent to the intent classifier, which can
        # only call "/brief" small talk.
        command = _parse_command(text)
        if command is not None:
            cmd, arg = command
            if cmd not in _USAGE:
                return f"🤔 I don't know {cmd} — /help lists what I can do."
            if not arg and _needs_arg(cmd):
                return _usage_text(cmd)
            text = f"{cmd} {arg}" if arg else cmd
        try:
            if text.startswith("/note "):     # explicit override: force ingest
                return self._render_note(
                    _http("POST", f"{self.api}/notes", {"text": text[6:], **edit},
                          headers={**th, **_key_header(key)}))
            if text.startswith("/answer "):
                return self.answer(text[8:], user_id)
            if text.startswith("/ask "):
                r = _http("GET", f"{self.api}/ask?"
                          + urllib.parse.urlencode({"q": text[5:]}),
                          headers=th)
                return "\n".join(f"• [{x['entity']}] {x['text']}{event_suffix(x)}"
                                 for x in r["results"]) or "nothing found"
            if text.startswith("/search "):
                r = _http("GET", f"{self.api}/notes?"
                          + urllib.parse.urlencode({"q": text[8:]}), headers=th)
                lines = [f"🔎 {n['saved']} ({n['ago']}): {n['snippet']}"
                         for n in r["notes"]]
                if r.get("more"):
                    lines.append("… more matches — add a word to narrow it")
                return "\n".join(lines) or "nothing you said matches that"
            if text.startswith("/brief "):
                r = _http("GET", f"{self.api}/brief/"
                          + urllib.parse.quote(text[7:].strip()),
                          headers=th)
                if r.get("ambiguous"):          # the same chips as /facts
                    return self._render_facts(r)
                if not r["briefing"]:
                    return f"nothing active to brief on {r['person']} yet"
                return "\n".join(
                    ("🔁 " if x["is_loop"] else "• ") + x["text"]
                    + event_suffix(x)
                    + (f"  (#{x['fact_id']})" if x["is_loop"] else "")
                    for x in r["briefing"])
            if text.startswith("/entities"):
                page = _page_arg(text[9:])
                r = _http("GET", f"{self.api}/entities?"
                          + urllib.parse.urlencode(
                              {"limit": ENTITIES_PAGE,
                               "offset": (page - 1) * ENTITIES_PAGE}),
                          headers=th)
                lines = [
                    f"{p['id']} - {p['canonical_name']}"
                    + _kind_tag(p)
                    + f" — {p['facts']} facts"
                    + (f", {p['open_loops']} open" if p["open_loops"] else "")
                    for p in r["entities"]]
                if not lines:
                    return ("graph is empty" if not r["total"]
                            else f"no entities on page {page} "
                                 f"({r['total']} total)")
                footer = _page_footer(r, len(lines), page, "/entities")
                return "\n".join(lines + ([footer] if footer else []))
            if text == "/me" or text.startswith("/me "):
                text = "/facts me"     # your card: the same read, the same renderer
            if text.startswith("/facts"):
                who = text[len("/facts"):].strip()
                url = f"{self.api}/facts"
                if who:   # "/facts arjun" = arjun's facts, not the whole graph
                    url += "?" + urllib.parse.urlencode({"person": who})
                return self._render_facts(_http("GET", url, headers=th), who)
            if text.startswith("/graph"):
                # "/graph arjun" = arjun's connected neighborhood, not the
                # whole tenant graph — same distinction as "/facts arjun".
                # "/graphs" (plural, like /entities and /facts) is tolerated
                # as the same command — strip whichever prefix matched so the
                # argument isn't left with a stray leading "s".
                prefix = "/graphs" if text.startswith("/graphs") else "/graph"
                who = text[len(prefix):].strip()
                url = f"{self.api}/graph"
                if who:
                    url += "?" + urllib.parse.urlencode({"person": who})
                return self._render_graph(_http("GET", url, headers=th), who)
            if text.startswith("/merge "):
                dup, target = map(int, text.split()[1:3])
                _http("POST", f"{self.api}/confirm",
                      {"dup_id": dup, "target_id": target}, headers=th)
                return f"merged #{dup} → #{target}"
            if text.startswith("/every"):
                return self._every(text[len("/every"):], th)
            if text.startswith("/tag"):
                return self._tag(text[len("/tag"):], th, key)
            if text.startswith("/done "):
                fid = int(text.split()[1])
                r = _http("POST", f"{self.api}/loops/{fid}/resolve", headers=th)
                return f"loop #{fid} resolved ✓{_next_time(r)}"
            if text == "/circles" or text.startswith("/circles "):
                return self._circles(arg, th)
            if text == "/archive":
                return self._shelf(th)
            if text.startswith("/archive "):
                return self._archive(arg, True, th)
            if text.startswith("/unarchive "):
                return self._archive(arg, False, th)
            if text.startswith("/delete "):
                return self._offer_delete(user_id, th, person=arg)
            if text.startswith("/forget "):
                fid = int(text.split()[1])
                r = _http("POST", f"{self.api}/forget/{fid}", headers=th)
                return f"🚫 forgot: {r['text']}"
            if text.startswith("/delete-edge "):
                eid = int(text.split()[1])
                r = _http("POST", f"{self.api}/forget-edge/{eid}", headers=th)
                return f"🚫 unlinked: {r['text']}"
            if text.startswith("/split "):
                # Recovery from a silent wrong bind: the fact (see /facts) was
                # about a DIFFERENT person of the same name. From now on that
                # name is ambiguous on purpose — I'll ask which one each time.
                fid = int(text.split()[1])
                r = _http("POST", f"{self.api}/split/{fid}", headers=th)
                return (f"✂️ split: moved {r['moved_facts']} fact(s) and "
                        f"{r['moved_edges']} link(s) from that note onto a new "
                        f"'{r['name']}' (#{r['new_entity_id']}). I'll ask which "
                        f"{r['name']} you mean from now on.")
            if text.startswith("/alias "):
                name, sep, alias = text[len("/alias "):].partition("=")
                if not sep or not name.strip() or not alias.strip():
                    return ("usage: /alias <name> = <nickname>\n"
                            "e.g. /alias Dishana = Disha — then both names "
                            "reach the same person. Use #<id> from /entities "
                            "if the name is ambiguous.")
                r = _http("POST", f"{self.api}/alias",
                          {"name": name.strip(), "alias": alias.strip()},
                          headers=th)
                if not r.get("added"):
                    lines = [f"which one? — say /alias #<id> = {alias.strip()}"]
                    lines += [f"• #{c['id']} {describe(c)}"
                              for c in r.get("candidates", [])]
                    return "\n".join(lines)
                return (f"🏷️ noted: '{r['alias']}' now also means "
                        f"{describe(r['entity'])}")
            if text.startswith("/briefings"):
                # PURE read: peeking never consumes the day's proactive push.
                r = _http("GET", f"{self.api}/due-briefings", headers=th)
                if not r["due"]:
                    return "nothing coming up in the next few days"
                # Several people in one message: each chip row says whose it is.
                return Reply("\n\n".join(self._due_text(p) for p in r["due"]),
                             [_touch_row(p["entity_id"], p["entity"])
                              for p in r["due"]])
            if text.startswith("/week"):
                step, start, days = _week_args(text[5:])
                r = self._agenda(th, start, days)
                if step:                # follow the server's neighbour, one more read
                    r = self._agenda(th, r[step], days)
                return self._render_week(r)
            if text.startswith("/routines"):
                return self._render_routines(
                    _http("GET", f"{self.api}/routines", headers=th))
            if text.startswith("/export"):
                dump = _http("GET", f"{self.api}/export", headers=th)
                blob = json.dumps(dump, indent=2, sort_keys=True).encode()
                stamp = time.strftime("%Y%m%d")
                self.send_document(
                    chat_id, f"relation_os-export-{stamp}.json", blob,
                    caption=f"{len(dump['entities'])} entities, "
                            f"{len(dump['facts'])} facts, {len(dump['notes'])} notes")
                return None                       # the document IS the reply
            if text.startswith("/import"):
                # Two imports, two outcomes — say which is which before either runs.
                return ("📇 Contact import: send me a .csv or .vcf and I'll add "
                        "those contacts to your graph — nothing is removed.\n\n"
                        "♻️ Graph restore: send me a .json from /export and I'll "
                        "load it — but it REPLACES your whole graph (everything "
                        "here now is deleted first, so nothing conflicts). "
                        "I'll ask you to confirm before I touch anything.")
            if text.startswith("/clear"):
                return self._offer_clear(user_id)
            if text.startswith("/deleteaccount"):
                return self._offer_clear(user_id, "account")
            if text.startswith("/timezone"):
                tz = text[len("/timezone"):].strip()
                r = _http("POST", f"{self.api}/tenant/tz", {"tz": tz}, headers=th)
                return (f"🕑 timezone set to {r['tz']}" if r["tz"]
                        else "🕑 timezone cleared (server-local)")
            if text.startswith("/help"):
                return _HELP_TEXT
            if text.startswith("/link "):
                return self._offer_link(user_id, text[6:].strip())
            if text.startswith("/devices"):
                return self._devices(user_id)
            if text.startswith("/photo "):
                return self.photo_of(chat_id, text[7:], user_id)
            if command is not None:      # a listed command with no branch here
                return _usage_text(command[0])
            # default: the server classifies the intent and routes it. The bot
            # never guesses what plain text meant — it only renders the result.
            r = _http("POST", f"{self.api}/message", {"text": text, **edit},
                      headers={**th, **_key_header(key)})
            kind = r["intent"]
            if kind == "photo":
                return self.photo_of(chat_id, r["person"], user_id)
            if kind == "chitchat":        # the server's reply teaches one tip
                return r.get("reply") or ("👋 tell me about someone, or ask me "
                                          "what I remember.")
            if kind == "question":
                return self._render_answer(r)
            if kind == "correction":
                return self._render_correction(r)
            return self._render_note(r)
        except urllib.error.HTTPError as e:
            return _http_error_text(e)
        except urllib.error.URLError:      # HTTPError is a subclass — order matters
            return ("🔌 I can't reach my brain right now (the server isn't "
                    "responding). Try again in a moment.")
        except ValueError:
            # "/merge 3", "/done abc": arguments that do not parse are a
            # usage question, not a crash ("not enough values to unpack").
            if command is not None:
                return _usage_text(command[0])
            raise
        except Exception as e:                                    # noqa: BLE001
            return f"💥 Something went wrong — {e}"

    # ---- inline-button taps ----
    def handle_callback(self, cq: dict) -> str | Reply:
        """A tapped confirm chip. callback_data is 'm:<dup>:<target>' (merge),
        'k:<dup>' (keep separate), 'r:<ref>:<candidate>' (reference choice),
        'f:<entity>' (which one to LIST facts for), 'g:<entity>' (which one to
        draw the GRAPH for), or 'gi'/'gx' (run/cancel a parked graph restore)
        — kept short: Telegram caps it at 64 bytes. Scoped to the tapping
        sender's tenant — not the chat."""
        data = cq.get("data") or ""
        uid = (cq.get("from") or {}).get("id")
        if uid is None:
            return "error: missing sender"
        th = self.tenant_headers(uid)
        _http("POST", f"{self.tg}/answerCallbackQuery",
              {"callback_query_id": cq["id"]})       # stop the client spinner
        try:
            parts = data.split(":")
            if parts[0] == "m":
                dup, target = int(parts[1]), int(parts[2])
                r = _http("POST", f"{self.api}/confirm",
                          {"dup_id": dup, "target_id": target}, headers=th)
                return f"🔗 merged into {r.get('into', target)}"
            if parts[0] == "k":
                return "🆕 kept as a separate entry"
            if parts[0] == "r":
                # 'r:<ref>:n' = none of the candidates fit; the server creates
                # the new entity. Spelled 'n' rather than an id because there is
                # no id yet — nothing is created until this tap.
                reference_id = int(parts[1])
                candidate_id = None if parts[2] == "n" else int(parts[2])
                r = _http("POST", f"{self.api}/references/{reference_id}/select",
                          {"candidate_id": candidate_id}, headers=th)
                return self._render_note(r)
            if parts[0] == "f":
                # Which-Arjun answered for a LISTING. Nothing was parked, so the
                # tap carries the id straight back into the read.
                return self._render_facts(
                    _http("GET", f"{self.api}/facts?"
                          + urllib.parse.urlencode({"entity_id": int(parts[1])}),
                          headers=th))
            if parts[0] == "g":
                # Which-Arjun answered for a /graph LISTING (not to be confused
                # with 'gi'/'gx' below — those have no colon, so parts[0] is
                # "gi"/"gx" whole, never "g"). Nothing was parked, so the tap
                # carries the id straight back into the read.
                return self._render_graph(
                    _http("GET", f"{self.api}/graph?"
                          + urllib.parse.urlencode({"entity_id": int(parts[1])}),
                          headers=th))
            if parts[0] == "t":
                # A one-tap touch. Keyed by the message the chip rides on, so a
                # double tap — or a retry — logs that conversation once.
                entity_id, channel = int(parts[1]), parts[2]
                key = _tap_key(cq, f"t:{entity_id}:{channel}")
                r = _http("POST", f"{self.api}/entities/{entity_id}/touch",
                          {"channel": channel},
                          headers={**th, **_key_header(key)})
                text = self._render_touch(r)
                if r.get("every_days") is None and not r.get("replayed"):
                    # Someone with no rhythm yet: offer one, never set one.
                    return Reply(text + "\nkeep in touch with them every…",
                                 [_cadence_row(entity_id)])
                return text
            if parts[0] == "e":                    # a keep-in-touch rhythm chosen
                return self._set_cadence(int(parts[1]), int(parts[2]), th)
            if parts[0] == "ar":                   # put away / bring back
                return self._set_archived(int(parts[1]), parts[2] == "1", th)
            if parts[0] == "cm":                   # a circle: who is in it
                r = self._card(th, entity_id=int(parts[1]))
                return self._circle(r["entity_id"], r["name"], th)
            if parts[0] == "cr":                   # out of the circle
                out = _http("POST", f"{self.api}/forget-edge/{int(parts[1])}", headers=th)
                r = self._card(th, entity_id=int(parts[2]))
                left = self._circle(r["entity_id"], r["name"], th)
                who = "you" if out["a"] == "me" else out["a"]
                done = f"✖ took {who} out of {out['b']}\n\n"
                return (Reply(done + left.text, left.buttons) if isinstance(left, Reply)
                        else done + left)
            if parts[0] == "dw":                   # which one to delete: now ask
                return self._offer_delete(uid, th, entity_id=int(parts[1]))
            if parts[0] == "di":                   # confirmed: delete them
                return self._run_delete(uid, _tap_key(cq, "di"))
            if parts[0] == "dx":
                self._pending_delete.pop(uid, None)
                return "✋ cancelled — nothing was changed."
            if parts[0] == "d":                    # a reminder done (this time)
                fid = int(parts[1])
                r = _http("POST", f"{self.api}/loops/{fid}/resolve", headers=th)
                return f"✅ done{_next_time(r)}"
            if parts[0] == "wk":                   # ◀ ▶ under /week: another span
                # A read: a truncated or hand-made chip reads as the default span.
                days = _week_days(parts[2] if len(parts) > 2 else "")
                return self._render_week(self._agenda(th, parts[1], days))
            if parts[0] == "ds":                   # a repeating reminder ended
                _http("POST", f"{self.api}/loops/{int(parts[1])}/resolve",
                      {"series": True}, headers=th)
                return "🛑 stopped — no more reminders for that"
            if parts[0] == "z":                    # a reminder snoozed
                r = _http("POST", f"{self.api}/facts/{int(parts[1])}/snooze",
                          {"by": parts[2]}, headers=th)
                return f"⏰ moved to{event_suffix(r)}"
            if parts[0] == "q":                    # a nudge: not now
                _http("POST", f"{self.api}/entities/{int(parts[1])}/snooze",
                      {"days": 7}, headers=th)
                return "⏰ ok — no nudge about them for a week"
            if parts[0] == "w":                    # which person a chat export is with
                return self._run_chat(uid, int(parts[1]))
            if parts[0] == "pa":                   # whose page a sent photo goes on
                return self._run_photo(uid, int(parts[1]))
            if parts[0] == "ps":                   # whose photo to show
                return self._photo_by_id(cq["message"]["chat"]["id"], int(parts[1]), uid)
            if parts[0] == "gi":                   # confirmed: replace the graph
                return self._run_restore(uid)
            if parts[0] == "gx":
                self._pending_restore.pop(uid, None)
                return "✋ cancelled — nothing was changed."
            if parts[0] == "ci":                   # confirmed: erase everything
                return self._run_clear(uid)
            if parts[0] == "cx":
                self._pending_clear.pop(uid, None)
                return "✋ cancelled — everything is still here."
            if parts[0] == "li":                   # confirmed: link the app
                return self._run_link(uid)
            if parts[0] == "lx":
                self._pending_link.pop(uid, None)
                return "✋ not linked — nothing was changed."
            if parts[0] == "dv":                   # sign one device out
                _http("DELETE", f"{self.api}/auth/sessions/{int(parts[1])}",
                      headers=th)
                return "📴 signed out — that device can't open your memories now."
        except urllib.error.HTTPError as e:
            return _http_error_text(e)
        except Exception as e:                                    # noqa: BLE001
            return f"error: {e}"
        return "unknown action"

    def _authorized(self, uid) -> bool:
        allowed = self.cfg.telegram.allowed_user_ids
        return (not allowed) or uid in set(allowed)   # empty allow-list = everyone

    def _process_update(self, u: dict) -> None:
        """Handle one update on a worker thread: auth, route, reply. The per-chat
        lock keeps a single user's messages from overlapping while other users
        run in parallel — one slow request no longer blocks everyone."""
        cq = u.get("callback_query")               # a tapped inline button
        msg = cq["message"] if cq else (
            u.get("message") or u.get("edited_message") or {})
        chat = (msg.get("chat") or {}).get("id")
        if chat is None:                           # my_chat_member, channel_post, ...
            return
        uid = ((cq or msg).get("from") or {}).get("id")
        if not self._authorized(uid):
            return
        with self._chat_locks[chat]:
            try:
                reply = self.handle_callback(cq) if cq else self.route(chat, msg)
            except Exception as e:                             # noqa: BLE001
                reply = f"error: {e}"
            if reply:
                try:
                    self.send(chat, reply)
                except Exception as e:                         # noqa: BLE001
                    # A failed reply (Telegram 400, transient network) must never
                    # kill the worker or the poller — log it and keep serving.
                    print(f"send failed for chat {chat}: {e}")

    # ---- long-poll loop ----
    def run(self) -> None:
        allowed = set(self.cfg.telegram.allowed_user_ids)
        print("bot up; allowed users: "
              + ("ALL" if not allowed else str(sorted(allowed))))
        menu = self.cfg.telegram.menu_button()   # a bad URL fails the start
        if menu is not None:
            try:
                _http("POST", f"{self.tg}/setChatMenuButton", {"menu_button": menu})
                print(f"mini app: {self.cfg.telegram.webapp_url}")
            except Exception as exc:              # the chat works without it
                print(f"could not set the Mini App menu button: {exc}")
        if self.cfg.briefing.enabled:
            threading.Thread(target=self._briefing_loop, daemon=True).start()
            print(f"proactive briefings on (every {self.cfg.briefing.poll_seconds}s, "
                  + ("allow-list" if allowed else "every user") + ")")
        # The poll loop only dispatches; workers do the (slow) request handling.
        failures = 0
        with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
            while True:
                try:
                    updates = _http("GET", f"{self.tg}/getUpdates?"
                                    + urllib.parse.urlencode({
                                        "offset": self.offset,
                                        "timeout": self.cfg.telegram.poll_timeout}))
                except (TimeoutError, urllib.error.URLError) as exc:
                    # getUpdates is deliberately long-lived. A transient failure
                    # must not kill the bot or advance its offset — retry the
                    # same poll so Telegram can safely redeliver updates.
                    failures += 1
                    wait = _poll_wait(failures, exc)
                    if wait is None:
                        raise
                    why = getattr(exc, "code", None) or getattr(exc, "reason", exc)
                    print(f"telegram poll failed ({why}); retrying in {wait:g}s")
                    time.sleep(wait)
                    continue
                failures = 0
                for u in updates.get("result", []):
                    self.offset = u["update_id"] + 1   # advance on dispatch
                    pool.submit(self._process_update, u)

    def route_edit(self, chat_id: int, msg: dict, uid: int, key: str,
                   revises: str) -> str | None:
        """An edited message is a correction of what the original said, not a
        second message: plain text (and /note) goes to the server with
        `revises`, which replaces the note the original saved. Anything else —
        a command, a photo or file caption — is NOT re-run: an edit of
        "/forget 12" to "/forget 13" must not forget both, and a caption edit
        must not import or attach a file twice."""
        text = msg.get("text")
        if text and (not text.startswith("/") or text.startswith("/note ")):
            return self.handle(chat_id, text, uid, key=key, revises=revises)
        return ("✏️ I only apply edits to notes — send that again as a new "
                "message and I'll run it.")

    def route(self, chat_id: int, msg: dict) -> str | None:
        uid = (msg.get("from") or {}).get("id")
        if uid is None:
            return "error: missing sender"
        # Media branches call the server directly, so route renders their errors
        # the same way handle() renders command errors — otherwise a failed
        # transcription or import reaches the user as a bare "HTTP Error 422".
        # (handle() has its own try/except, so the text path never lands here.)
        key = _message_key(chat_id, msg)
        revises = _revised_key(chat_id, msg)
        try:
            if revises is not None:
                return self.route_edit(chat_id, msg, uid, key, revises)
            voice = msg.get("voice") or msg.get("audio")
            if voice:
                ext = ".ogg" if "voice" in msg else ".m4a"
                return self.handle_voice(voice["file_id"], "audio" + ext, uid,
                                         key=key)
            if msg.get("photo"):
                biggest = max(msg["photo"], key=lambda p: p.get("file_size", 0))
                return self.handle_photo(biggest["file_id"],
                                         msg.get("caption", ""), uid)
            doc = msg.get("document")
            if doc:            # .csv/.vcf = contact import; .json = graph restore
                return self.handle_document(doc["file_id"],
                                            doc.get("file_name", ""), uid)
            text = msg.get("text")
            if not text:
                return None
            return self.handle(chat_id, text, uid, key=key)
        except urllib.error.HTTPError as e:
            return _http_error_text(e)
        except urllib.error.URLError:      # HTTPError is a subclass — order matters
            return ("🔌 I can't reach my brain right now (the server isn't "
                    "responding). Try again in a moment.")
        except Exception as e:                                    # noqa: BLE001
            return f"💥 Something went wrong — {e}"


def main(argv: list[str] | None = None) -> int:
    """`relation-os bot [--config PATH]`. Stdlib only: a core install runs it."""
    args = sys.argv[1:] if argv is None else argv
    cfg = cfg_mod.load_for_cli(cfg_mod.config_path(args))
    if not cfg.telegram.bot_token:
        sys.exit("telegram.bot_token missing in config.yaml")
    Bot(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
