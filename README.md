# relationOs — Core Engine MVP

Working, tested implementation of the design doc's pipeline. Pure Python
(core dependencies: `jellyfish`, `PyYAML`), single SQLite file. This is the
engine AND the server: the Telegram bot, the Mini App and the coming phone
(Flutter) and Wear OS (Kotlin) apps are all clients of its `/v1` API.
It installs as one package, `relation-os`, and deploys as one Docker image.

## Why not a RAG agent?

A typical RAG agent chunks notes, embeds them, retrieves top-k, and lets the
model answer. That works for documents. It fails for a personal relationship
graph — and those failures are exactly what relationOs is built to prevent.

| Where a RAG agent fails | What relationOs does instead |
|---|---|
| Soft-matches names → silent wrong merges ("Arjoon" ≈ Arjun at 0.65) | Gray-zone ER: ask before merge; never invent a person for an ambiguous mention |
| Treats `Ma Clg Keerthana` as one opaque string | Token-level evidence: labels vs names measured from *your* corpus |
| Model "walks" the graph and invents paths | Deterministic BFS (`paths` / `edges_within`); LLM only phrases the result |
| Chunks have no typed identity or edge direction | Typed entities + relations; "A parent B" is structure, not prose |
| No reliable "why do you think that?" | Append-only facts with `source_note_id`; corrections supersede, never rewrite |
| Unbounded context → essay answers | Token-lean slice (≤3 people) + briefing hard-cap of 3 |
| Agent owns the loop; retrieval is opaque | Hybrid retrieve (FTS + cosine) feeds a grounded synthesizer that must not invent |

relationOs still uses retrieval and an LLM — for extraction and phrasing.
The engine owns identity, provenance, and graph truth. The model never does.

## Install

```bash
pip install "relation-os[server] @ git+https://github.com/ameerfayiz/relationOs.git"
# or, from a checkout:   pip install ".[server]"      (contributors: ".[dev]")
```

| Install | Gives you | For |
|---|---|---|
| `relation-os` | the engine, CLI, Telegram bot (jellyfish + PyYAML) | a client machine, a library user |
| `relation-os[server]` | + the HTTP API (FastAPI, uvicorn, python-multipart) | the host that owns the database |
| `relation-os[dev]` | + pytest, httpx | running the test suite |

Python ≥ 3.11. For reproducible installs pin the tested versions:
`pip install "relation-os[server]" -c constraints.txt`.

## Configure

All settings live in one YAML file — no environment variables. Unknown keys
are refused (a misspelled `allowed_user_ids` would otherwise open the bot to
everyone), and a `--config` path that does not exist is an error, never a
silent fall-back to defaults.

```bash
relation-os init-config          # writes ./config.yaml (mode 600) with a fresh server.internal_token
$EDITOR config.yaml              # pick llm.provider + its key, set telegram.bot_token
```

Every command takes `--config PATH`; without it, `./config.yaml`, else the
built-in defaults. The template documenting every key ships inside the package
(`relation_os/config.example.yaml`).

## Run

```bash
relation-os serve                # HTTP API on :8321 — refuses to start without the token
relation-os bot                  # Telegram bot; empty allowed_user_ids = open signups
# bot: each Telegram sender gets an isolated graph (X-User-Id: telegram:<id>);
#      send text OR voice notes (whisper-large-v3-turbo via Groq) to save;
#      send a photo captioned with the person's name to attach it;
#      "/photo Arjun" or "show me picture of Arjun" to get it back;
#      ask in plain words — the server classifies note vs question, and answers
#      by reasoning over the graph:
#      "What gift should I get Arjun?" -> grounded in pens + surgery + daughter
python -m pytest tests/          # must stay green (needs the [dev] extra)

relation-os note  "person: Arjun; alias: AJ; int: fountain pens"
relation-os note  "person: Arjoon; loop: ask about surgery @2026-08-15"
#   -> CONFIRM? 'Arjoon' == person#1 (P=0.65)      gray zone, never silent-merges
relation-os confirm 2 1
relation-os brief Arjun              # loop-weighted top-3 briefing
relation-os ask   "pens"             # BM25 + vector, RRF-fused
relation-os slice AJ                 # ~15-token/line LLM context
relation-os calibrate                # correction thresholds for the active embedder
```

