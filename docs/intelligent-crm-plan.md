# relationOs — Intelligent Personal CRM Plan

Source: engine audit of 2026-12-16 (633 tests green, HEAD `44b0e62`).
Goal: close the gaps between relationOs and a generic personal CRM (Monica,
Clay, Dex) so it can be marketed as an **intelligent personal CRM**, without
breaking a single invariant in CLAUDE.md.

What relationOs already does better than those products (keep it the lead
story): free-form voice/text capture, a typed relationship graph, identity
that asks instead of guessing, append-only history with provenance,
graph-traversal answers. What it lacks is the **relationship-maintenance
loop**: knowing when you last talked to someone, nudging you before a
relationship drifts, reminding you at the right minute, and a screen to
browse it all.

**What "intelligent" means here.** Every trigger is deterministic, computed
from the graph: who is overdue, what is due, what just happened. The LLM only
extracts and phrases. That is the existing division of labor (BFS walks, the
model phrases; dates are precomputed, the model copies). It is also the
marketable promise: *it never invents, it remembers*.

---

## The design spine: three concepts, all on existing seams

| New concept | Rides on | Instead of |
|---|---|---|
| **Interaction** — "I met / called / messaged X on D" | a `fact` with a new `interaction` column | a new table with its own correction, split, export, restore and wipe paths |
| **Delivery ledger** — "I pushed X about Y on D, and it arrived" | `notification_log`, generalized | a second log table per reminder type |
| **Due item** — "something to tell the user now, and why" | `due_briefings`, refactored into triggers | a new scheduler per feature |

Everything else in this plan (nudges, reminders, follow-ups, the Mini App,
circles, imports) is a consumer of these three.

---

## Phase 0 — Hosted production baseline

**Decision (2026-12-16): production is a hosted server**, not local-only.
Invariant 5 now reads "single-file, self-hostable": one SQLite file per
deployment, owned by the server process, on the user's machine or a hosted VM.

### 0.1 Done (commit after `e6cd053`)

- **The API fails closed.** The server used to trust any caller holding a
  Telegram id whenever `internal_token` was empty, guarded only by a comment.
  A hosted server binds 127.0.0.1 behind its reverse proxy, so a bind-address
  check can't detect exposure. Now `server.main()` refuses to launch unless
  `ServerConfig.startup_error()` passes:
  - a token of at least 24 characters, or
  - the dev-only `allow_unauthenticated: true` on a loopback bind.
- **Constant-time token check** (`hmac.compare_digest`) in one
  `_require_internal` helper shared by every route.
- **Pushes reach open signups.** With an empty `allowed_user_ids`, the
  briefing loop used to push to nobody. The bot now reads the roster from
  `GET /tenants/push-roster` (now `/v1/tenants/push-roster?provider=telegram`),
  which takes the bot's token and no tenant identity.

**Packaging and deployment (done).**

- relationOs installs as one package, `relation-os`:
  - core deps run the engine, CLI and bot;
  - `[server]` adds the API;
  - one `relation-os` command (`serve`, `bot`, `init-config`, graph commands) with `--config PATH`.
- The config loader refuses unknown keys and missing paths. `init-config`
  writes a config with a fresh token.
- One Docker image runs every program. `compose.yaml` runs server + bot:
  - one data volume;
  - a read-only config mount;
  - server unpublished.

  A future UI is another HTTP client of the same API and the same image's
  `serve`, not a second engine.
- **Versioned schema, explicit upgrades, online backups (done).** The file
  records its schema version.
  - Migrations are numbered and atomic.
  - Opening never migrates, and a newer file is refused.
  - The server upgrades at startup after a backup; `relation-os migrate [--check]` does the same by hand.
  - `relation-os backup` takes a consistent copy while the server runs.
- **Provider-neutral identity and a versioned API (done).** Schema v2 moves
  identity out of the tenant row:
  - `tenant_identity(provider, subject) → tenant_id`. The CLI became
    `cli:local` and every other tenant `telegram:<id>`; tenant ids are
    unchanged, so every graph row keeps its owner.
  - `X-User-Id: <provider>:<subject>`; a bare id is a 400.
  - The roster is per provider: `GET /v1/tenants/push-roster?provider=telegram`.
  - Every engine route is under `/v1`; `/health` stays unversioned. Export
    dumps carry `format_version`.

  A web UI or the Kotlin app is now a new provider name, not a new column.
  Linking two identities to one tenant (sign in on the web as your Telegram
  self) is one more `tenant_identity` row; its verification flow is built
  when a second client exists.

