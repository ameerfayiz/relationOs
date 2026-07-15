# CLAUDE.md — Second Brain (voice-first personal CRM)

## What this is
Local-first "second brain": user speaks facts about people they know
("met Arjun, daughter got into med school, surgery next month"), engine
extracts typed entities (person | org | place) into a relationship graph,
and proactively surfaces briefings (top-3 facts + open loops) before the
user meets that person again. The graph is traversable: "whom do I know
from Zoho" (org neighborhood) and "how do I connect with X" (BFS chain
from the reserved SELF node) are answered by deterministic traversal,
with the LLM only phrasing the result. This repo is the **core engine** — a reference implementation to be
ported to Kotlin (Android + Wear OS). The full design doc lives in
`second-brain-mvp-design.md` (§ numbers below refer to it).

## Commands
```bash
pip install jellyfish pyyaml fastapi uvicorn pytest httpx
python -m pytest tests/ -q            # must stay green; run after every change
python -m secondbrain.cli note "person: X; int: ..."   # ingest (grammar mode)
python -m secondbrain.cli ask "query"                  # hybrid retrieval
python -m secondbrain.cli brief X                      # top-3 briefing
python -m secondbrain.cli slice X                      # token-lean LLM context
python -m secondbrain.cli confirm <dup_id> <target_id> # merge gray-zone match
cp config.example.yaml config.yaml    # ALL config + api keys live here; no env vars
python -m secondbrain.server          # HTTP API (owns the SQLite file)
python -m secondbrain.telegram_bot    # long-polling bot -> HTTP -> engine
```

## Module map
| File | § | Role |
|---|---|---|
| `db.py` | 3 | Schema + additive `MIGRATIONS` (ALTER on existing files). Single SQLite file with `tenant` table + `tenant_id` on every graph row: person(=entity)/alias/fact/edge/note/contact/gift/media + FTS5 + fact_vec + er_log. `ensure_tenant()` auto-provisions + seeds per-tenant SELF. Pre-tenant DBs must be deleted (`db.reset_db`) — no silent reassignment |
| `intent.py` | — | `Intent` contract + `RuleIntentClassifier` (offline/tests) + `LLMIntentClassifier` (falls back to rules on bad output). Kinds: note/correction/question/photo/chitchat |
| `correct.py` | — | Supersession: `RuleCorrector` (cosine + structural conflict, offline) + `LLMCorrector` (grounds target ids in the slice, falls back to rules). Confident target → auto-supersede; gray zone → `pending_retractions` for the user. **Never silently retract** — deleting the wrong memory is worse than keeping both |
| `er.py` | 5 | Entity resolution: blocking (kind-scoped, tenant-scoped) → logistic score → match/confirm/new |
| `engine.py` | 6,7 | `Engine(con, extractor, tenant_id)`. Ingest, RRF retrieval, briefing ranker, merge, loop resolution, graph traversal (`paths` BFS, `edges_within`) — every SQL is tenant-filtered |
| `extract.py` | 4 | `Extraction` contract (typed `EntityOut`) + `RuleExtractor` (deterministic grammar, used in tests) + `RELATIONS` vocabulary + `normalize_event`/`date_anchors` |
| `llm_extract.py` | 4 | `LLMExtractor`: Anthropic, Groq, or Gemini, config-configured, drop-in for RuleExtractor |
| `embed.py` | 2 | `embed(text)->list[float]` contract + hashing embedder |
| `cli.py` | 11 | CLI + slice serializer (line format below); uses tenant `"cli"` |
| `config.py` | — | YAML config loader + extractor factory. Single source of truth; env vars are forbidden |
| `server.py` | — | FastAPI over the engine. **The server process is the only writer** of the DB file; all clients go through HTTP. Requires `X-Telegram-User-Id` (and optional `X-Internal-Token`) per request; auto-provisions a scoped Engine. Lock-serialized single connection |
| `telegram_bot.py` | — | stdlib long-polling bot; auth = telegram.allowed_user_ids allowlist. Forwards sender `from.id` as `X-Telegram-User-Id` on every call (`chat_id` is reply-only). **Plain text → `POST /message`; the server classifies the intent and the bot only renders the result — the bot never guesses.** voice = note; photo+caption = attach to person; /ask /brief /photo /entities /facts /graph /merge /done /forget /delete-edge; /note forces ingest |
| `answer.py` | 11 | Synthesis: question → person detection (alias JW≥0.93 or JW≥0.85+phonetic) → slice context (≤3 people, RRF top-8 fallback + edges of retrieved people) → same-moment enrichment (sibling facts via shared source_note_id) → grounded LLM answer |
| `llm.py` | — | Shared LLMClient (Anthropic/Groq/Gemini completion); used by llm_extract and answer |
| `stt.py` | — | Speech-to-text contract `transcribe(bytes, filename)->str` + GroqTranscriber (whisper-large-v3-turbo) + shared stdlib multipart encoder |

