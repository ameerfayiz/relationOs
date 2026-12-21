# relationOs — Production-Readiness Implementation Plan

Source: engine audit of 2026-07-16 (all 186 tests green at time of audit).
Scope: correctness, robustness, retrieval quality, and generic-use product gaps.
**Out of scope by decision:** security & compliance items (auth model, upload
caps, rate limiting, GDPR/erasure, PII logging).

Ordering rationale: crashers and data-integrity fixes first (cheap,
user-facing), then the lock-hygiene refactor because the embedder swap depends
on its shape, then retrieval quality (which makes the "ask anything in natural
language" promise true), then multi-user robustness, then product features.

Every fix follows the repo's test conventions (CLAUDE.md): `RuleExtractor` in
tests, in-memory DB per test, no network in tests, and every fixed behavior
gets a pinning test.

---

## Phase 0 — Crashers & data integrity (~1 day, no design risk)

Items are independent; ship each as a single commit with its pinning test.

### 0.1 FTS5 syntax crash in `ask()`

**File:** `relation_os/engine.py` (`Engine.ask`, the `fts_q` construction)

**Bug (reproduced):** `eng.ask("what's up?")` raises
`sqlite3.OperationalError: fts5: syntax error near "'"`. When no query token
passes `isalnum()`, the raw user string is passed to FTS5 `MATCH`. Any
apostrophe/punctuation-only query (typical of voice transcripts) 500s `/ask`
and the synthesis fallback context path.

**Fix:**
- Build the FTS query from `re.findall(r"[a-z0-9]+", query.lower())`, joined
  with `" OR "`. Never fall back to passing raw user text into `MATCH`.
- If no tokens survive, skip the FTS retriever entirely (`lex = []`) and let
  the cosine retriever carry the query — RRF already tolerates an empty list.
- Side benefit: `"arjun's"` currently contributes nothing; the regex recovers
  `arjun`.

**Tests:** `ask("what's up?")`, `ask("???")`, `ask("c++ dev")` return without
exception; a punctuation-heavy query still returns vector-retriever results.

### 0.2 Bot crash on long replies + no message chunking

**File:** `relation_os/telegram_bot.py` (`Bot.run`, `Bot.send`)

**Bug (traced):** in `run()`, `self.send(chat, reply)` sits *outside* the
try/except. Telegram rejects messages over 4096 chars with HTTP 400; a
`/graph` or `/facts` reply on a few hundred entities raises through `run()`
and kills the bot process. There is no chunking anywhere.

**Fix:**
- Move `self.send(...)` inside the existing `try` in `run()`; on send failure,
  log and continue the update loop — one reply must never kill the poller.
- Add a pure `chunk_text(text, limit=4096)` helper that splits on line
  boundaries (hard split for a single overlong line). `send()` loops over
  chunks; inline-keyboard buttons attach to the **last** chunk only.
- This covers `/graph`, `/facts`, `/entities` at any graph size — no
  server-side pagination needed.

**Tests:** unit-test `chunk_text` (line boundaries, single long line,
exact-limit input); bot test with mocked `_http` asserting multiple
`sendMessage` payloads each ≤4096, and that a raised `HTTPError` from send
does not propagate out of the update loop.

### 0.3 `er_log` decision labels the wrong candidate

**File:** `relation_os/er.py` (`resolve`)

**Bug (traced):** the final `decision` is written to `last_log_id` — the last
*iterated* candidate, not the best-scoring one that actually won. With
multiple candidates the training labels attach to arbitrary rows, quietly
poisoning the calibration data that invariant 7 exists to collect.

**Fix:** track `best_log_id` alongside `best` inside the candidate loop; write
the final decision to the best candidate's row.

**Tests:** two candidates where the higher-scoring one is inserted first;
assert its `er_log` row carries `match`/`confirm` and the loser's row stays
`"?"`. This is a pinning test for invariant 7.

### 0.4 Rule-mode intent misrouting on `" not "`

**File:** `relation_os/intent.py` (`RuleIntentClassifier._CORRECTS` and its
matching logic)

**Bug (traced):** the substring sweep
`any(low.startswith(c) or f", {c}" in low or f" {c}" in low ...)` with
`c = "not "` classifies *any* message containing `" not "` as a correction —
"Arjun is not coming to the party" gets routed to the corrector, which can
auto-supersede topically-close facts. Hits `provider: rule` mode and the LLM
classifier's fallback path (i.e., exactly during provider outages).

**Fix:** remove bare `"not "` from the substring sweep. Corrections keep the
`startswith` phrases (`actually`, `i meant`, `scratch that`, …) plus a
contrast-shape regex `,\s*not\s+\w` — the "X, not Y" pattern that actually
signals a correction.

**Tests:** "Arjun is not coming to the party" → `note`; "she works at Zoho,
not Infosys" → `correction`; existing `test_intent_routing.py` pins unchanged.

---

## Phase 1 — Lock hygiene: no network I/O under the DB lock (~2–3 days)

**Files:** `relation_os/engine.py`, `relation_os/correct.py`,
`relation_os/server.py`

**Bug (traced):** the CLAUDE.md invariant "the LLM call happens OUTSIDE the db
lock" is honored for synthesis but violated on `/notes`
(`defer_or_ingest` → `extractor.extract` is a network call under `lock`),
`/references/{id}/select` (re-extraction under lock), and `/correct`
(LLM target selection + extraction under lock). With retry backoff
(1s/3s/8s, 120s timeout per attempt), one slow provider call can hold the
single global lock for minutes — freezing every tenant, including `/health`.

This is one refactor with one principle: **the lock guards SQLite only;
extraction, embeddings, and correction LLM calls all happen outside it.**
Design it embedder-aware now so Phase 2 slots in without touching it again.

**Design:**

1. **Prepare/commit split for ingest.** New
   `Engine.prepare_note(transcript, ts) -> PreparedNote` holding the
   `Extraction` **and precomputed fact vectors** (today `embed()` is
   microseconds; after Phase 2 it is a network call — build the seam now).
   `prepare_note` is pure: no DB access. `ingest()` and
   `_analyze_references()` gain an optional `extraction=`/`prepared=`
   parameter; when absent they extract internally, so every existing test
   (which calls `ingest(text)` directly with `RuleExtractor`) stays green.
2. **`/notes`:** extract + embed outside the lock, then
   `with lock: defer_or_ingest(text, prepared=...)`.
3. **`/references/{id}/select`:** three steps —
   (a) short lock: validate the pending row, read note text + bindings;
   (b) no lock: re-extract;
   (c) lock: re-check `status='pending'` (guards the gap between a and c),
   then bind and ingest.
4. **`/correct` (`LLMCorrector`):** phase A under lock (build context +
   `before` active-fact id set); phase B outside the lock (target-selection
   LLM call **and** extraction); phase C under lock (ingest with the prepared
   extraction, supersede only ids ∈ `before` and still active, retract
   functional edges). `RuleCorrector` is only ever paired with
   `RuleExtractor` (see `config.build_corrector`), so it stays single-phase.
5. **Cleanup while in here:** make `ingest()` return `note_id` and remove both
   `SELECT MAX(id) FROM note` lookups (`engine.defer_or_ingest`,
   `correct.RuleCorrector.apply`) — that pattern only works because of the
   very lock this phase loosens.

**Pinning test:** inject a fake extractor into the app whose `extract()`
asserts `not app.state.lock.locked()`; hit `/notes`, `/correct`, and the
reference-select flow. This turns the CLAUDE.md invariant into an enforced
test instead of a comment.

---

## Phase 2 — Semantic retrieval (~3–4 days; the "ask anything" promise)

**Files:** `relation_os/embed.py`, `relation_os/config.py`,
`relation_os/db.py`, `relation_os/correct.py`

**Problem (reproduced):** the hashing embedder is lexical, not semantic —
"whom do I know in finance" ranks *"fountain pens"* above "works at Goldman
Sachs as an analyst". The natural-language-query pitch only holds after a
real embedding model is in place. The interface is already swappable
(invariant 6); this phase does the swap properly.

**Design:**

1. **Embedder contract:** an `Embedder` interface with two implementations —
   `HashEmbedder` (current code; default; offline/tests) and `GeminiEmbedder`
   (`gemini-embedding-001` with `outputDimensionality: 256` — Matryoshka
   truncation means `EMBED_DIM=256` and every blob format stays identical;
   L2-normalize client-side; reuse `llm.post()` so retry/backoff comes free).
   Config: `embed: {provider: hash|gemini}`, reusing `llm.gemini_api_key`.
2. **Space identity + backfill:** vectors from different embedders must never
   be compared. Add a tiny `meta(key, value)` table storing the embedder tag.
   On startup, if the configured tag ≠ stored tag, re-embed every fact
   (batched, logged) and update the tag. At ≤100k facts this is minutes,
   once. Refuse to serve with a mismatched, un-migrated store.
3. **Query path:** `ask()` embeds the query — after this phase that is a
   network call, so it follows the Phase 1 rule: compute the query vector
   before taking the lock (`ask(..., query_vec=)`).
4. **Threshold re-tuning:** `T_RETRACT`/`T_ASK` (0.45/0.25) and ER's `s_ctx`
   weighting are calibrated against the *lexical* embedder — CLAUDE.md
   explicitly requires re-tuning if `embed.py` becomes semantic. Make them
   config-overridable with per-embedder defaults, and add a small calibration
   script that replays `er_log` plus a fixture of correction pairs against
   the active embedder to propose thresholds. Hash defaults stay pinned by
   existing tests; semantic defaults get their own fixture-based test.

**Acceptance test:** the probe that failed in the audit — "whom do I know in
finance" must rank "works at Goldman Sachs" above "fountain pens".

**Dependency:** requires the Phase 1 prepare/commit seam.

---

## Phase 3 — Multi-user robustness (~2–3 days)

### 3.1 Bot concurrency (head-of-line blocking)

**File:** `relation_os/telegram_bot.py` (`Bot.run`)

**Problem:** the long-poll loop processes updates strictly sequentially — one
user's 10-second synthesis blocks every other user's messages.

**Fix:**
- Keep the single long-poll loop as dispatcher; hand each update to a
  `concurrent.futures.ThreadPoolExecutor(max_workers=8)` (stdlib — respects
  the minimal-deps invariant).
- Preserve per-chat message ordering with a `defaultdict(threading.Lock)`
  keyed by `chat_id`: each worker takes its chat's lock, so one user's slow
  request no longer blocks other users, while each user's own messages stay
  ordered.
- Offset handling unchanged (already advanced on dispatch).

**Tests:** deterministic threading test with `threading.Event` — chat B's
reply completes while chat A's handler is deliberately blocked; per-chat
ordering pinned.

### 3.2 Per-tenant timezone

**Files:** `relation_os/db.py` (additive `MIGRATIONS` entry:
`tenant.tz TEXT`), `relation_os/extract.py` (`date_anchors`),
`relation_os/engine.py`, `relation_os/answer.py`,
`relation_os/telegram_bot.py`, `relation_os/server.py`

**Problem:** `date_anchors`, briefing scoring, the synthesis prompt date, and
slice rendering all use server-local time. A user 10 hours offset gets the
wrong "yesterday" — which is then *permanently written into an append-only
graph* as a wrong `event_date`.

**Fix:**
- `tenant.tz` (IANA name, stdlib `zoneinfo`), default NULL = server-local, so
  **all pinned math/date tests stay byte-identical**.
- Engine resolves `self.tz` at construction; `date_anchors(note_ts, tz)`,
  briefing `today`, the synthesis prompt date, and slice date rendering
  become tz-aware. `_event_epoch` keeps day-granular scoring — the pinned
  constants are untouched; only *which* day "today" is changes.
- UX: `/timezone Asia/Kolkata` bot command → new `POST /tenant/tz` endpoint;
  validate against `zoneinfo.available_timezones()`.

**Tests:** a tenant at `Pacific/Auckland` gets a different `today=` anchor
line than server-local at a boundary timestamp; the default-NULL path pins
current behavior exactly.

---

## Phase 4 — Product features for generic use (~1 week)

### 4.1 Proactive briefing push (the v1 roadmap gap)

**Depends on 3.2 (timezone).**

- New `GET /due-briefings` on the server: per tenant, facts with `event_date`
  within N days (nearest-occurrence for `recurrence='yearly'`) plus dated
  open loops — reusing `_event_epoch`, hard-capped at 3 per person
  (invariant 4).
- A `notification_log(tenant_id, fact_id, sent_date)` table
  (append-only-friendly) prevents re-sends.
- The **bot** owns delivery: a scheduler thread wakes at each tenant's
  `briefing_hour` (tenant tz; config default 8), calls the endpoint, pushes
  via Telegram. For private chats `chat_id == user_id`, which the tenant
  table already stores. Server computes, bot renders — same split as
  everything else.

### 4.2 Business relation vocabulary

**File:** `relation_os/extract.py` (`RELATIONS`, `ROLE_WALK`),
`relation_os/correct.py` (`FUNCTIONAL_RELATIONS`)

- Extend `RELATIONS` with `client_of`, `vendor_of`, `reports_to`, `manages`,
  `invested_in`, `advises` + synonyms; matching `ROLE_WALK` entries; review
  `FUNCTIONAL_RELATIONS` (`reports_to` is functional; `client_of` is not).
- The extraction prompt's relation list is generated from `RELATIONS`, so it
  updates mostly for free.
- **Deliberately not doing:** per-tenant custom fact categories. The
  `category` CHECK constraint, the extraction prompt, and the briefing scorer
  all depend on the closed set, and SQLite cannot alter a CHECK without a
  table rebuild. Business facts map cleanly onto `wrk`/`evt` today;
  per-tenant ontology belongs in the Kotlin product ("do not build ahead of
  need").

**Tests:** normalization tests for the new synonyms; role-walk tests
("Acme's account manager").

### 4.3 Export, then import

- **Export first** (cheap; doubles as the missing backup story):
  `GET /export` → full tenant JSON (notes, facts including stale ones, edges,
  contacts, gifts, media metadata) + a CLI `export` command.
- **Import:** CSV/vCard contacts → person + contact rows, all
  provenance-anchored to one synthetic note per import file (invariant 2
  holds). Batch ER policy: exact-alias match merges; everything else creates
  new and the summary lists gray-zone pairs for later `/merge` — a batch
  import must not fire 200 confirm chips.

---

## Deferred (explicitly not in this plan)

- **Read-connection pool / per-tenant DB files.** After Phase 1 the lock only
  guards millisecond SQLite operations; revisit only if a hosted deployment
  exceeds roughly 20 concurrent active users. (Superseded: the multi-user
  product is this hosted server, with the phone and Wear OS apps as `/v1`
  clients — see CLAUDE.md Roadmap v2, not an on-device port.)
- **Per-tenant custom ontology.** See 4.2 — Kotlin-product scope.
- **Security & compliance items** (auth model, upload caps, rate limiting,
  GDPR/erasure/export-as-right, PII in logs) — excluded from this plan by
  decision. Note: if context logging is wanted anyway, a
  `server.log_context: false` config default (size-only line, full dump
  opt-in) is a ~30-minute change to `server._log_llm_input`.

---

## Sequencing summary

| Order | Phase | Effort | Depends on |
|---|---|---|---|
| 1 | 0.1–0.4 crashers & data integrity | ~1 day | — |
| 2 | 1 lock hygiene (prepare/commit) | 2–3 days | — |
| 3 | 2 semantic embedder | 3–4 days | Phase 1 |
| 4 | 3.1 bot worker pool | ~1 day | — |
| 5 | 3.2 per-tenant timezone | 1–2 days | — |
| 6 | 4.1 proactive briefings | 2–3 days | 3.2 |
| 7 | 4.2 business relations | 1–2 days | — |
| 8 | 4.3 export / import | 2–3 days | — |