- **Erasure and idempotent notes (done).**
  - Photo files have one owner, `media.MediaStore`, with one directory per
    tenant. Every wholesale rewrite (`/clear`, restore, account deletion)
    deletes the files no row names any more, after the rows are committed.
  - A file is served only from the caller's own directory. Before this, a
    crafted restore dump could read any file the server could open.
  - `/clear` takes `scope: account` to delete the user entirely (identities,
    timezone); the bot asks first via `/deleteaccount`.
  - `Idempotency-Key` on note-writing routes (migration 3, `note.client_key`):
    a retry writes nothing and replays the note's receipt. The bot keys every
    message and retries keyed writes on transient failures.
  - Edits, retried corrections, races (migration 4): a key is fingerprinted
    (reuse for a different request is a 422, not a replay); an edited message
    revises the note its original wrote (old facts and relationships go stale,
    `note.revises_note_id` records why); a correction stores its answer, so a
    retry replays it instead of correcting twice; a write that raced a
    clear/restore/account deletion answers 409 and saves nothing.
  - Gifts and contacts retire like edges (migration 5), so a revision retires
    them too and a retired phone number never acts as an import identifier.
  - Still open: a retried question is answered again (and recorded as a second
    conversation turn); editing a correction does not undo what it retracted.

### 0.2 Still to do before a public launch (~3–4 days, ops more than code)

| Item | Why | How |
|---|---|---|
| **TLS + reverse proxy** | The Mini App needs HTTPS; the API must never be public by accident | Caddy (automatic certificates) on the VM; app server and bot on 127.0.0.1. Path allow-list: only the Mini App and its API routes are public. `/health`, `/v1/export`, `/v1/import/*`, `/v1/clear` and `/v1/tenants/*` stay internal. |
| **Backup schedule** | One file holds every user's graph | `relation-os backup` exists (online, consistent, a reader). Still to do is the ops around it: a nightly cron, encrypted, copied off the VM, with a restore tested monthly. |
| **Encryption at rest** | It's people's private lives | Encrypted VM disk (provider default) plus encrypted backups. SQLCipher would add a dependency (invariant 8) for little gain over disk encryption. |
| **Rate limiting, upload caps** | Today only the bot can call the API; the Mini App makes routes publicly callable | At the proxy: per-IP request rate, and a body cap of 20 MB, matching Telegram's own bot download limit. |
| **`/health` content** | It returns the tenant count, which is business data | Keep it internal (proxy allow-list) or reduce it to `{"ok": true}`. |
| **Privacy disclosure** | Note text goes to the configured LLM, embedding and speech providers | A privacy page naming them; prefer providers with no-training/zero-retention terms. "Local-first" is no longer an honest marketing claim on the hosted plan. The honest claim is: *your data is one isolated, exportable, erasable graph*, backed by `/export` and `/clear`. |
| **Capacity** | One process, one SQLite writer, one lock | Network calls are already outside the lock (invariant 16), so the lock covers only millisecond SQL. One VM serves thousands of mostly-idle users. Watch p95 lock wait; the scale-out path is one DB file per tenant shard, not a second writer. |

---

## Phase 1 — Interactions: the foundation (~3–4 days)

**Status: done** (migration 6). As designed below, with three deviations:
- no `fact_touch` partial index — `last_touch` seeks the existing
  `fact_tenant_entity` and `fact_participant_entity` indexes, and the planner
  never chose the partial one;
- no CHECK on `fact.interaction` — a released migration cannot follow the
  vocabulary; the boundary (B13) and restore enforce `extract.INTERACTIONS`;
- the touch route builds its extraction with `prepare_note(extraction=,
  bindings=)`, so the built extraction still passes `normalize_extraction` and
  embeds outside the lock; the bound id is re-checked under it.
The person "card" is `/v1/facts?person=` (it returns `entity_id` and
`last_touch`). Not built: `describe_entity` using last touch as a namesake
hint.

### 1.1 An interaction is a fact

**Problem.** Nothing in the graph records that the user and X actually talked.
Notes can't be used as a proxy:
- "Arjun told me Meera is pregnant" names Meera, but is hearsay.
- A contact import is a note that names 2,000 people.

"Last talked", keep-in-touch nudges, "who did I meet last month" and the
playbook's real-estate "last visit" all need this signal.

**Why a fact column and not a new table.** "Had coffee with Arjun at Blue
Tokai" is memory content as well as an interaction: it belongs in briefings,
retrieval and synthesis. As a fact it inherits, for free:
- append-only supersession ("no, that was a call");
- provenance (`source_note_id`);
- `split_fact` ("that was the other Arjun");
- participants ("dinner with Arjun and Meera" touches both);
- export/restore, `_WIPE_ORDER` and FTS.

A separate table would need every one of those re-implemented, which is
exactly the second path CLAUDE.md forbids.

**Schema** (`db.py`, additive `MIGRATIONS` entry):
```sql
ALTER TABLE fact ADD COLUMN interaction TEXT
  CHECK(interaction IS NULL OR interaction IN ('met','call','message','video','email'));
-- last-touch reads: small partial index, only interaction rows
CREATE INDEX IF NOT EXISTS fact_touch ON fact(tenant_id, entity_id, event_date)
  WHERE interaction IS NOT NULL AND status='active';
```
The vocabulary's single home is `extract.INTERACTIONS`, like `CATEGORIES`.
`db.py` and `_restore` read it from there.