## Invariants — do not break
1. **Append-only facts.** Facts are never rewritten or deleted; only
   `status` flips (active|resolved|stale). History is the product.
   **Correction = supersession**, never mutation: the wrong fact flips to
   `stale`, the new one records `supersedes_fact_id`. Wrong edges flip to
   `status='stale'` with `retracted_note_id` — never DELETEd. "Why did it
   once think this?" must stay answerable. Every read path
   (retrieval/briefing/slice/traversal/ER centroid) filters `status='active'`.
2. **Provenance.** Every fact, edge, contact and gift keeps
   `source_note_id`; notes are never deleted. "Why does it think this?"
   must always be answerable.
   Media rows keep both `local_path` (local-first source of truth) and
   `tg_file_id` (zero-bandwidth Telegram resend — an optimization, never
   the only copy).
3. **Never silent-merge in the gray zone.** ER decisions: P≥0.90 auto-merge,
   0.55–0.90 requires user confirmation (`merge_person`), <0.55 new person.
   **A confirm chip must be answerable without opening the DB**: it carries
   `describe_entity()` (kind + the one distinguishing fact) and renders as
   tappable Telegram inline buttons, never a raw id pair. "Is 'Zoho' the same
   as Zohi (org, Doshak works here)?" — not "may be person #4 → /merge 7 4".
   Never call a non-person entity a "person" in user-facing text.
4. **Briefings hard-cap at 3.** A briefing is glanceable in 5 seconds or
   it isn't a briefing.
5. **Local-first.** SQLite only. No cloud storage, no sync in this repo.
   Permitted network egress: `LLMExtractor` and the Telegram API. When the
   server runs, it is the sole DB writer — never open a second write
   connection to the same file.
6. **Interfaces over implementations.** Extractor and embedder are
   swappable contracts; downstream code must never know which is in use.
7. **Log every ER scoring pass to `er_log`** — it's the future training
   set for weight calibration.