`relation-os` and `python -m relation_os` are the same command. CLI graph
commands work on the local `cli` tenant of the configured database; Telegram
users' graphs are reached through the API, which is the only process that
writes the file while it runs.

## The Mini App (a screen inside Telegram)

The server also serves a small web app at `/app/`: **Today** (what is due, with
the same buttons as a push), **People** (search by any part of a name, "talked
recently", "overdue", circles), a **Person** page (top of mind, rhythm, last
touch, contact details, gifts, connections, the full timeline, with forget,
done and "different person?" on every fact), **Review** (every "which Arjun
did you mean?" still waiting, including the ones that scrolled away in the
chat) and **Note**. It opens from the bot's menu button and reads the same
graph the chat writes.

1. Put the server behind HTTPS (Telegram opens Mini Apps over https only), so
   `https://<your host>/app/` reaches it.
2. In `config.yaml`, set `telegram.webapp_url: https://<your host>/app/`, and
   make sure the **server's** config has `telegram.bot_token` too: the page
   proves who it is with Telegram's signed `initData`, which only the bot token
   verifies. The page never sees the internal token.
3. Restart the bot; it sets the menu button on start.

For development without Telegram, run the server with
`allow_unauthenticated: true` on loopback and open
`http://127.0.0.1:8321/app/?user=<your telegram id>`.

## Backups and upgrades

The server copies its database once a day into `backups/` beside it and keeps
the newest 7 (`backup:` in config.yaml: `every_hours`, `keep`, `dir`). That is
the same disk: set `dir` to another one, or copy the folder away, to survive
losing the disk. By hand:

```bash
relation-os backup               # consistent copy -> <db dir>/backups/, safe while serving
relation-os backup /mnt/offsite  # or into any directory (or an exact file path)
relation-os migrate --check      # what an upgrade would change; exit 1 if anything is pending
relation-os migrate              # back up, then upgrade the schema (server stopped)
```

The database records its schema version. After installing a new release,
either run `relation-os migrate` with the server stopped, or just start the
server: it upgrades at startup, after writing a backup to `backups/`. Nothing
else ever changes the schema — the CLI and other readers refuse an outdated
file instead of migrating it, and every program refuses a file written by a
*newer* release (to downgrade, restore the backup taken before the upgrade).

Backups use SQLite's online backup API, so they are consistent snapshots even
while the server writes — unlike `cp` of a live database, which can miss what
is still in the `-wal` file. Each one is a single private (mode 600) file,
integrity-checked before it is kept. Photos (`db.media_dir`) are files, not
part of the database: copy that directory too. A backup keeps whatever it
captured — erasing a user (`/clear`, account deletion) does not reach into
backups taken before. The scheduled ones rotate out by themselves (a week, by
default); ones you made by hand are yours to delete.

## Deploy with Docker

One image runs every program: `serve` (default) and `bot`, plus any CLI
command. `compose.yaml` runs the server and the bot from it; the server keeps
the database and photos in the `data` volume and is published on port 8321, so
the phone app reaches it on your network; the bot uses the compose network.

```bash
docker compose build
(umask 077; docker compose run --rm --no-deps -T server init-config --docker - > config.yaml)
sudo chown 10001 config.yaml     # the container's service user; the file stays mode 600
sudo $EDITOR config.yaml         # llm keys, telegram.bot_token
docker compose up -d
docker compose logs -f bot
```

On a development machine, build the image with your own uid instead and skip
the `chown`: `docker compose build --build-arg UID=$(id -u)` (pass it on every
rebuild; uid 0 is refused — the service never runs as root).

- **Exactly one `server` per data volume.** It is the sole writer of the
  SQLite file: never `--scale server=2`, never a second `serve` on the same file.