**Extraction contract** (`extract.py`, `llm_extract.py`):
- `FactOut.interaction: str | None = None`.
- The LLM prompt gains one field plus one rule: *set only when the note-taker
  personally met, called or messaged this person; never for something
  reported by someone else*. That is about 40 prompt tokens per extraction.
  It buys every feature in Phase 2.
- `RuleExtractor` grammar gains `met:`, `call:` and `msg:` heads
  (`person: Arjun; met: coffee at Blue Tokai`), so tests stay offline.

**Boundary** (`normalize_extraction`, new guard **B13**):
- An interaction value outside the vocabulary becomes `None`.
- A *future* `event_date` is a plan, not an interaction. Clear the column and
  keep the fact, which the existing loop path already handles.
- A missing date becomes the note's day in the tenant timezone. This is
  computed, not asked of the model (invariant 11).

One funnel, so every extractor and every write path gets it.

**Supersession helper.** `split_fact` (engine.py ~1660) copies fact columns
by name, so a new column is silently dropped on every split. Extract its
copy-and-supersede body into one `Engine._supersede_copy(old, **changes)`.
- `split_fact` uses it with `entity_id=new_pid`.
- Phase 2.3's `reschedule_fact` uses it with new date/time.

Two callers make the extraction justified, and it removes the column-list
drift for good.

### 1.2 Reading it: last touch everywhere

- `Engine.last_touch(entity_ids) -> {id: (date, channel)}`: one grouped query
  over `fact_touch` unioned with `fact_participant`, never one query per
  person. Pin it with an `EXPLAIN QUERY PLAN` test, like
  `test_per_mention_lookups_are_index_searches`.
- The slice P-line gains `| l:met 12d ago`, the delta precomputed by
  `day_delta_phrase` (invariant 11). Synthesis then answers "when did I last
  see Arjun?" with no prompt change and no arithmetic by the model.
- `describe_entity` can use last touch as the distinguishing hint for
  namesakes ("Arjun — met 3 days ago").

### 1.3 Logging a touch in one tap

- `POST /entities/{id}/touch {channel, date?}` creates a synthetic note
  `(logged: call with Arjun)` and calls the existing
  `ingest(extraction=Extraction(facts=[FactOut(..., interaction=channel)]))`.
  It uses the same write path, has provenance, and runs no ER (the id is
  already known).
- Bot: every briefing, nudge and person card carries `📞 ☕ 💬` chips
  (`t:<entity_id>:<channel>` callbacks, the same shape as `f:`/`g:`).

**Tests:**
- extraction contract round-trip;
- B13 cases (bad vocabulary, future date, missing date in a non-UTC tenant);
- `split_fact` preserves `interaction`;
- export → restore keeps it, and `_restore` refuses a bad value;
- `last_touch` is one indexed query;
- the P-line renders `l:`;
- a hearsay grammar note writes no interaction;
- the touch endpoint writes a note plus a fact with provenance.

---

## Phase 2 — The proactive layer (~1.5 weeks)

**Status: 2.1–2.4 done** (migration 7). Built as designed below, with these
deviations:
- **No `REBUILD_MIGRATIONS` list.** The `notification_log` rebuild is
  migration 7 itself. It declares `rebuilds=("notification_log",)`, so
  `db.migrate` runs it with foreign keys off and then runs
  `foreign_key_check`. That is the versioned-migration seam that replaced
  the state-detected lists.
- **`_lease` replaces `mark_notified` as the single ledger writer.** It
  inserts a lease, or re-leases a row that was claimed but not acked and
  is older than `LEASE_S`. `Engine.due_briefings` became `due_items`
  (`DueItem` carries `reason`, `entity_id`, `entity`, `lead`, `facts`).
- **One `fact_dated` index replaces the loop-only one:**
  `fact(tenant_id, recurrence, event_date) WHERE status='active' AND
  event_date IS NOT NULL`. It serves the dated digest, reminders and the
  read path's `facts_in_window`, all of which used to scan.
- **A reminder's window is `REMINDER_GRACE_S` (6 h), not `LEASE_S`.** A
  reminder that is up to 6 h late still fires once; after that it is
  stale rather than urgent. The ledger's `(fact, event_date)` key stops it
  firing twice.
- **The rhythm offer is shown on every live touch receipt for someone with
  no rhythm.** There is no `suggest` ledger row; a replayed touch never
  shows it. The offer's chips are 2w · 1m · 3m. `/every <name> off` (or the
  API's `every_days: null`) removes a rhythm. `/every` resolves the name
  through `GET /facts?person=`, which is `resolve_lookup`.
- **"⏰ next week" is "⏰ not this week".** It snoozes the person's nudges
  for 7 days with a delivered `snooze` ledger row; the graph is untouched.
  `touch_every_since` (the day the rhythm was set) is the clock for
  someone never touched.