8. **Minimal deps.** stdlib + jellyfish. No ORM, no vector DB, no ANN
   index (brute-force cosine is ms-fast at ≤100k facts — don't "optimize").
9. **Intent is classified once, server-side.** Clients send raw text to
   `POST /message`; they never pattern-match it themselves. The old
   `text.endswith("?")` heuristic sent "who is rashid" to the ingester, which
   invented an open loop out of a question — junk in an append-only graph.
10. **The note-taker is one reserved node per tenant, never a created one.** SELF
 (kind='self') is seeded by `db.ensure_tenant` — extraction/ER can never *create,
 match, or duplicate* it (`is_self_mention` routes self-mentions to `eng.self_id`
 in `engine.ingest`; ER blocks within kind and 'self' is not a kind
 extractors may emit). Facts and edges DO attach to SELF — "my name is
 Ameer" / "I work at X" are storable, and therefore correctable — but only
 ever to that one row per tenant. Self edges are what make "friend of a friend" chains
 traversable from the user.
 Entity kinds are `person | org | place | event | group` (+ reserved
 `self`); kinds never cross-match in ER. `event` = a gathering as a node
 (attendees via `attended` edges — "who else was there" is an edge query);
 `group` = a NAMED circle only, never derived from family words. Relations
 are normalized via `extract.RELATIONS` (father/dad → parent, works for →
 works_at, ...); unknown relations kept raw. Edge direction reads
 left→right: "A parent B" = A is B's parent. Edges carry optional
 whitelisted attrs (`role`, `since`, `date` — `clean_edge_attrs` is the
 boundary guard) + provenance; first sighting wins on duplicates.
 Traversal (`engine.paths`, `engine.edges_within`) is deterministic BFS —
 the LLM never walks the graph, it only phrases PATH/E lines handed to it.
15. **Multi-tenant isolation.** Telegram sender `from.id` is the tenant key
 (`chat_id` is reply-only). The bot sends `X-Telegram-User-Id` on every
 request; when configured, also `X-Internal-Token` matching
 `server.internal_token`. The server auto-provisions on first sight and
 scopes every Engine. Media lives under `media/<tenant_id>/`. A pre-tenant
 DB must be deleted/reset — connect() refuses to open it.
13. **Recurring dates score by nearest occurrence.** `fact.recurrence='yearly'`
   (birthdays, anniversaries): `_event_epoch` returns the occurrence nearest
   to today (Feb 29 → Feb 28 off leap years), so date_prox never ages a
   birthday out of briefings. One-shot dates are untouched — the pinned math
   constants are unchanged.
14. **Transient provider errors retry with backoff** (`llm.RETRY_CODES`:
   429/5xx, delays 1s/3s/8s); auth and validation errors fail fast. A Groq
   free-tier rate limit must never surface as a bot error.
11. **Never let the model do date arithmetic.** `date_anchors()` ships a
   pre-computed calendar in the prompt; the model copies a listed value. Models
   resolve "last Monday" to a Tuesday. `normalize_event()` is the boundary
   guard: unparseable dates become NULL, never a stored string the scorer
   will later choke on.
12. **Address people by id, not name.** Names are not unique (duplicates await a
   merge). Synthesis resolves names → ids once, then slices by id.

## Math constants (change only with justification + test update)
- ER: `z = 3.0·s_name + 1.5·s_phon + 2.0·s_ctx − 3.5`; thresholds 0.90 / 0.55
  - s_name = Jaro-Winkler vs best alias; s_phon = Metaphone match;
    s_ctx = cosine(note vec, centroid of person's fact vecs)
- Retrieval: RRF with k=60 over {FTS5 BM25 top-20, cosine top-20};
  person-scoped pre-filter when the query names a resolved person
- Correction: cosine(new claim, stored claim) ≥ 0.45 auto-supersede, 0.25–0.45
  ask the user, < 0.25 ignore. Calibrated against the **lexical** hashing
  embedder ("works at Voicetech" vs "works at Voicestack" = 0.50; unrelated
  = 0.00). It cannot see "works at Infosys" vs "moved to Zoho" (0.00, no shared
  tokens) — `FUNCTIONAL_RELATIONS` edge retraction covers that structurally,
  and `LLMCorrector` covers it semantically. Re-tune if `embed.py` ever
  becomes semantic.
- Briefing: `score = 3.0·is_loop + 1.0·e^(−λΔt) + 2.0·date_prox + 0.5·importance`
  - λ = ln2/45 (45-day recency half-life), date_prox = e^(−|days|/14)
  - pinned by `test_recency_decay_halves_at_45_days`
- Embeddings: 256-dim, L2-normalized (`EMBED_DIM` in db.py is the only knob)

## Graph slice line format (§11) — token-lean LLM context
```
P<id> name [| k:org|place|event|group] | a:alias1,alias2 | i:importance
F<id> P<id> <yymmdd> <cat> text [@yyyy-mm-dd [hh:mm]] [!yearly] [!loop]
E P<id>(name) <relation> P<id>(name) [{role=... since=... date=...}]
PATH me -rel-> P<id>(name) <-rel- P<id>(name) ...
C P<id> <channel> <value>                       (contact details, max 5)
G P<id> given|received <item> [(occasion)] [@date]   (gift log, max 8)
```
PATH lines are BFS chains (`engine.paths` → `cli.render_path`); from SELF they
start as `PATH me`, between two detected people as `PATH P<a>(name) …`. Arrow
direction preserves stored edge direction. Synthesis context adds the
`edges_within` neighborhood + SELF→each PATH + pairwise PATH when ≥2 people
are named (depth up to 8 — colleague/spouse chains outrun the old 4-hop cap).
The synthesis prompt tells the model never to suggest re-gifting a G-line item.
`event_date` (ISO date) and `event_time` (ISO `HH:MM`) are separate columns;
the time is display-only — `date_prox` scoring stays day-granular, so the
pinned math constants are unaffected. Serialize via `cli.event_suffix()`;
slice via `slice_person_id()` (id) or `slice_person()` (name → id → slice).
Categories: fam wrk hea int pre evt. Whole-graph serialization is
forbidden; LLM calls get `slice(person)` = P-line + top-K(15) ranked facts
+ 1-hop edges (~250 tokens regardless of graph size). Synthesis (`/answer`)
is the consumer: slices in, grounded natural-language answer out. The
synthesis prompt forbids inventing facts; keep that rule if editing PROMPT.
In server.py the LLM call happens OUTSIDE the db lock — keep it that way.

## Config (config.yaml — the ONLY config source, no env vars)
```yaml
db:       {path: secondbrain.db}
llm:      {provider: rule|anthropic|groq|gemini, model: null, anthropic_api_key: "", groq_api_key: "", gemini_api_key: ""}
server:   {host: 127.0.0.1, port: 8321, internal_token: ""}
telegram: {bot_token: "", allowed_user_ids: [], server_url: http://127.0.0.1:8321, poll_timeout: 30}
```
`stt` uses `llm.groq_api_key` (whisper-large-v3-turbo runs on Groq).
`provider: rule` = deterministic grammar parser, no key needed (tests, offline).
`server.internal_token` — when non-empty, requests must also send `X-Internal-Token`
(the bot does this). Empty = trust localhost (dev).
config.yaml is gitignored territory — never commit keys; config.example.yaml is the template.
Rules: temperature ≤0.2; output must survive `_clean()` (strips
`<think>` blocks, markdown fences, stray prose). Prefer non-reasoning
models — this is pure structured extraction. Changing `PROMPT` requires
keeping the JSON schema identical or updating `extract()` parsing + tests
together.

## Testing conventions
- Every behavior claim in this file has a pinning test; new invariants
  need one too.
- Tests use `RuleExtractor` (deterministic) — never hit a network in tests;
  mock `LLMExtractor._call` only.
- In-memory DB (`db.connect(":memory:")`) per test.

## Roadmap (do not build ahead of need)
- v1 remaining: calendar-trigger briefing notification
- v2: Kotlin port (Room/SQLDelight + MediaPipe LLM/embedder + WorkManager;
  watch = dumb capture terminal, briefings pre-pushed via Data Layer),
  multi-hop graph queries, stale-fact review screen
- Deliberately excluded from this repo: sync, sharing, photos, iOS