- **Keep the volume on local disk.** SQLite locking is unreliable on network
  filesystems (NFS, SMB, most cloud file shares).
- **On a host the internet can reach**, change the server's `ports` to
  `["127.0.0.1:8321:8321"]` and terminate TLS in a reverse proxy — the default
  is plain HTTP on every interface, for a network you trust, and Docker's
  published ports bypass `ufw`.
- **Backups** are made daily into the volume (`/data/backups/`); take them off
  the host too. An extra one now:
  `docker compose exec server relation-os --config /config/config.yaml backup`
  and `docker compose cp server:/data/backups ./backups` (photos: `server:/data/media`).
  Each user can also `/export` their own graph from the bot.
- **Limits** (`limits` in config.yaml): each user gets
  `model_tokens_per_day` (1,000,000, about 300 messages) of the language model
  per UTC day, so nobody can run up your bill; past it their messages answer
  `429` with when it starts again, and everything that needs no model still
  works. A file may be `upload_mb` (50) at most. `0` turns either off.
- **Upgrades:** rebuild the image and `docker compose up -d`; the server
  migrates the schema at startup after a backup to `/data/backups/`.

## Architecture: one engine, many clients

```
relation_os                         one package, three layers
├── core     engine er extract embed db correct answer   a library — no HTTP, no process
├── api      server            `relation-os serve`: owns the database, the only writer
└── clients  telegram_bot      `relation-os bot`: speaks HTTP, never opens the database
```

A web or mobile UI is one more client of the same API: it authenticates its
own users, then calls the API with `X-Internal-Token` + `X-User-Id` exactly as
the bot does. It never imports the engine or opens the database file, so a UI,
the bot and future clients all see one graph through one set of invariants.
Installing `relation-os` (no extra) gives a client everything it needs.

- **Versioned API.** Every engine route lives under `/v1` (`POST /v1/notes`,
  `GET /v1/facts`, …); only `GET /health` is unversioned, so probes never
  move (it says only that the server and its database answer). An incompatible change ships as `/v2` beside it. The schema is at
  `/openapi.json`, its `info.version` the package version.
- **Identities, not Telegram ids.** `X-User-Id` is `<provider>:<subject>`:
  the bot sends `telegram:<user id>`, the CLI is `cli:local`, and a web UI
  picks its own namespace (`web:<its user id>`, `oidc.example:<sub>`). The
  same subject under two providers is two separate users. A bare id is
  refused with 400, never assumed to be Telegram's.
- **Export format.** `/v1/export` dumps carry `format_version`; a release
  refuses to restore a dump newer than it understands, and still restores
  dumps from before the field existed.
- **Safe retries.** `POST /v1/notes`, `/v1/notes/audio`, `/v1/message`,
  `/v1/correct` and `/v1/entities/{id}/touch` accept `Idempotency-Key: <request id>` (unique per user; the
  bot sends `<chat_id>:<message_id>`). A request whose key already wrote
  something writes nothing and answers the first answer with
  `"replayed": true`, without calling the LLM or speech provider again — so a
  client can retry a timed-out write. The bot does, for transient failures
  only. Reusing a key for a *different* request is a `422`.
- **Edits.** `/v1/notes` and `/v1/message` take `"revises": "<key of the
  edited request>"`: what the earlier version saved is retired (facts,
  relationships, gifts and contact details go stale, never deleted) and
  replaced by the edit. In Telegram,
  editing a message you sent does this; editing a command is not re-run.