- **A nudge already delivered today counts toward the re-nudge gap.** So a
  person pushed this morning never takes a second slot, and the daily cap
  is the cap minus today's delivered nudges.
- **Quiet hours are `briefing.quiet_start`/`quiet_end`** (default 22–07;
  equal values mean none). They are validated at load into an
  `engine.PushPolicy`. A reminder ignores them, because the user chose
  that minute.
- **B5 also licenses bare weekdays** ("remind me friday at 5pm" used to lose
  its date) and ladder dates. A future `event_time` with no clock word in
  the transcript is dropped (`_license_future_times`).
- **2.5, 2.6 and the opener are done** (no migration needed):
  - **Rhythm offers.** Candidates come from interactions in the last 14 days,
    read on `fact_dated`, because every touch is dated. History is read
    through the shared `_touch_rows` reader. The answer is "no thanks" (the
    existing `e:<id>:0` callback). At most one offer a day.
  - **Follow-ups.** One "ask how it went?" a day per person, capped at 3 a
    day, for an event dated 1–3 days ago. Skipped when a touch was logged on
    or after the event day.
  - **The opener.** `answer.Opener`, built by `config.build_opener` and off
    unless `briefing.opener` is set. It is called after the claim, outside the
    lock, for overdue and follow-up pushes. A failure only drops the line.
    This replaces the plan's `prepare`/`complete` split: the claim already
    is the prepare step.

### 2.1 Delivery ledger: generalize `notification_log` and fix lost pushes

**Problems today:**
- `notification_log.fact_id` is `NOT NULL`, so a nudge about a *person* (no
  fact) cannot be logged.
- Dedup is per fact per day, so a 17:00 reminder for a loop already pushed in
  the 08:00 digest would be silently suppressed.
- The known roadmap gap: a push that fails after a successful claim is lost.
  For timed reminders, that is a broken promise.

**Schema:** a one-off table rebuild. SQLite cannot relax `NOT NULL` with
`ALTER`. The table is dedup state, not graph history, and is not exported, so
a rebuild loses nothing.
```sql
notification_log(id, tenant_id, reason TEXT NOT NULL,   -- date|reminder|overdue|followup|meeting
                 fact_id INTEGER NULL, entity_id INTEGER NULL,
                 sent_date TEXT NOT NULL, created_at REAL NOT NULL,
                 delivered_at REAL NULL)
-- NULLs are DISTINCT in a SQLite UNIQUE: key on expressions, or nothing dedups
CREATE UNIQUE INDEX notification_once ON notification_log(
  tenant_id, reason, coalesce(fact_id, 0), coalesce(entity_id, 0), sent_date);
```
- Add a `REBUILD_MIGRATIONS` list beside `MIGRATIONS`/`DROP_MIGRATIONS`. It
  detects the old shape via `PRAGMA table_info` notnull, then copies,
  drops and renames in one transaction. Old rows become `reason='date'` with
  `delivered_at = created_at`.
- **Claim becomes a lease.** `POST /due-briefings/claim` returns ledger ids,
  and the bot calls `POST /notifications/ack {ids}` after a successful send.
  A claimed-but-unacked row older than `LEASE_S` (10 min) is claimable again.
- `mark_notified` stays the single writer, extended with `reason`/`entity_id`.

### 2.2 Due items: one pipeline, several triggers

Refactor `due_briefings` (OCP: new reasons arrive as new trigger functions,
not new endpoints):
```python
@dataclass
class DueItem:
    reason: str                 # date | reminder | overdue | followup | meeting
    entity_id: int
    lead: str                   # precomputed headline ("47 days since you met Arjun")
    facts: list[dict]           # ≤3 (invariant 4)
    fact_id: int | None = None  # ledger subject when the item is about one fact
```
- `Engine.due_items(now)` concatenates `_due_dated` (today's logic,
  unchanged), `_due_reminders`, `_due_overdue` and `_due_followups`.
- Per-reason daily caps: at most 3 overdue and 3 follow-up items per day.
  Same spirit as invariant 4: a push is glanceable or it is noise.
- `GET /due-briefings` stays the side-effect-free peek, and claim stays the
  pusher's call. The response gains `reason`, an additive change.
- **The server decides timing, not the bot.** `date`/`overdue`/`followup`
  items are claimable only once the tenant-local hour is ≥ `briefing.hour`;
  `reminder`/`meeting` items are claimable at their minute. That closes the
  roadmap note "the poller pushes on its cadence rather than at the tenant's
  hour" without giving the bot a timezone.
- Bot poll interval drops from 3600 s to 60 s (config default). Each claim is
  one indexed query per allowed user, milliseconds under the lock.
- **Quiet hours** (config, default 22:00–07:00): only items with an explicit
  `event_time` push inside them.

### 2.3 Timed reminders: open loops at the minute

"Remind me Friday at 5pm to call Arjun" already extracts as an open loop with
`event_date` + `event_time` (prompt: *open_loops: things to ask/do later*).
What is missing is delivery and snoozing.
- `_due_reminders`: active loops whose local `event_date event_time` falls in
  `(now - LEASE_S, now]`. Add a partial index
  `fact(tenant_id, event_date) WHERE is_loop=1 AND status='active'`.
- Buttons on the push:
  - ✅ Done uses the existing `/done`, i.e. `resolve_loop`.
  - ⏰ 1h and ⏰ Tomorrow call `Engine.reschedule_fact(fact_id, date, time)`,
    which is `_supersede_copy` with new date/time. It is append-only: the old
    loop flips stale and the new one records `supersedes_fact_id`.
- "In 2 hours" / "in 30 minutes": the model must not add hours either
  (invariant 11). Extend `date_anchors` with a short time ladder, e.g.
  `now 14:05 · +30m 14:35 · +1h 15:05 · +2h 16:05 · tonight 20:00`. That is
  about 30 prompt tokens. B5's licensing map gains the same phrases so an
  unlicensed future time is stripped like an unlicensed future date.

### 2.4 Keep-in-touch cadence and drift nudges

- **Schema:** `MIGRATIONS` adds `entity.touch_every_days INTEGER NULL`, plus a
  partial index `entity(tenant_id) WHERE touch_every_days IS NOT NULL`.
- **Opt-in only. Never nag imported contacts.** A cadence exists only when
  the user sets one:
  - after a logged touch, one chip row offers `Keep in touch every: 2w · 1m ·
    3m · no` (shown once per person, recorded in the ledger as reason
    `suggest`);
  - `/every <name> <2w|1m|90d>`, resolving the name through `resolve_lookup`
    with the same ambiguity chips as `/facts`;
  - `PUT /entities/{id}/cadence`.
- `_due_overdue`:
  - `days_since = today − last_touch`, falling back to the day the cadence was
    set, never to `entity.created_at` (that would nag the whole import);
  - overdue when `days_since ≥ cadence`;
  - ranked by `days_since / cadence × importance`;
  - capped at 3 per day;
  - not re-nudged for `max(3, cadence/4)` days, read from the ledger.
- **The push is a briefing.** The lead line is "☕ 47 days since you met Arjun
  (you aim for monthly)". The body is `briefing_by_id`'s top 3, which double
  as conversation starters. A drift nudge with a reason to call is the
  product. Buttons: `📞 ☕ 💬` (logs the touch and resets the clock) and
  `⏰ next week` (a ledger row; nothing touches the graph).
- **Optional "suggested opener"** (Pro): one LLM call phrases a one-line
  opener from the three facts already in the push, under the synthesis
  grounding rule (no invented facts). Cost is about 300 tokens per nudge and
  at most 3 nudges per user per day. Run it at claim time outside the lock,
  in the `prepare`/`complete` split synthesis already uses. Off by default.

### 2.5 Rhythm-suggested cadence (deterministic "intelligence")

- After 3 or more interactions with someone, compute the median gap and offer
  once: "You talk to Meera about every 3 weeks — nudge me if it's been 5?"
  The suggested cadence is 1.5 × the median, rounded to a preset.
- It is pure arithmetic over interaction facts (`fact.interaction`), with no model involved. It lands
  as a `suggest` due item and is never re-asked (ledger).

### 2.6 Post-event follow-ups

- **Today:** `due_briefings` looks only forward (`0 ≤ delta ≤ within_days`),
  although the briefing scorer's `date_prox` is already symmetric.
- `_due_followups`: active non-loop `hea`/`evt`/`fam` facts whose one-shot
  `event_date` was 1–3 days ago, with no interaction logged with that person
  since.
- Lead: "Sahal's knee surgery was 2 days ago — ask how it went?" It is a
  template over the fact text plus a precomputed `day_delta_phrase`, so no
  model is needed.

This is the playbook's "ask about the surgery" moment, made proactive.

**Phase 2 tests:**
- the rebuild migration on a fixture DB with old-shape rows;
- the unique index really dedups NULL subjects;
- lease expiry re-claims and ack stops it;
- morning items are withheld before `briefing.hour` in a non-UTC tenant;
- quiet hours;
- a reminder fires in its minute window only;
- snooze supersedes, keeps history and reschedules;
- an overdue item needs an opt-in cadence, and imported contacts never
  appear;
- the re-nudge suppression window;
- caps per reason;
- a rhythm suggestion after 3 touches, asked once;
- a follow-up suppressed by a later touch;
- relative-time assertions follow the time-bomb rule in Testing conventions.

---

## Phase 3 — A screen: Telegram Mini App (~1–1.5 weeks)