- **Who you talked to, and when.** A note saying you met, called or messaged
  someone ("had coffee with Arjun", grammar `met:`/`call:`/`msg:`) records an
  interaction; something you were told about them does not. `POST
  /v1/entities/{id}/touch {"channel": "call", "date"?: "YYYY-MM-DD"}` logs
  one in one tap (the bot's `📞 ☕ 💬` chips on briefings and on `/facts
  <name>`). `/v1/facts?person=` (or `?entity_id=`) then returns
  `last_touch: {date, channel, ago}`, and the synthesis context carries it,
  so "when did I last see Arjun?" is answered from the graph.
- **Reminders and keep-in-touch.** "Remind me to call Arjun in 2 hours" or
  "… Friday at 5pm" stores an open loop with a time (the model copies the
  time from a precomputed list; a time you never said is dropped). The bot
  pushes it at that minute with `✅ done` / `⏰ 1h` / `⏰ tomorrow` buttons.
  Set a rhythm for someone (`/every Arjun 1m`, the chips offered after you log
  a call, or `PUT /v1/entities/{id}/cadence {"every_days": 30}`) and you get a
  nudge when it has been longer than that ("47 days since you called Arjun
  (you aim for monthly)") with that person's top facts and the touch chips;
  at most 3 nudges a day, and imported contacts are never nagged. The server
  decides when to push, in each user's own timezone: the daily digest at
  `briefing.hour`, nothing but a reminder you timed during quiet hours
  (`briefing.quiet_start`/`quiet_end`). Pushes are leased: the bot acks the
  ones it delivered (`POST /v1/notifications/ack`), and one that failed to
  send is offered again after 10 minutes instead of being lost.
- **It notices.** Three coffees with Meera about three weeks apart, and it
  offers once: "You talk to Meera about every 3 weeks — nudge you if it's
  been longer than a month?" (arithmetic over your own touches, no model).
  Mention Sahal's knee surgery and, two days after it, it asks "ask how it
  went?" unless you already called. With `briefing.opener: true` (and an LLM
  configured) a keep-in-touch push also suggests a one-line message, written
  only from the facts in that push.
- **You.** `/me` (or `GET /v1/facts?person=me`, the Mini App's You tab) shows
  what it knows about you: what you said about yourself, your people, who you
  talked to in the last 90 days and how, and who is slipping past their
  rhythm — computed from the graph, no model. With `profile.summary: true`
  (and an LLM configured) it adds a few sentences about you, each citing the
  facts it rests on; a sentence that cites nothing is dropped, and it is
  re-written at most weekly, only when something changed.
- **Small talk that teaches.** "hi" or "thanks!" gets a friendly reply plus
  one tip for something you have not tried yet (logging a call, setting a
  rhythm, answering a waiting question, `/brief`, reminders, imports, …),
  with an example that names someone you actually know. Code picks the tip
  from your own graph and the model only phrases it, in your tone. Without
  an LLM the tip is the reply. `chat.small_talk: false` turns it off.
- **Circles.** `/tag Arjun, Meera = college` (or `POST /v1/circles/tag
  {"members": [...], "circle": "college"}`) puts people in a named circle.
  The same line adds to a circle you already have, and `me` puts you in it;
  `/circles` lists them, shows who is in one, and takes someone out.
  `/every college 2m` then sets one rhythm for every member; a member's own
  tighter rhythm wins, and someone tagged later is counted from the day they
  joined.
- **Bring your history in.** Send the bot an `.ics` calendar export (`POST
  /v1/import/calendar`): attendees become people (an email merges them into
  someone you already have), past meetings become interactions, and a meeting
  coming up is briefed 30 minutes before it starts ("📅 Q3 review with Arjun
  at 17:00 — in 25 min" plus what you know about him). The same push fires for
  any timed meeting you dictate. Send a WhatsApp chat export (`.txt`, `POST
  /v1/import/chat`) and the days you talked over the past year become
  touches, so "last talked" and the rhythm offers work from day one. Only the
  dates are kept, never the messages. Group chats, and files whose dates
  cannot settle day-versus-month order, are refused rather than guessed.
  Re-importing either file adds nothing new.
- **Erased while in flight.** A write that was still being processed when the
  same user's graph was cleared, restored or deleted answers `409` and saves
  nothing.
- **Erasure.** `POST /v1/clear` with `{"confirm": "delete everything"}`
  erases the caller's graph and its photo files. Add `"scope": "account"` to
  delete the account as well (identities, timezone, everything); the bot's
  `/deleteaccount` asks first. Backups you made earlier still hold the data
  until you delete them.

## Modules → design doc

| File | Doc § | What's real |
|---|---|---|
| `db.py` | 3 | Full schema: append-only facts, provenance, FTS5, vec blobs, er_log |
| `er.py` | 5 | Blocking (phonetic + JW≥0.8), logistic score, 0.90/0.55 thresholds, decision logging for weight calibration |
| `engine.py` | 6, 7 | RRF (k=60) over FTS5 BM25 + brute-force cosine; briefing score with 45-day half-life, loop×3, date proximity; gray-zone merge |
| `extract.py` | 4 | Extractor interface + deterministic grammar mock |
| `embed.py` | 2 | Embedding interface + hashing embedder |
| `cli.py` | 11 | Product loop + token-lean slice serializer |
| `llm_extract.py` | 4 | Real sentence→graph: Anthropic, Groq, or Gemini adapter, constrained-JSON prompt (configure the selected API key in `config.yaml`; on Android swap `_call` for MediaPipe/Gemma) |

## The two intentional stubs

1. **`extract.RuleExtractor`** — deterministic dictation grammar so the
   pipeline runs offline and tests are reproducible. Production: one
   constrained-JSON LLM call implementing the same `Extraction` dataclass.
2. **`embed.embed()`** — feature-hashing embedder (lexical overlap only,
   no semantics). Production: on-device sentence model, 256d int8. Nothing
   downstream changes; `EMBED_DIM` is the only constant.

Everything else — schema, ER math, thresholds, RRF, ranking, merge,
loop resolution, slice format — is the production algorithm, not a mock.

## Apps: clients, not ports

The engine is not ported to the device. The graph, the model calls and every
decision stay on this server; apps render its answers.

- **Phone (Flutter, `apps/phone`)** — a thin `/v1` client like the Mini App: it
  computes no date and guesses no intent, sends one `Idempotency-Key` per action,
  and queues a note taken offline to send (exactly once) when the network returns.
- **Wear OS (Kotlin, Compose for Wear, `apps/wear`)** — talk, today, one-tap
  actions and a tile; talks to the phone over the Wearable Data Layer
  (`apps/protocol`), never to the server directly.

Build and run them: [`apps/README.md`](apps/README.md).

### Signing in from an app

Each client proves who its user is in its own way, and the server maps every
sign-in to one account:

| Client | Credential | Who vouches |
|---|---|---|
| Telegram bot | `X-Internal-Token` + `X-User-Id: telegram:<id>` | Telegram (the bot runs on your server) |
| Mini App | `Authorization: tma <initData>` | Telegram's signature with the bot token |
| Phone app | `Authorization: Bearer <access token>` | Google sign-in, then this server's session |
| Watch | none — it relays through the phone | the phone |

Turn on app sign-in by naming your apps' OAuth client ids:

```yaml
auth:
  oidc_clients: {google: ["1234-abc.apps.googleusercontent.com"]}
```

The app signs in once (`POST /v1/auth/sign-in` with the Google ID token) and gets
a 15-minute access token and a refresh token that rotates on every use; reusing a
spent refresh token ends the session (it was copied). Only hashes are stored.

To open the same memories in the app and the chat, the app calls
`POST /v1/auth/link` and opens `t.me/<your bot>?start=link_<code>`. The bot shows
the device and a four-digit number the app also shows; the user taps **Link**. The
account with no memories joins the other; two full accounts are never merged
(export or clear one first). `/devices` in the chat lists where you are signed in
and signs a lost phone out.

## Non-obvious behaviors the tests pin down

- Gray-zone (0.55–0.90) never auto-merges; `merge_entity` is user-triggered.
- Resolved loops drop out of briefings but stay in the graph (provenance).
- Recency term is exactly 0.5 at 45 days (`test_recency_decay`).
- Briefings hard-cap at 3.