**Status: done** (no migration). Built as designed below, with these
deviations:
- **One credential seam**, not a second check: every tenant route now takes a
  verified caller (`_caller`), which accepts either the bot's credential or
  `tma <initData>`, never both. A forged or stale page is refused before the
  lock and provisions nobody. The server needs `telegram.bot_token` to verify.
- **No `GET /entities/{id}` aggregate.** The existing person card
  (`/facts?entity_id=`) was extended instead: keyset paging (`limit`,
  `before`, `next_before`) plus `Engine.card` (rhythm in force, top-3
  briefing, contacts, gifts). Connections come from the existing
  `/graph?entity_id=`; the page calls both at once.
- **`view=` instead of `sort=`**: `recent` and `overdue` are bounded lists
  (people touched this year; people past their rhythm), not reorderings of
  the whole book, so they stay cheap at 10k people.
- **Search is per token**, on `alias_token(tenant_id, token)`, not a prefix of
  the whole alias: "keer" finds "Ma Clg Keerthana", which a whole-name prefix
  never would.
- **A real scale bug this found:** six readers spelled "facts this person
  holds" as `entity_id=? OR EXISTS(...)`, which walked every active fact of
  the tenant. They now share `Engine.facts_held` (two index searches).
- **A real push bug the screen showed:** a call logged today appeared in the
  dated digest as "coming up". `_due_dated` now skips interactions.
- **Three files** (`index.html`, `app.js`, `app.css`), not one, so the CSP can
  forbid inline script. The page is served same-origin, so no CORS is needed
  at all.
- **Review** lists `GET /references` (new, read-only) and answers through the
  existing select endpoint. The deferred `needs_review` table stays deferred.

**Why a Mini App, not a web dashboard or the native app first:**
- Same identity: a Mini App user's Telegram `user.id` is the `telegram:<id>`
  identity the bot already uses (invariant 15), so there is no new login
  system and the two surfaces open one graph.
- It opens inside the wedge channel (playbook: Telegram is the wedge), on
  phone and desktop, with zero install.
- The Kotlin app (roadmap v2) later consumes the same HTTP API, so nothing is
  thrown away.

**Auth** (`server.py`): `_require_tenant` accepts exactly two credentials.
- **Internal:** `X-Internal-Token` + `X-User-Id`, the bot, as today. Since
  Phase 0 the token is mandatory and compared in constant time.
- **Mini App:** `Authorization: tma <initData>`, verified with stdlib
  `hmac`/`hashlib`:
  - `secret = HMAC_SHA256("WebAppData", bot_token)`;
  - `hash = HMAC_SHA256(secret, sorted data_check_string)`;
  - `auth_date` no older than 24 h;
  - then `Identity("telegram", user.id)` → `ensure_tenant`.

  Only someone holding the bot token can mint a valid `initData`, and the bot
  token never leaves the server.
- **Never both, never mixed.** An `initData` caller gets tenant routes only.
  Bot-only routes (`/v1/tenants/push-roster`) and admin routes stay behind the
  internal token. `X-User-Id` is ignored on the Mini App path, so a tenant
  cannot claim another id.
- **Browser hygiene:**
  - names and facts are user-typed, so render them with `textContent`, never
    `innerHTML`;
  - add a Content-Security-Policy header;
  - CORS limited to the Mini App's own origin;
  - never log `initData` (it is a 24-hour bearer credential).
- **Development without Telegram:** with `allow_unauthenticated` (loopback
  only), the page may pass `?user=<id>` instead of `initData`. With
  Telegram: a tunnel (Tailscale Funnel ends TLS on your machine;
  Cloudflare/ngrok end it at their edge) plus a token.

**API additions** (reads first; every action reuses an existing endpoint):
- `GET /entities?q=` searches by name prefix on `alias_tenant_lname` (a
  `lower(name) >= ? AND < ?` range, index-backed). It also gains `sort=` values
  `recent_touch` and `overdue`.
- `GET /entities/{id}` is the person page in one round trip:
  - `describe_entity`, last touch, cadence;
  - top-3 briefing;
  - 1-hop edges via `edges_within`;
  - contacts, gifts;
  - the first timeline page.
- `GET /entities/{id}/timeline?before=<fact_id>` uses keyset pagination
  (never `OFFSET` on a 100k-fact tenant).

**Views:**
- **Today:** due items with their buttons.
- **People:** search, sort by last touch or overdue, filter by circle.
- **Person:** briefing, timeline, connections, contacts, gifts; actions
  `/done`, `/forget`, `/alias`, `/split`, cadence, touch.
- **Review:** parked references (`pending_reference`) answered with the same
  `select` endpoint as the chips.

**Implementation:**
- `relation_os/webapp/index.html` is one vanilla-JS file served by
  Starlette's `StaticFiles`, which ships with FastAPI. No build step, no new
  dependency (invariant 8).
- The bot sets it as the chat menu button (`setChatMenuButton`, type
  `web_app`).

**Deferred inside this phase:** persisting `import_contacts`' `needs_review`
so it appears in Review. Today the bot shows it once. That needs a table,
so do it only once the Review view exists and users ask.

**Tests:**
- initData verification: valid, tampered, expired, missing;
- the two credential paths are mutually exclusive;
- a public bind with an empty token is refused;
- the search prefix range is index-backed (`EXPLAIN` pin);
- keyset paging is stable under inserts;
- the person-page aggregate is tenant-isolated.

---

## Phase 4 — Circles and imports (~1 week)

**Status: done** (migration 8, the `edge_target` index). Built as designed
below, with these deviations:
- **A tag is an engine-authored note**, not a bare `ingest(extraction=)`:
  `/tag` writes the note `(tagged: A, B = circle)` through the ordinary note
  path, and `extract.synthetic_extraction` turns it back into the extraction
  deterministically. A namesake in a tag parks exactly like a note's, and the
  answer re-derives the extraction with no model call; the note is the
  provenance of the edges, and the tag is idempotent and revisable like any
  note.
- **Circle members need a reverse edge read** (`member_of` edges INTO the
  group), which every existing edge index keyed on `entity_a` could only answer
  with a scan; hence migration 8. A member who joined later is counted from
  the join day, so they are not overdue the day they are tagged.
- **The meeting push is any timed one-shot fact**, not only imported ones: a
  dictated "review with Arjun at 5pm" is briefed too. It is user-timed like a
  reminder (sent at its minute, whatever the digest hour), once per meeting.
- **Calendar window:** the past year and the next 90 days. Past meetings are
  interactions (`video` when the event names a Zoom/Meet/Teams link, else
  `met`); future ones keep their date and are no touch until they happen.
  Weekly and other non-yearly recurring events are skipped and counted (a
  standup is not a relationship); a yearly one is kept as a birthday-style
  fact. Cancelled events, declined attendees and rooms are dropped. The owner
  is read from `X-WR-CALNAME` when it is an email, plus the ORGANIZER.
- **A real bug this found:** a date the engine parsed itself was being put
  through B5 date licensing against a synthetic transcript, so every future
  meeting lost its date, B13 re-stamped it as today, and a re-import duplicated
  it. Extractions the engine builds now skip licensing (`dates_licensed`); the
  model's output still never does.
- **WhatsApp refuses what it cannot read safely:** a group export (a second
  other sender), an unknown partner, and a file whose dates cannot settle the
  day/month order are refused, not guessed. A partner with namesakes answers
  `ambiguous` and writes nothing until the caller names the `entity_id` (the
  bot shows chips); an unknown partner is added as a contact.
- **Imports are one note per file** with pre-bound people, through the same
  `prepare_note(extraction=, bindings=)` → `defer_or_ingest` path as a touch,
  so they embed outside the lock, and a re-import writes nothing new.
- **No CLI commands** for the calendar or chat import; the server and the bot
  are the import surfaces.

### 4.1 Circles (tags) are groups

The `group` kind ("a NAMED circle") and the `member_of` relation already
exist.
- `/tag Arjun, Meera = college` calls
  `ingest(extraction=Extraction(entities=[group "college"], edges=[member_of…]))`.
  Same write path; ER resolves "college" against existing groups and asks
  when it is ambiguous.
- Filtering is `edges_within` over the group node, so no new query
  machinery.
- **Circle cadence:** a group may carry `touch_every_days`. A member's
  effective cadence is `min(own, its circles')`, so "college friends every 2
  months" is one setting.

### 4.2 Calendar: pre-meeting briefings (the playbook's sales/BD promise)

- **This repo:** `.ics` import is a pure parser in `importer.py`, beside
  CSV/vCard, routed by the bot's attachment switch.
  - Each `VEVENT` becomes a dated `evt` fact with `event_time` and attendees
    as participants.
  - Attendees resolve by email first, through the same identifier index
    `import_contacts` builds (an email is a hard identifier), then by name
    with batch ER.
  - `_due_meetings` pushes a briefing 30 minutes before `event_time`, on the
    reminder machinery from 2.3.
- **Ongoing sync belongs on the device.** The Kotlin app reads
  `CalendarContract` locally. Server-side polling of a calendar URL would be
  new network egress, which invariant 5 does not permit. Amend the invariant
  explicitly or don't do it. Recommendation: device-side only.

### 4.3 WhatsApp chat export → interaction history

- A pure parser for WhatsApp's exported `.txt`. **Dates only, never message
  content**, which is a privacy promise you can market.
- It writes one `message` interaction fact per (person, day) for the last 12
  months, so the "last talked" and rhythm features work on day one instead
  of after months of logging.
- The chat partner is resolved by phone number (the identifier index) or by
  name. Group chats are skipped.

---

## Phase 5 — Hardening for "intelligent" claims (~1 week, can interleave)

- **5.1 LLM eval harness.** Today the system around the model is tested, not
  the model. The fix has two parts:
  - Recorded-output cassettes in `tests/fixtures/llm/`: a real model's raw
    JSON per transcript, replayed by mocking `LLMExtractor._call` (the
    mocking CLAUDE.md allows). This pins the boundary and ingest on real
    model output.
  - A live `python -m relation_os.eval` (not in pytest) scores
    entities/facts/interactions/loops precision and recall on a transcript
    set. Run it on every `PROMPT` or model change. It is the evidence behind
    "it never invents".
- **5.2 `er_log` growth.** A labelled 4k-row contact import writes 1.27M rows
  (O(N·block)). Options:
  - log the leader, the rivals, and candidates within k·`MARGIN_BITS` of the
    leader;
  - or keep logging everything for interactive notes and only top-k for
    batch imports.

  Either one amends invariant 7, so it is a product decision; the training
  value of a 0-bit label-only candidate is near zero.
- **5.3 Semantic embedding cost.** Make `GeminiEmbedder.embed_batch` use
  `batchEmbedContents` (up to 100 texts per request) instead of one request
  per text. It matters for contact and ICS imports.
- **5.4 Plan limits** (only if you ship the playbook's Mode A freemium). Add
  `tenant.plan` and a people limit. Entity creation currently has several
  call sites that call `er.create_entity` directly, so first funnel them
  through one `Engine._create_entity`, then check the limit there, once.
  Bolting a check onto each caller is the patch CLAUDE.md rejects.

---

## Deliberately not building

- **Server-side email/calendar/LinkedIn sync, scraping:** invariant 5 and
  privacy. Device-side reads in the Kotlin app instead.
- **Auto-sent messages:** the app suggests, the user sends. One wrong
  auto-message costs more trust than the feature earns.
- **Free-text cadence intent** ("keep in touch with Arjun monthly" as a new
  intent kind): chips and `/every` cover it with zero LLM cost. Revisit only
  if users type it anyway.
- **Per-tenant custom categories:** unchanged from implementation-plan.md 4.2.

---

## Conventions every item follows

- **One write path:** every new write goes through
  `ingest(extraction=...)` or `_supersede_copy`, never fresh SQL beside them.
- **Single homes for vocabularies:** `INTERACTIONS` lives with `CATEGORIES`.
- **Invariant 11 everywhere:** every distance a user or model sees ("47
  days", "in 2h") is precomputed by `day_delta_phrase`/`age_phrase`.
- **No network under the lock:** the opener LLM call and import parsing and
  embedding sit outside it (`test_lock_hygiene.py` gets a case per new path).
- **Every per-person read is an index SEARCH,** pinned with `EXPLAIN QUERY
  PLAN`.
- **CLAUDE.md is updated in the same change.** That covers the db row
  (rebuild migrations, new columns, indexes), the engine row (`due_items`,
  `last_touch`, `_supersede_copy`), invariant 4's caps per reason, the
  server/bot rows, and the **Roadmap**, which this plan moves.

---

## Sequencing summary

| Order | Item | Effort | Depends on | Marketable claim it unlocks |
|---|---|---|---|---|
| 0 | 0.1 fail-closed API + open-signup pushes | done | — | (hosted at all) |
| 0 | 0.2 proxy/TLS, backups, caps, privacy page | 3–4 days | — | "Private, backed up, yours to export or erase" |
| 1 | 1.1–1.3 interactions + last touch + one-tap log | 3–4 days | — | "Knows when you last talked" |
| 2 | 2.1 ledger rebuild + delivery ack | 1–2 days | — | (reliability) |
| 3 | 2.2 due-item pipeline + server-side timing | 2 days | 2.1 | "Briefs you every morning, at *your* 8am" |
| 4 | 2.3 timed reminders + snooze | 2 days | 2.2 | "Reminds you at the minute" |
| 5 | 2.4 cadence + drift nudges | 2–3 days | 1, 2.2 | "Tells you before a friendship drifts — and what to say" |
| 6 | 2.6 post-event follow-ups | 1 day | 2.2 | "Reminds you to ask how the surgery went" |
| 7 | 2.5 rhythm-suggested cadence | 1 day | 2.4 | "Learns your rhythm with each person" |
| 8 | 3 Telegram Mini App | 1–1.5 weeks | 1, 2.2 | "Your people, at a glance" |
| 9 | 4.1 circles | 1 day | — | "College friends, every 2 months" |
| 10 | 5.1 LLM eval harness | 2–3 days | — | "It never invents" (with evidence) |
| 11 | 4.2 ICS import + pre-meeting briefs | 3 days | 2.3 | "Walk into every meeting pre-briefed" |
| 12 | 4.3 WhatsApp export → history | 2 days | 1 | "Day-one insight from your chats" |
| 13 | 5.2–5.4 | as needed | — | (scale, cost, monetization) |

Items 1–7, about two and a half weeks, turn relationOs from "remembers
everything" into "keeps your relationships alive". That is the line between a
smart notebook and a personal CRM.
