# CLAUDE.md — relationOs (voice-first personal CRM)

## What this is
relationOs (one SQLite file per deployment, self-hosted or hosted): user speaks facts about people they know
("met Arjun, daughter got into med school, surgery next month"), engine
extracts typed entities (person | org | place) into a relationship graph,
and proactively surfaces briefings (top-3 facts + open loops) before the
user meets that person again. The graph is traversable: "whom do I know
from Zoho" (org neighborhood) and "how do I connect with X" (BFS chain
from the reserved SELF node) are answered by deterministic traversal,
with the LLM only phrasing the result. This repo is the **core engine** — a reference implementation to be
ported to Kotlin (Android + Wear OS). The full design doc lives in
`relation_os-mvp-design.md` (§ numbers below refer to it).

## Commands
```bash
pip install -e ".[dev]"               # package + [server] extra + pytest/httpx
python -m pytest tests/ -q            # must stay green; run after every change
relation-os init-config               # ./config.yaml (mode 600) with a fresh internal_token
relation-os note "person: X; int: ..."     # ingest (grammar mode, tenant "cli")
relation-os ask "query"                    # hybrid retrieval
relation-os brief X                        # top-3 briefing
relation-os slice X                        # token-lean LLM context
relation-os confirm <dup_id> <target_id>   # merge gray-zone match
relation-os export [out.json]              # full tenant JSON backup
relation-os import-contacts contacts.csv       # CSV/vCard: ADDS people
relation-os import-graph dump.json --replace   # REPLACES the graph
relation-os calibrate                 # propose correction thresholds for the active embedder
relation-os migrate [--check]         # back up, then upgrade the schema (--check: exit 1 if pending)
relation-os backup [DEST]             # consistent online copy -> <db dir>/backups/
relation-os serve                     # HTTP API (owns the SQLite file); refuses to start without a token
relation-os bot                       # long-polling bot -> HTTP -> engine
# every command takes --config PATH; `python -m relation_os` == `relation-os`
docker compose build && docker compose up -d   # server + bot from one image (see README)
```

## Module map
| File | § | Role |
|---|---|---|
| `db.py` | 3 | Schema + **versioned migrations** + backup. The file records its schema version in `PRAGMA user_version`; `MIGRATIONS` is an append-only tuple of numbered `Migration(version, name, apply)` steps, `SCHEMA_VERSION` the last. `SCHEMA` is the frozen **v1 baseline** (migration 1 creates it; pinned by checksum in `tests/test_migrations.py`) — a schema change is a new step at the end, never an edit to `SCHEMA` or to a released step, so every file reaches one shape by one path (an adopted old file is pinned shape-identical to a fresh one). `migrate(con)` applies pending steps, each in ONE transaction with its version bump (`BEGIN IMMEDIATE`, re-reading the version under the write lock, so racing processes apply a step once; a failed step leaves the file at its previous version), statement by statement via `_statements` — `executescript` would commit first. A step that rebuilds a table (SQLite cannot alter a column away: create-copy-drop-rename) names it in `Migration.rebuilds`; `migrate` runs it with foreign keys OFF (a parent cannot be dropped otherwise, and the pragma is a no-op inside a transaction) and then requires `foreign_key_check` to find no row pointing into a rebuilt table, else `SchemaError` and rollback. Tests build an OLDER file with `tests.conftest.v1_database` (migration 1 + v1-era tenant rows) and seed it through `tests.conftest.V1Engine` (the current engine writes columns later migrations added — extend that double when a migration adds a written column), never by rewinding `user_version` on a current file — that claims a shape the file does not have. **Opening never migrates**: `connect()` creates a brand-new file at the latest version (nothing to lose), opens a current one with NO DDL (pinned by statement trace — the CLI used to run the schema script and column fixes against the live server's file on every open), and raises `SchemaError` for an older file unless `upgrade=True`, and for a NEWER one always (a downgrade must never touch a file it does not understand). `upgrade_file(path)` is THE upgrade path — `inspect` (read-only status), `backup` to `backups/<name>-<UTC>-pre-vN.db`, then `migrate`; the server runs it at startup (via `config.open_store(upgrade=True)`), `relation-os migrate` by hand. Connection settings (`foreign_keys`, WAL) live in `_open`, not the schema. `backup(src, dest)` uses SQLite's online backup API in one step under one read transaction — a consistent snapshot while the server writes, through what is still in the `-wal` (a `cp` of the main file can lack even the tables) — opens the source read-only at ANY version (it runs before a migration; a reader, never a second writer), and writes one private file (0600, rollback journal, `quick_check`ed, `.partial` until good, never overwriting). Migration 1 also **adopts pre-versioning files** (user_version 0): the state-detected fixes connect() used to run on every open are frozen there — `PREVERSION_ADD_COLUMNS` (ALTER when absent), `PREVERSION_DROP_COLUMNS` (DROP while present — index first; SQLite ≥3.35; `alias.phonetic_key`, a dead column that looked load-bearing), and the person→entity rename; nothing new is ever added to those lists. Single SQLite file with `tenant` table (`id`, `created_at`, `tz` — identity-free) + `tenant_identity` + `tenant_id` on every graph row: entity/alias/alias_token/fact/edge/note/contact/gift/media + FTS5 + fact_vec + er_log + notification_log + `conversation_turn` (Q/A working memory for synthesis follow-ups: session state, not graph — in `_WIPE_ORDER`, absent from `/export`; `+scope` = the resolved QueryScope JSON the answer was built from, what a follow-up inherits — NULL falls back to prose detection) + `meta` (embedder tag, alias_tokens tag). Per-mention reads must be index SEARCHes, never tenant scans (`alias(tenant_id, lower(name))` for the exact-name check, `fact(tenant_id, entity_id, status)` for an ER centroid — pinned by `test_per_mention_lookups_are_index_searches`): without ANALYZE the planner prefers a bare `tenant_id` index, so a query that filters tenant AND entity needs the composite. **Identity is provider-neutral (migration 2)**: a tenant is reached through `tenant_identity(provider, subject) → tenant_id` (PK = the pair, WITHOUT ROWID: one primary-key seek per request), OIDC's issuer+subject; `Identity(provider, subject)` is the value object (`provider` = lowercase `[a-z][a-z0-9_.-]{0,31}`, `subject` ≤`MAX_SUBJECT` printable chars, no surrounding space — one identity has one spelling), written `provider:subject` (`Identity.parse` splits on the FIRST colon, so a subject may contain colons). `ensure_tenant(con, identity)` takes an `Identity`, never a bare string (TypeError — a bare id is the namespace ambiguity this removed), and auto-provisions + seeds per-tenant SELF. The same subject under two providers is two tenants. Migration 2 kept every tenant id (so every graph row keeps its owner): the CLI's literal `cli` became `CLI_IDENTITY` (`cli:local`), every other tenant `telegram:<id>`. A tenant with several identities (web + Telegram) is one more row — the linking/verification flow is not built (no second client yet). `push_roster(con, provider)` = that provider's subjects. `tenant_identity` is account data, not graph: not in `_WIPE_ORDER` (`/clear` keeps who you are), not in `/export`; `delete_tenant(con, tid)` is `ensure_tenant`'s inverse (identities + tenant row; caller owns the transaction and has wiped the graph — `Engine.delete_account`). **Migration 3: `note.client_key`** — the Idempotency-Key of the request that wrote the note, `UNIQUE(tenant_id, client_key) WHERE client_key IS NOT NULL` (a partial index that also serves the lookup); NULL for unkeyed notes; not exported. **Migration 4: request records** — `note.client_fingerprint` (what the key was first used for; NULL on v3 notes, whose key alone then stands for the request), `note.client_receipt` (the stored answer of a keyed request whose outcome is not provenance: a correction), `note.revises_note_id` (this note is an edit of that one — exported and remapped on restore; a dangling or self link refuses the dump), `tenant.generation` (bumped by every wholesale rewrite — see `Engine.is_current`), and `fact`/`edge` `(tenant_id, source_note_id)` indexes (the receipt and a revision's retirement read rows by note; they used to scan the tenant). **Migration 5: gifts and contacts retire like edges** — `status` (`db.GIFT_STATUSES`/`CONTACT_STATUSES` = the edge vocabulary) plus `(tenant_id, entity_id, status)` and `(tenant_id, source_note_id)` indexes on both (the slice's C/G lines scanned the tenant's contacts). Every reader of a belief filters `status='active'` (slice C/G lines; the contact-import identifier index — a retired number identifies nobody); the note receipt, like its facts, lists what the note wrote. **Migration 6: `fact.interaction`** — the note-taker met/called/messaged this fact's people (`extract.INTERACTIONS`; no CHECK, a released step cannot follow a vocabulary — the boundary and restore enforce it); NULL on every older fact (nothing said those were interactions — never guessed from text); no index of its own (`last_touch` seeks the existing `fact_tenant_entity`/`fact_participant_entity`; a partial touch-only index was tried and the planner never chose it). **Migration 7: the proactive layer** (`rebuilds=("notification_log",)` — SQLite cannot relax NOT NULL): `notification_log` becomes ONE delivery ledger for every reason a push is made — `reason` (`date`|`reminder`|`overdue`|`snooze`), nullable `fact_id` (a nudge about a PERSON has no fact — the old NOT NULL made one unloggable), `entity_id`, `delivered_at` (NULL = claimed, not yet acknowledged: a lease); dedup is `notification_once` UNIQUE on `(tenant_id, reason, coalesce(fact_id,0), coalesce(entity_id,0), sent_date)` (NULLs are distinct in a UNIQUE); every old row became a delivered `date` push. Dedup state, not graph: not exported, in `_WIPE_ORDER`. `entity.touch_every_days`/`touch_every_since` = the user's keep-in-touch rhythm and the day it was set (partial index `entity_cadence`; exported, restored through range checks). `fact_dated(tenant_id, recurrence, event_date) WHERE status='active' AND event_date IS NOT NULL` serves every by-date read (dated briefing, reminders, `facts_in_window` — they used to scan the tenant's active facts). Pre-tenant DBs must be deleted (`db.reset_db`) — no silent reassignment. The entity table was `person` until the rename; `_rename_person_to_entity` runs (inside migration 1) BEFORE `SCHEMA`'s statements so a DB still holding the old table/column names (`person`, `person_id`, `person_a`/`person_b`, `candidate_person`) is upgraded in place — otherwise `CREATE TABLE IF NOT EXISTS entity(...)` would see no `entity` table and silently create an empty one, stranding existing rows under the old name. **`alias_token` is not backfilled**: it is written only by `er.add_alias`, so a DB predating it comes up with an empty index and resolves nobody. Same cutover rule as the tenant schema — `db.reset_db` + re-import, or restore an `/export` dump (`import_graph` rebuilds the index from the aliases); a numbered data migration is now the place a backfill would go |
| `intent.py` | — | `Intent` contract + `RuleIntentClassifier` (offline/tests) + `LLMIntentClassifier` (falls back to rules on bad output). Kinds: note/correction/question/photo/chitchat |
| `correct.py` | — | Supersession: `RuleCorrector` (cosine + structural conflict, offline) + `LLMCorrector` (grounds target ids in the slice, falls back to rules). Confident target → auto-supersede; gray zone → `pending_retractions` for the user. **Never silently retract** — deleting the wrong memory is worse than keeping both. Also the wrong-PERSON path (invariant 3 L3): `detect_reattribution` regexes + the prompt's `wrong_person` field short-circuit phase_c to `split_fact` with resolution-based fallthrough — see invariant 3. Intent-side, `RuleIntentClassifier._REATTR`/`_WASNT` make "that was another Sahal" a correction at all |
| `er.py` | 5 | Entity resolution: blocking (token-key equality OR any-token JW≥0.80, kind- and tenant-scoped) → bit evidence → match/confirm/new + `rivals`. Names are scored as **bags of tokens weighed by information content**, never as whole strings: a contact list is "label + name" (`Ma Clg Keerthana`, `Ins Meenu`) and only the corpus knows which is which — every user invents their own prefixes, so a hardcoded stopword list is not a fix. `tokens()` splits on Unicode categories, not `[a-z]` (a regex class yields ZERO tokens for Malayalam/CJK and collapses every non-Latin contact into one block) and dedupes (repeating a token is not independent evidence). Phonetics live **per token** in `token_key` (metaphone, falling back to the token itself) — it keys `alias_token.key` for blocking and carries `_agreement`'s `phon` level (Sreedhar/Sridhar are both `SRTHR` at JW 0.895, under any fuzz cutoff). There is no whole-name phonetic key and must not be one again: keying on the first token is what indexed all 20 `Ma Clg …` contacts under `M` and hid every name behind its label (`alias.phonetic_key`, dropped — see `db.DROP_MIGRATIONS`). **`Corpus` is everything `resolve` reads, loaded once per batch** (`Corpus.load(con, tenant, kind)`: one `alias_token` + one `alias` read → blocking index by key and token, each entity's aliases with their tokens, the `Evidence` counts, a per-mention-token JW≥`BLOCK_JW` memo, a lazy per-entity fact-centroid memo). `resolve(..., corpus=)` is the seam: a batch passes its snapshot (one per note per kind in `_analyze_references`, one per lookup, ONE for a whole contact import); a lone call loads its own. It used to re-read token stats, the whole token table, every candidate's aliases and every candidate's fact vectors from SQLite per mention — a 2k-row import was ~1M queries and 45s under the lock (now ~2.5s, decisions and er_log rows byte-identical, pinned by `test_corpus_*`). A batch that writes names between mentions writes through `Corpus.create_entity`/`add_alias` (they call the module writers — the one SQL path — then register), so row 400 sees row 10 as a fresh load would; the centroid memo makes a Corpus valid only while the batch writes no FACTS (ingest builds none). `Evidence` stays the value object (`add_name` = its incremental count); `Evidence.for_tenant` remains for stats-only readers (answer.py). `_agreement(jw=)` reads the memo, exact by construction: a fuzzy winner needs `FUZZ_JW` > `BLOCK_JW`. Residual, by design: er_log gains one row per candidate in the block (invariant 7), and a label shared by k contacts puts all k in every such row's block — O(N·block) rows for a label-heavy book |
| `engine.py` | 6,7 | `Engine(con, extractor, tenant_id)`. Ingest, RRF retrieval, briefing ranker, merge, loop resolution, graph traversal (`paths` BFS, `edges_within`) — every SQL is tenant-filtered. **`facts_in_window(start, end, entity_ids=)` is the WHEN-axis read** (`extract.find_window` resolves the phrase, this resolves the facts — RRF cannot answer a question whose only selector is a date range): three arms deduped and capped — one-shot `event_date` BETWEEN, yearly recurrence by OCCURRENCE (invariant 13 read-side, sharing `_event_epoch`'s Feb-29 fallback), and `created_at` ("told", tenant-tz day bounds) skipped for all-future windows. Returns (row, window_date) so the caller renders `day_delta_phrase` — `age_phrase`'s calendar twin ("in 3w"/"2mo ago", invariant 11: the model copies distances, never subtracts dates). `told_cap` (< cap) bounds the told arm alone: a journal saves more than it schedules, and told rows must never crowd dated ones out of the budget; `told_cap=0` skips it (the due pipeline reads dates only). **`_extract` funnels EVERY extractor through `extract.normalize_extraction`** (the one boundary — B1 demotes a top-level role phrase from `entities`, B5/B7/B11 clean dates/nicknames/markers) before analysis or ingest ever sees the extraction; a demoted role phrase stays reachable because `_extraction_references` also lists `ext.aliases` keys, and the ingest role loop (after the entity loop, before facts/edges) binds/materializes it via `_role_candidates`/`_materialize_role_endpoint` AND applies its declared alias ("Arjun's daughter is Nisha" renames the anonymous holder in place). **Mention resolution is one phase, before any write**: `_analyze_references` walks every mention the extraction names (`_extraction_references`) and per mention `_resolve_mention` returns bind / ask / new — role phrase → `_role_candidates`, else exact aliases ∪ ER rivals (invariant 3). The first `ask` parks the note (`_park`) and stops; everything else is bound, so `ingest` never re-scores a settled name. An `is_new` mention forces the ask when anyone plausibly matches; after the loop, `_functional_conflict` checks freshly-bound mentions' one-value edges against the graph (invariant 3's L1/L2 layers — `suspected_new`/`conflict` ride `PendingReference` in memory only, the select flow re-analyzes so no schema). `merge_entity` refuses `dup_id == target_id` (its move-then-delete would erase the entity's aliases/contacts/edges and the row itself); `split_fact` = merge's inverse (L3 recovery); `add_alias_explicit` = declared nicknames (L4). **`resolve_lookup(name, note_vec=)` is the READ-path twin**: same slate as `_resolve_mention` (so a listing and an ingest never disagree about who is a candidate), but it never `_park`s — parking holds a note's unwritten content, and a lookup has none, so an ignored "which Arjun?" must cost the graph nothing rather than breeding a `pending_reference` row per idle listing. Consumed by `GET /facts?person=`. **A bare third-person pronoun** ("she works at X") is a reference, not a name (`is_pronoun_mention`): `_resolve_pronoun` binds it to the recent person — persons this note names (`pid_of`+`bindings`), else `_last_note_people` (the most recent prior note's persons, subjects AND participants). One antecedent binds; ≥2 at that recency level park (`pronoun=True`, `allow_new` always False — "she" can never create); none DROPs. Gender is never inferred (a recency miss self-heals via reattribution). `_bind_and_strip_pronouns` runs in `ingest` AFTER the entity loop (so a person the note just introduced is available) and is the guarantee that **no write path — /notes, /correct, CLI — ever mints an entity called "she"**: anything unresolved is stripped from facts/edges/contacts/gifts. This fixes the pronoun-correction hole ("actually she works at Voicestack" now lands on the recent person, not a junk node). One `er.Corpus` snapshot per kind per note: token frequencies must not shift between two mentions of the same note, and re-deriving them per mention rescans every alias for nothing. `ingest(auto_confirm=False)` + `PendingConfirm` remain the ENGINE-level "write now, reconcile later" policy (the CLI's `note`); the server path never uses it — it resolves first. **`note_writeset(note_id, applied_aliases)`** is the save-receipt read: facts/gifts/edges/contacts by `source_note_id` (invariant 2 provenance), plus the declared aliases ingest reports through the `applied_aliases` out-collector — the one write with no `source_note_id` (the alias table predates it), so the writer reports them rather than anyone re-deriving; an alias equal to the entity's own name is a role-placeholder promotion, not a nickname, and is dropped (no "Nisha also means Nisha"). `export` / `prepare_contacts`+`import_contacts` (adds; `prepare_contacts` → `PreparedContacts` embeds every distinct name with NO DB access, so the server does it outside the lock — without `prepared=` it runs inline, the offline default; one `er.Corpus` for the whole file, new names written through it; batch ER puts identifiers before name math — a phone/email is a hard identifier: shared + similar name merges the SIM/Google dup, disjoint numbers on both sides veto the review line so prefix-alike names like "Ma Cls …" fire nothing, shared number under an unlike name asks; a single EXACT-name holder merges only when identifiers do not contradict it — two "Arjun Rao" cards with disjoint numbers are created as two people and listed in `needs_review`, never folded: the shortcut once skipped the veto and silently merged ~20% of a 2k-row labelled contact book. Identifier checks read in-memory indexes (`ident_index` + its inverse `idents_of`) built by ONE contact scan and kept current as rows are written — never a query per row) / `prepare_import`+`import_graph` (replaces: wipe + id remap + FTS rebuild, one transaction; a dump is input like any other, so `_restore` coerces or refuses every field a reader depends on: dates through `normalize_event` (invariant 11), `interaction` refused outside `INTERACTIONS` then put through `normalize_interaction` (B13, the boundary's own rule: a loop or future date is no touch, an undated one its saved day), `category`/`status` against `extract.CATEGORIES`/`db.FACT_STATUSES`/`db.EDGE_STATUSES` (the vocabularies' single homes), every `created_at` through `_stamp` (must be renderable by `fromtimestamp` — a string used to crash every later slice), a second `self` entity refused; each refusal is a `ValueError` that rolls the restore back, never an invisible row, a raw IntegrityError, or a time bomb for the readers) / `clear` (wipe + re-seed SELF) / `delete_account` (wipe + `db.delete_tenant`: the right to be forgotten — graph, tenant, tz, identities, photo files; the next request from that identity provisions a fresh tenant). **All three go through `_rewrite_tenant(then)`** — the ONE wholesale-rewrite path: deferred FKs, `_wipe_tenant`, `then` (re-seed SELF / `_restore` / `delete_tenant`), FTS rebuild, commit, THEN `_sweep_media` (files after rows: a crash in between leaves an unreferenced file for the next sweep, never a row whose photo vanished). Deferred FKs make erasure fail-safe: a tenant-scoped table missing from `_WIPE_ORDER` fails `delete_account`'s COMMIT (rolled back) instead of orphaning rows. `removed` reports `files` too. `Engine(media=)` takes the `media.MediaStore` (None = rows only: tests, in-memory). **Idempotent writes**: a keyed request is a `ClientRequest(key, fingerprint)` (`ClientRequest.of(key, *parts)` validates the key via `check_client_key` and hashes the parts length-prefixed — the server passes route + payload, the audio bytes for a voice note). `_new_note(transcript, ts, request, revises_note_id)` is the one note INSERT; `defer_or_ingest(request=)` first calls `replay_note(request)` — an index search on `note_client_key` (`note_for_key`) — and a key reused for a DIFFERENT request raises `IdempotencyConflict` (the server's 422: replaying the first answer silently dropped an edited message); when an earlier request already wrote the note, writes nothing and returns that note's result rebuilt from provenance (`replayed: True`, `transcript`; a still-pending question replays with the SAME reference id and candidates, allow_new by the role/pronoun rule; not recoverable: declared aliases and the ask's render-only `suspected_new`/`conflict`). Checked again under the write lock, so a retry that raced the original (both extracted outside the lock) still writes once; the UNIQUE index is the backstop. A correction stamps its request on its note through `phase_c(text, plan, request)` and the server stores its answer with `record_receipt` — a replay of a receipt-bearing note returns `receipt` verbatim (which facts it retracted, what it asked, decided then). **Edits revise**: `defer_or_ingest(revises=<key of the edited request>)` records `revises_note_id` and `_retire_revised` retires every row the revised note — and every earlier edit of it, a recursive walk of `note_revises` — still holds active: facts flip stale, edges flip stale with `retracted_note_id` = the edit, an open question closes (`pending_reference.status='completed'` = closed: ingested or revised away). It runs BEFORE the edit is analyzed (the old wording must not trigger a functional-conflict ask against its own replacement, nor be a pronoun's antecedent) and inside the edit's transaction; a relationship the edit repeats revives by ingest's status flip. Gifts and contacts retire with them (migration 5); a contact the edit restates is revived by `_write_contact` — the one contact write of ingest and contact import (INSERT OR IGNORE, then a stale copy flips active: the edge rule). `merge_entity` revives the target's retired copy of a channel the dup holds live before dropping the dup's colliding row; `split_fact` retires-and-recreates gifts and contacts like edges. **`_supersede_copy(old_row, remap=, **changes)` is THE fact re-file** (split now, a reschedule later): copy every column of the `SELECT *` row itself — never a hand-kept column list, which silently dropped each column a migration added — apply `changes`, record `supersedes_fact_id`, copy the vector by blob, copy participants through `remap`, flip the original stale. **Interactions** (fact.interaction): `last_touch(entity_ids)` → `{id: (date, channel)}`, the latest live interaction each entity took part in as subject OR participant ("dinner with Arjun and Meera" touches both), one UNION query per 400 ids (subject arm kept for a restored dump missing its subject participant row), index seeks only (pinned by plan); ties on a date go to the later fact. **A one-tap touch is a note**: `touch_subject(id)` (under the lock: the name; never SELF) → `prepare_touch(id, name, channel, date)` (NO DB: validates the channel and a past date — ValueError — builds a synthetic transcript `(logged: called Arjun)` + the interaction `FactOut`, and calls `prepare_note(extraction=, bindings=)`, so the built extraction still passes `normalize_extraction` and embeds outside the lock) → `defer_or_ingest`. `PreparedNote.bindings` = mentions the caller already resolved to ids: analysis starts from them (no ER, no namesake question), and `defer_or_ingest` re-checks each id under the lock before writing (a merge that landed in between is a ValueError, nothing written). `_insert_fact` is ingest's fact row (the seam `tests.conftest.V1Engine` overrides for pre-v6 files). A `revises` key naming no note of THIS tenant revises nothing. **Proactive pushes are ONE pipeline with several triggers** (OCP: a new reason is a new `_due_*` arm, never a new endpoint or scheduler): `due_items(within_days, now)` = the side-effect-free peek (no ledger, no clock gates) over `_due_dated` (`facts_in_window(today, today+N, told_cap=0)`), `_due_reminders` (active loops whose `event_time` came within `REMINDER_GRACE_S`(6h) in the tenant clock — later is stale, not urgent) `_due_followups` ("Sahal — knee surgery, 2d ago · ask how it went?": a one-shot `hea`/`evt`/`fam` non-loop, non-touch fact about a person dated `FOLLOWUP_DAYS` (1–3) ago, once ever, skipped once a touch was logged on/after its day; ≤`FOLLOWUP_CAP`(3)/day), `_due_suggest` (a rhythm OFFER from the user's own history: a person touched in the last `SUGGEST_RECENT_DAYS`(14) with no rhythm and ≥`SUGGEST_MIN_TOUCHES`(3) distinct days of contact gets `suggest_cadence` = 1.5 × the median gap snapped by ratio to `CADENCE_PRESETS` — arithmetic, no model; once ever, ≤`SUGGEST_CAP`(1)/day, best-evidenced first; candidates come from recent touches on `fact_dated` — every touch is dated — so the cost is two weeks of contacts, never the graph) and `_due_overdue` (people past the rhythm the USER set: days since `last_touch`, else since `touch_every_since`; ranked days/cadence × importance; at most `OVERDUE_CAP`(3)/day — invariant 4's glanceability; not re-nudged within max(3, cadence/4) days of a DELIVERED nudge, nor while snoozed; body = `briefing_by_id` top 3 — a nudge with a reason to call). Each yields a `DueItem(reason, entity_id, entity, lead, facts, every_days)` (`every_days` = the rhythm a suggestion offers). Interactions are read by ONE reader, `_touch_rows` (last_touch takes the latest, a suggestion the gaps). `claim_due(policy, within_days, now)` is what the pusher calls: **the server decides timing** in the tenant's clock (`PushPolicy(hour, quiet_start, quiet_end)` from config — digests (date, overdue) only once the local hour reaches `hour` and outside quiet hours; a reminder at its minute regardless, the user chose that time), leases each item in the ledger via `_lease` (THE one ledger writer: INSERT OR IGNORE, or re-lease an unacknowledged row older than `LEASE_S`(600)) and returns `ledger_ids`; the client acks delivered ones (`ack_notifications`, tenant-scoped, ≤500) — a push that failed after its claim comes back after the lease instead of being lost for the day. Dedup grain is `_LEASE_GRAIN` (fact or person per reason) with the push day as `sent_date` (a reminder's is its own date: once); the once-ever reasons (followup, suggest) skip anything `_delivered` already, and each per-day cap subtracts `_sent_today`. `snooze_nudges(id, days)` = a delivered `snooze` ledger row through the last quiet day (the graph is untouched); `set_cadence(id, every_days|None)` → `{…, phrase, span}` (`cadence_span`: "longer than a month", never "longer than monthly"; opt-in only — an imported address book is never nagged; 1..`MAX_CADENCE_DAYS`; LookupError for unknown/SELF/another tenant's) + `cadence_phrase` ("monthly", "every 2 weeks"); `reschedule_fact` moves an ACTIVE loop via `_supersede_copy` (append-only; a double-tapped snooze finds it already moved — ValueError) and `snooze_fact(id, "1h"|"tomorrow")` computes the new time in the tenant clock (the client has no tz). `merge_entity` carries the dup's rhythm onto a target with none and moves its ledger rows (`UPDATE OR IGNORE`, leftovers deleted — they would fail the FK). **`is_current()`**: an Engine remembers `tenant.generation`; `_rewrite_tenant` bumps it, so an engine built before a clear/restore/account deletion knows its SELF id and planned ids name nothing now (a SELF rowid can be reused, so it cannot serve as the marker). `check_client_key` (1-`MAX_CLIENT_KEY`(255) printable chars, no surrounding space) validates. `_WIPE_ORDER` lists every tenant-scoped table — miss one (it once missed `note`) and rows are orphaned, not deleted. The export dump carries `format_version` (`EXPORT_FORMAT_VERSION`, bump on an incompatible dump change): `prepare_import` refuses a newer or malformed one before anything is touched and reads a dump without it as v1. The export/import JSON's top-level entity list is keyed `entities` (renamed from `people` alongside the table rename, no compat shim) — a dump made before that rename fails `prepare_import`'s key check with a clear `ValueError` rather than importing wrong |
| `extract.py` | 4 | `Extraction` contract (typed `EntityOut`, incl. `is_new` — explicit "another X" novelty) + `ExtractionError` (the contract's one honest failure — model output that is not the agreed JSON; `RuleExtractor` never raises it, `LLMExtractor` does) + `RuleExtractor` (deterministic grammar, used in tests; `person: another X` strips the marker) + `RELATIONS` / `FUNCTIONAL_RELATIONS` vocabulary (one-value relations live here, correct.py re-exports) + `normalize_event`/`date_anchors`. **`normalize_extraction(ext, transcript, note_ts, tz)` is THE extraction-normalization boundary** — the single hygiene funnel between an extractor's typed output and the graph (invariant-11 style: model output never reaches append-only storage unfiltered), reached by every extractor and every write path via `Engine._extract` (an extraction the engine builds itself — a one-tap touch — passes it too). Pure + idempotent (no DB/network, so it runs OUTSIDE the lock — invariant 16). Deterministic guards: **B1** demote a `ROLE_REF` role phrase (`<base>'s <role>`, `is_role_phrase`) from `entities` — a role phrase is a REFERENCE, never a node (invariant 10), so it can never mint a literal "Arjun's daughter" whose `arjun` token then rivals every later "Arjun"; its declared aliases survive on `ext.aliases` and the engine's role loop applies them to the resolved holder; **B11** strip a leading `_NEW_PREFIX` ("another"/"a different") from fact-`person`/`text`/participant names so a novelty marker never persists verbatim (anchored — mid-string "another award" is untouched); **B5** date licensing — drop a **future** `event_date` the transcript licenses no phrase for (a dangling "next" licenses nothing) via `_relative_date_map` (the machine twin of `date_anchors`, same arithmetic) + explicit/fuzzy calendar forms; past dates are inert recollections and kept, future ones pollute date-scored briefings, so only the harmful class is stripped; **B7** recover a quoted `calls <name> "<nick>"` nickname the prompt missed into `ext.aliases` (quoted capture only, attached to the entity nearest the quote); **B13** interactions (`normalize_interaction(value, date, is_loop, note_ts, tz)`, also used by restore): a value outside `INTERACTIONS` (`met`/`call`/`message`/`video`/`email`, case-folded), an open loop, or a future date is NO interaction (the fact and its date stand — a plan, not a touch); an undated touch gets the note's day in the tenant calendar (computed, never asked of the model — invariant 11), so every touch is datable; runs after B5. Grammar heads `met:`/`call:`/`msg:` (a bare head's text = `INTERACTION_TEXT`, "called"); the LLM prompt's `interaction` field is set only for a first-hand meeting/call/message, never hearsay; **B12** drop every record whose naming slot is blank (entity, fact subject, participant, edge end, contact, gift, alias key/value) and every fact/gift/contact with blank content (ingest relies on this and does not re-check) — a blank name has zero tokens, so each careless `person: ;` or model `"name": ""` used to mint a nameless node ER could never match again. `ROLE_REF`/`is_role_phrase` are the single shared role-phrase source; engine imports them so the boundary (demotion) and the resolver never diverge. **`date_spans`/`find_window`/`DateWindow` are the calendar's third consumer** (after the `date_anchors` prompt and B5's `_relative_date_map` licensing, all built on one `_relative_day_map`): phrase → inclusive ISO span ("next month" → 2026-08-01..08-31), the read path's WHEN resolver — closed class by design, a phrase outside it resolves to NO window (fall through to content retrieval), never a guessed date. **"this \<weekday\>" and "next \<weekday\>" are DISTINCT anchors** (current Mon–Sun week's occurrence vs the following week's; "last" stays strictly-before): they used to collapse onto one date, so "next Friday (not this week, next week)" had nothing to land on and stored this week's Friday — a dialect ambiguity is answered by listing both readings and letting the user's own words select. `date_label` renders an ISO date's precomputed calendar label ("Fri 24 Jul"; hand-rolled names, never locale-bound strftime %a/%b) — deriving a weekday from yyyy-mm-dd is date arithmetic too (invariant 11: the bot called Friday 07-24 "Thursday"); yearly facts label month+day only, their stored year's weekday being wrong for every later occurrence. **Times are invariant 11 too**: `date_anchors` appends a `times:` line (`now=HH:MM`, the `_TIME_LADDER` — in 30 minutes / an hour / 2 hours … — and `tonight=20:00`; a ladder value that crosses midnight carries its date), built by `_relative_time_map` (instant + minutes, DST-safe), so "remind me in 2 hours" is copied, never added. B5 also licenses ladder dates and BARE weekdays ("remind me friday at 5pm" used to lose its date: only last/this/next weekday phrases licensed one; a bare one licenses both its this- and next-week reading), and `_license_future_times` drops a FUTURE `event_time` the transcript names no clock for (am/pm, HH:MM, noon, o'clock, morning/evening/tonight, lunch/dinner … or a ladder value) — an invented time would fire a reminder nobody asked for |
| `media.py` | — | `MediaStore(root)` — **the one owner of photo FILES** (a media row is graph data; its file is not in SQLite, so nothing there can delete or confine it). One directory per tenant, `<media_dir>/<tenant_id>/`. `new_path(tid, filename)` = a random name in that dir (the upload's name only contributes a validated extension — it never chooses the directory); `resolve(tid, local_path)` = the file a row may serve, or None unless its realpath is a regular file directly in the tenant's own dir — a stored path is DATA (an export dump carries it verbatim), and serving it unchecked let one crafted `.json` restore read another tenant's photo or any server file; `sweep(tid, keep)` deletes every file in the dir no row names (symlinks unlinked, never followed; never leaves the dir), then the dir when empty. No DB access; the engine passes the paths its rows hold. Built by `config.build_media_store`; touches no disk until a photo is stored |
| `llm_extract.py` | 4 | `LLMExtractor`: Anthropic, Groq, or Gemini, config-configured, drop-in for RuleExtractor. Runs its own `EXTRACT_MAX_TOKENS`(4096) budget — extraction output scales with entity/fact count, so the fixed intent(100)/correction(200) default (1000) truncated a ~10-person note mid-JSON. Unparseable model output (truncation or garbage) raises the typed `extract.ExtractionError` carrying a user-facing sentence, NOT a bare `JSONDecodeError` — the server maps it to a 422, never a 500. No RuleExtractor fallback: a free-form transcript is not grammar, so a silent grammar pass would store a wrong/empty extraction — worse than asking the user to retry |
| `embed.py` | 2 | `Embedder` contract (`embed(text)->list[float]`, `tag`) + `HashEmbedder` (lexical default, offline) + `GeminiEmbedder` (semantic, 256-d Matryoshka) + `reconcile_embedder()` re-embed backfill on tag change. `to_blob`/`from_blob`/`cosine` are shared across spaces |
| `cli.py` | 11 | The `relation-os` command (console script; `__main__.py` makes `python -m relation_os` the same) + slice serializer (line format below). `main(argv)` is a router: `init-config` (render the packaged template, mode 600, never overwrites without `--force`, `-` = stdout), the whole-file store commands in `_STORE_COMMANDS` (`migrate [--check]` → `db.inspect`/`db.upgrade_file`, `--check` exits 1 when steps are pending; `backup [DEST]` → `db.backup`, DEST a file or a directory, default `<db dir>/backups/` — both bypass `open_store`, because they must work on a file of any version and need no embedder), the programs in `_PROGRAMS` (`serve`/`bot`/`calibrate` → that module's `main(["--config", path])`; each owns its config handling), and the graph commands, which open the CONFIGURED store via `config.open_store` (they used to hard-code `./relation_os.db` and ignore config) with tenant `"cli"` — never upgrading it: an outdated file exits naming `relation-os migrate`. An unknown command answers before any DB is opened (it used to create one). A program whose pip extra is missing (`serve` without `[server]`) exits naming the extra — only for a third-party module; a missing module of our own re-raises. `export` / `import-contacts` / `import-graph` (needs `--replace`: the flag IS the confirmation) |
| `config.py` | — | YAML config loader + the composition root: extractor/embedder/corrector factories, `correction_thresholds()`, `build_media_store` (the `MediaStore` over `db.media_dir`, given to every Engine the server and CLI build), and **`open_store(cfg, upgrade=)`** — the ONE way an entry point opens the graph (`upgrade=True`: `db.upgrade_file` first, the server's startup path; then connect + `busy_timeout` + embedder + `reconcile_embedder`, invariant 6), shared by server and CLI; `Store.upgrade` reports what was migrated and where the backup went. Single source of truth; env vars are forbidden. **The loader is strict**: an unknown section/key is a `ConfigError` (a misspelled `allowed_user_ids` used to be ignored — an open bot); an explicit path must exist and be readable (a typo'd `--config` used to fall back to defaults: a server on an empty DB in the cwd); `load_for_cli` turns any `ConfigError` into a one-line exit. `config_path`/`split_config_arg` parse `--config PATH`/`--config=PATH`. The template `config.example.yaml` ships as package data beside this module (`template_text()`), pinned equal to `Config()` and to document every field; `render_config(docker=)` fills a fresh token (+ `DOCKER_OVERRIDES`: `/data` paths, `0.0.0.0`, `http://server:8321` — compose.yaml's layout, pinned by test) and fails loudly if a rewritten key is not in the template exactly once |
| `importer.py` | — | Pure CSV/vCard contact parsers -> import entries. No DB, no network. A leading BOM is stripped (Excel "CSV UTF-8" otherwise imports nothing). CSV channel columns are matched by WORD through one table (`_CHANNEL_WORDS`: email/phone/handle), not by exact spelling (Google `E-mail 1 - Value`/`Phone 2 - Value`, Outlook `E-mail Address`/`Business Phone`), skipping label/type/display-name columns and `Phonetic …`, and classified ONCE per file from the header row; Google's `a ::: b` multi-value cells split. vCard lines are unfolded (RFC space/tab continuation and 2.1 QP soft breaks), `QUOTED-PRINTABLE` decoded in its `CHARSET` (Android exports every non-Latin name this way), 3.0 `\,`/`\;` escapes removed |
| `calibrate.py` | — | Proposes `T_RETRACT`/`T_ASK` for the active embedder by replaying a correction-pair fixture (+ er_log summary). Prints config; never writes |
| packaging | — | `pyproject.toml` (setuptools, `relation-os`, version from `relation_os.__version__`, Python ≥3.11): core deps `jellyfish`+`PyYAML` run the engine, CLI and bot; `[server]` adds FastAPI/uvicorn/python-multipart; `[dev]` adds pytest/httpx. **Layers** (see `__init__`): core (engine…answer, a library), api (`server`, the only DB writer), clients (`telegram_bot`, a future UI) — a client speaks HTTP and never needs FastAPI or opens the DB (pinned: the bot imports with the server stack unimportable). `constraints.txt` pins every dependency exactly; the image builds against it (pinned: every declared dep has a pin). `Dockerfile`: multi-stage (wheels built in stage 1, installed `--no-index` in stage 2), non-root `relation` (uid build arg, 0 refused), `ENTRYPOINT relation-os`, `CMD serve --config /config/config.yaml`, `/data` volume. `compose.yaml`: `server` + `bot` from one image, config bind-mounted read-only with `create_host_path: false` (a missing file fails the start instead of becoming a directory), data volume on the server only, server unpublished, bot waits for `service_healthy`. `.dockerignore` is an allow-list — config.yaml/DB/media can never enter a build context. Pinned by `tests/test_packaging.py` |
| `server.py` | — | FastAPI over the engine. **The server process is the only writer** of the DB file; all clients go through HTTP. It is also the one process that upgrades the schema: `create_app` opens the store with `upgrade=True` (backup, then migrate, before serving; logged), and `main` turns a `SchemaError` (newer/pre-tenant file) into a one-line exit. `POST /notes` either saves or parks: an unresolved mention comes back as `pending_references[0]` (`reference`, `kind`, `allow_new`, and `candidates` each described by `describe_entity`), and `POST /references/{id}/select` answers it — `candidate_id: null` = "someone else", which creates the entity then and only then. `allow_new` is false for a role phrase ("Disha's father"), which can only ever mean someone the graph already holds. `pending_confirms` stays in the response shape as a safety valve — the server pre-resolves, so it is always empty; a non-empty one means a mention reached `ingest` unanalyzed. **A saved note answers with its full write set** (`_note_response` → `eng.note_writeset`): `facts` (as before) plus `gifts`, `edges`, `contacts` and declared `aliases` written under that note — so a saved gift is never invisible behind a fact count (B6) and a fact-less save never reads as "saved 0 fact(s):" (B8); a parked note wrote nothing, so the set is empty. **Every engine route is on one `APIRouter(prefix=API_PREFIX)` (`/v1`)** — only `/health` (what compose and load balancers probe) stays on the app, unversioned; an incompatible change ships as a `/v2` router beside it, never by editing /v1 in place. `FastAPI(version=__version__)` so `/openapi.json` names the release. Returned paths are full (`media` urls are `/v1/media/file/<id>`). Requires `X-User-Id: <provider>:<subject>` (`db.Identity.parse`; a bare or malformed value is a 400 naming the format, never defaulted to Telegram — guessing a namespace is how a web user would land in a Telegram user's graph) and `X-Internal-Token` per request; auto-provisions a scoped Engine. **One app-level `ExtractionError` handler is the single boundary** for every extraction-triggering route (`/notes`, `/message`→note, `/correct`→`phase_b`, `/references/*/select`→`prepare_note`): unparseable model output answers 422 with the extractor's user-facing sentence, never the 500 an escaping `JSONDecodeError` used to produce. Lock-serialized single connection, but **the lock guards SQLite only** (invariant 16). The lock (`_TxLock`) is also the transaction boundary: leaving it on an exception rolls back whatever the block did not commit — with one shared connection, a handler that wrote then raised used to have its half-write committed by the NEXT request, any tenant's. Every integer the API accepts (path, query, body) is typed `SqlInt` — `int` bounded to SQLite's 64 bits — so an out-of-range id is a 422 from FastAPI validation before any handler runs (a catch-all `OverflowError` handler would also have relabelled internal overflows, e.g. a corrupt stored timestamp, as client errors). Also `/export`, `/tenant/tz`, the two imports that must never be conflated (`/import/contacts` = CSV/vCard, ADDS people — parse and `prepare_contacts` run outside the lock; `/import/graph` = an export dump, REPLACES the tenant's whole graph), `POST /clear` (erases the caller's graph; body must carry `confirm: CLEAR_CONFIRM` — a wipe takes no payload, so without it an empty stray POST destroys a graph; `scope: "account"` = `Engine.delete_account`, the same gate and route — one erase path, two depths; the answer carries `scope` + `removed` incl. `files`). Photos: `POST /media` stores through `MediaStore.new_path`, `GET /media/file/{id}` serves only `MediaStore.resolve`'s answer (404 otherwise). **Idempotency-Key** (`IDEMPOTENCY_HEADER`) on `/notes`, `/notes/audio`, `/message`, `/correct`, `/entities/{id}/touch`: `_replay` (tenant, `ClientRequest.of(key, route, payload…)` → 400 on a malformed key, `replay_note`) runs FIRST — before extraction, transcription or intent classification, so a retry costs no provider call and an unauthenticated `/message` no longer reaches the classifier — and a hit answers with `replayed: true` (`_replayed`: a note's receipt, or a correction's stored one); the same key for a different request or route is a 422 (one `IdempotencyConflict` handler). The writes go through `_save_note` / `_apply_correction`, each re-checking the key under the lock. On `/message` the key binds whatever was written: a note, or a correction (its answer is stored — `record_receipt`); questions write nothing and are answered again. `/notes` and `/message` take `MessageIn.revises` (an edited message; 422 if malformed): the edit replaces the note its original wrote when the edit is a note — a correction corrects on its own terms. **`_relock(eng)`** re-enters the lock for an engine built in an EARLIER lock block and answers 409 (`ERASED_IN_FLIGHT`, nothing written) when `eng.is_current()` is false: a /clear, restore or account deletion that landed while the lock was released for network work used to make the late write fail on a foreign key as a 500 — every second-phase block uses it. Neither destructive route asks: the client must have confirmed. Also the push pair: `GET /due-briefings` (`due_items` — pure read, peeking never consumes a push) vs `POST /due-briefings/claim` (`claim_due` with the `PushPolicy` built from config at `create_app` — a bad hour fails the start; items carry `reason`, `lead` and `ledger_ids`) + `POST /notifications/ack {ids}` (the bot acks what it delivered; an unacked claim is re-offered after the lease; with an `opener` configured, each opener-eligible item gains `opener`, phrased AFTER the lock is released — the claim is already leased), and the one-tap actions on a push: `POST /facts/{id}/snooze {by: 1h|tomorrow}` (404 unknown, 422 already done/moved), `PUT /entities/{id}/cadence {every_days|null}` and `POST /entities/{id}/snooze {days}` (404 for SELF or another tenant's entity); the touch answer and the `/facts` card carry `every_days`. Plus the bot-only `GET /v1/tenants/push-roster?provider=` (one provider's subjects — who to push to when signups are open; token only, no tenant; a bad provider name is a 400). **`GET /facts?person=X` applies invariant 3 to a read**: an ambiguous name answers 200 with `ambiguous` (candidates via `describe_entity`) and NO facts — two people called Arjun have no safe winner, and listing one silently is a wrong answer wearing a right one's clothes. The answer comes back as `?entity_id=<id>`: the chosen id, no re-resolution, no pending row. **`GET /graph?person=X` is the same seam** (embed outside the lock, `resolve_lookup` inside it, `ambiguous`/`entity_id` identically): scoped, it returns `entity_id`'s 1-hop neighborhood via `Engine.edges_within([entity_id], depth=1)` — the entity plus its directly-connected nodes and the edges among them — instead of the unscoped full tenant dump; "/graph arjun" used to ignore the argument entirely and return every node and edge in the graph regardless of who was asked about. `/facts` scoped to one entity is that person's **card**: it also returns `entity_id` and `last_touch` (`{date, channel, ago}` — `ago` precomputed by `day_delta_phrase`, invariant 11; null when never touched). **`POST /entities/{id}/touch {channel, date?}`** = "I called / met / messaged them" in one tap: `_replay(…, "touch", id, channel, date)` first, `touch_subject` under the lock (404: unknown, SELF, another tenant's), `prepare_touch` outside it (422: unknown channel, unparseable or future date), `defer_or_ingest` under `_relock` (404 if merged away meanwhile) — answered like a note (write set incl. `interaction`, replayable with Idempotency-Key). `GET /entities` is paginated (`limit` default `ENTITIES_PAGE`=50, clamped to `ENTITIES_MAX_PAGE`=100; `offset`) and returns `total` so a caller can walk the rest — a 10k-entity graph must never serialize as one response. Its ORDER BY ends in `p.id` because names are not unique (invariant 12) and pages must not reshuffle under a caller mid-walk |
| `telegram_bot.py` | — | stdlib long-polling bot; auth = telegram.allowed_user_ids allowlist (empty = open signups). Proactive pushes run `push_all_due` per cycle over `push_roster` (the allow-list, else the server's tenant roster); one user's failure never stops the rest. The bot never decides WHEN — it polls `claim` every `poll_seconds` and the server's `PushPolicy` gates; it sends each item and acks the `ledger_ids` of the sends that succeeded (`push_due_briefings`), so a dropped send is retried after the lease. `_due_text` renders by `reason`: ⏰ reminder (chips `d:<fid>` done, `z:<fid>:1h`/`z:<fid>:tomorrow` snooze), 🔔 dated (touch chips), ☕ overdue (touch chips + `q:<eid>` "not this week" = a 7-day nudge snooze), 💬 follow-up (touch chips), 💡 rhythm suggestion (`e:<id>:<days>` "yes, every month" / `e:<id>:0` "no thanks" — the existing cadence callback); an `opener` renders as a ✍️ line. A touch receipt for someone with no rhythm offers one (`e:<id>:14/30/90`, `CADENCE_CHIPS`; never on a replay); `/every <name> <2w|1m|90d|off>` sets it by name (ambiguous → the same `e:` chips per namesake). A parked note renders as "Which X did you mean?" + one tappable candidate per row (`r:<ref>:<id>`) plus `r:<ref>:n` = "someone else" when `allow_new` — spelled `n`, not an id, because nothing is created until that tap. It says "hold on — I need one thing" rather than "saved 0 fact(s)": parking is a question, not a failure. A saved note renders its whole write set as a receipt (`_render_note`): `•` facts, `🎁` gifts, `↔` edges, `📇` contacts, `✎` declared aliases — an empty set (nothing extracted) reads "nothing worth saving from that", never "saved 0 fact(s):". **Every note-writing call carries `Idempotency-Key: <chat_id>:<message_id>`** (`_message_key`; one Telegram message = one request; an EDIT is a new request, keyed `<chat_id>:<message_id>:e<edit_date>`). **An edited message revises** (`route_edit`): plain text and `/note` go out with `revises: <chat_id>:<message_id>` (always the original's key — the server walks earlier edits) and the receipt opens with "✏️ updated"; an edited command, photo caption or file caption is NOT re-run ("/forget 12" edited to "/forget 13" must not forget both) — the user is asked to send it again, and `_open` retries a KEYED request on transient failures (timeout, dropped connection, 502/503/504; `_RETRY_DELAYS` 1s/3s — invariant 14's policy for this hop); an unkeyed request, a 500 or a 4xx is never retried. Forwards sender `from.id` as `X-User-Id: telegram:<id>` on every call (`IDENTITY_PROVIDER`; `chat_id` is reply-only), to `server_url + API_PREFIX` — the bot keeps its own `API_PREFIX` copy (it never imports `server`), pinned equal by test like `CLEAR_CONFIRM`. `push_roster` reads `?provider=telegram` and keeps only all-digit subjects (a Telegram user id is its private chat id). **Plain text → `POST /message`; the server classifies the intent and the bot only renders the result — the bot never guesses.** The poll loop is a dispatcher: updates run on a `ThreadPoolExecutor(8)` with a per-chat lock, so one user's slow synthesis never blocks another. Replies are chunked at 4096 chars (`chunk_text`) and a send failure never kills the poller. voice = note; photo+caption = attach to person; **.csv/.vcf attachment = contact import** (adds people); **.json attachment = graph restore** — parked in `_pending_restore` behind a warning + inline buttons (`gi`/`gx`, 10-min TTL, consumed on first tap) and only fetched once confirmed: it wipes everything. Other document types are refused, never guessed at. **`/clear` = erase everything**, **`/deleteaccount` = erase the account too** — both parked in `_pending_clear` (`(scope, parked_at)`, scope = the server's `ClearIn.scope`) behind the same warn-then-tap gate (`ci`/`cx`), each with its own warning; the bot spells out `CLEAR_CONFIRM` rather than importing `server` (FastAPI has no business in the bot process — pinned equal by test). /ask /brief /briefings /photo /entities /facts /graph /merge /split /alias /done /forget /delete-edge /export /import /clear /deleteaccount /timezone /every; /note forces ingest. `/split <fact_id>` = "that fact was a DIFFERENT same-named person" → forks that note onto a new namesake; `/alias <name> = <nick>` teaches a spelling (`=` is the separator — names contain spaces). A `conflict` park renders WHY before asking ("X's works at on record is Y — this note says Z"); `suspected_new` renders "Sounds like a different X". `/facts [person]` scopes the listing to one person (subject OR participant); an ambiguous name renders the same "❓ Which Arjun did you mean?" chips an ingest does, but the callback is `f:<entity_id>` not `r:<ref>:<id>` — a read parked nothing, so the id itself is the answer. `/graph [person]` is the same scoping on the graph dump — Arjun's own connected neighborhood, not the whole tenant graph — via the identical `g:<entity_id>` ambiguity callback (`_render_graph`); no links yet reads "no relationships linked to X" rather than an empty "(no edges)", which is reserved for the genuinely-empty unscoped graph. **Touch chips** `📞 ☕ 💬` (`TOUCH_CHIPS`, the server's channel names — the bot never imports `extract`) ride every briefing push (`_render_due` → a `Reply`), `/briefings` (one row per person, labelled with the name) and a one-person `/facts` card (which opens with "last touch: call 3d ago" / "no conversation logged yet"); a tap is `t:<entity_id>:<channel>` → `POST /entities/{id}/touch`, keyed `<chat>:<message_id>:t:<id>:<channel>` — the chip's own message, so a double tap or a retry logs once ("✓ already logged"). `/entities [page]` renders one `ENTITIES_PAGE`(50) page with a `showing 1-50 of N · /entities 2 for the next page` footer, suppressed when the graph fits on one page; a junk page arg reads as page 1 (a listing is a read — refusing it over a typo helps nobody). Chunking still backstops the 4096 cap; pagination is about a glanceable reply, not the wire limit. `/export` replies with a `sendDocument` attachment — a graph dump is far past the 4096 cap. Every handled command must appear in `_HELP_TEXT` (pinned by `test_help_lists_every_command_the_bot_handles`) |
| `answer.py` | 11 | Synthesis: question → person detection (**token-level**, weighed by `er.Evidence` bits: a question word matched against the WHOLE alias string cannot see the name inside a label — JW("ma clg keerthana","keerthana") is far under any cutoff — so "who is Keerthana" found nobody; tokens below `DETECT_BITS_FRAC`×cap are labels and match no one, a fraction because an absolute floor detects nobody in a small graph, and no filter at all under `LABEL_MIN_CORPUS` because a label is undefinable without a corpus) → slice context (≤3 people, RRF top-8 fallback + edges of retrieved people) → same-moment enrichment (sibling facts via shared source_note_id) → grounded LLM answer. **Every question resolves to a typed `QueryScope` first** (the read path's `Extraction` twin): WHO (`detect_people` ids, capped `MAX_PEOPLE`=3 — the ≤3 contract; an event hub re-derives its roster through edges, so ten attendee anchors bought nothing), WHEN (`extract.find_window` → `DateWindow`, rendered by `_window_lines` via `Engine.facts_in_window` with a precomputed `(in 3w)` distance per dated line), and the structural flags. **`_window_lines` renders the two clocks as two LABELED blocks** — `# dated within` (event_date: happens-then, soonest first) vs `# saved within` (created_at: told-then, `WINDOW_TOLD_K`-capped) — never one flat list: which clock a question means ("anything coming up" vs "what did I tell you") is the question's intent, read by the model over labeled data under a pinned PROMPT rule (the PATH-line division of labor), never phrase-sniffed into a clipped window (a "coming up" keyword list is the stopword mistake again). Axes COMPOSE in `context()` (person ∩ window is representable); pairwise PATH chains render only for connection questions (`_is_graph_question`) — a chain answers a connection question and nothing else, ungated it was the O(n²) PATH avalanche. The resolved scope rides `PreparedAnswer`, is returned in the `/message`//`answer` payload (a wrong answer is diagnosable at a glance), and is stored on the turn. **Synthesis is two-phase** (`prepare()` → `PreparedAnswer` — the synthesis twin of `prepare_note`/`PreparedNote`): the server runs prepare under the lock, the completion outside it, `record_turn` under it again. **Conversational follow-ups**: every Q/A exchange is recorded (`conversation_turn`; TTL applied read-side via `recent_turns`, `MAX_TURNS`/`TURN_TTL_S`); a follow-up EMPTY ON EVERY AXIS — no person, no window, not the user — inherits the last turn's STORED scope (the ids actually reasoned about; `detect_people` over that turn's q+a only when no scope was stored, retrieval-query expansion for the fallback path; deterministic, NO rewrite LLM call: the antecedent of a conversational "that" is the last thing said) instead of falling to whole-graph RRF, where the one stray verb in "how do you know?" matched the `knows` edge and the model answered about the wrong person. Resolving ANY axis makes a question self-anchored: "anything coming up next month?" resolves a window, so it can never inherit a roster answer's prose anchors (the 2026-07-21 trace bug). the prompt always carries a capped Recent-conversation block when turns exist, and the Question line is never rewritten. **Fact lines carry a `yymmdd HH:MM` saved stamp** (`Engine.local_stamp`, tenant tz — invariant 17) via the shared `_fact_line`/slice renderers: created_at was always stored but never serialized, so same-day facts were unorderable and "when did I tell you" unanswerable. event_date stays the happened-at time; `date_prox` scoring stays day-granular (math constants untouched). **Invariant 11 applied to the read path (the synthesis twin of `date_anchors`)**: the model must never subtract two clocks, so every temporal value it needs is precomputed. The PROMPT header carries a tenant-tz `Now: {date} {time} ({weekday})` (`Engine.local_now`), and every fact line a coarse `(…ago)` age bucket (`Engine.age_phrase`, elapsed-time so tz-independent, **rounded to the nearest unit** not floored — 2h41m is "3h ago", and a spill-over promotes the unit rather than printing "60m ago") — the model copies the listed value; day-parts (morning/afternoon/evening) are pinned to the stamp. Fixed the trace bug where "how long ago was the mall thing?" fabricated a NOW (5:30 PM vs real 1:29 PM) and mislabelled a 1:16 PM fact "this morning". Display only — no scoring or math constant touched. **A namesake PROMPT rule** (B10, the prose twin of `describe_entity`): when the context holds ≥2 people sharing one canonical name (distinct P-ids), the model must qualify each mention by its most telling fact ("Arjun — the one with the knee surgery") instead of a bare "Arjun" — a rule, not a mechanism (offline model behavior is not unit-testable; the prompt text is the pinned contract). **`Opener`** (built by `config.build_opener`, None unless `briefing.opener` and a model) phrases one suggested message for a keep-in-touch push (`OPENER_REASONS`: overdue, followup) from the facts already IN the push under the grounding rule — the model phrases, who/why stays deterministic; ≤`OPENER_MAX_TOKENS`, cleaned to one line; any provider error is None, never a failed push |
| `llm.py` | — | Shared LLMClient (Anthropic/Groq/Gemini completion); used by llm_extract and answer |
| `stt.py` | — | Speech-to-text contract `transcribe(bytes, filename)->str` + GroqTranscriber (whisper-large-v3-turbo) + shared stdlib multipart encoder |

## Invariants — do not break
1. **Append-only facts.** Facts are never rewritten or deleted; only
   `status` flips (active|resolved|stale). History is the product.
   **Correction = supersession**, never mutation: the wrong fact flips to
   `stale`, the new one records `supersedes_fact_id`. Wrong edges flip to
   `status='stale'` with `retracted_note_id` — never DELETEd. **An edited
   message is supersession too**: the edit's note records `revises_note_id` and
   the earlier version's facts/edges/gifts/contacts flip stale (`Engine._retire_revised`) —
   the user said "not that", so it is retirement, not a silent retraction. "Why did it
   once think this?" must stay answerable. Every read path
   (retrieval/briefing/slice/traversal/ER centroid) filters `status='active'`.
   **The carve-outs are `engine.clear` (`POST /clear`), `engine.delete_account`
   (`POST /clear` with `scope: account`) and `engine.import_graph`
   (`POST /import/graph`)** — the only code that deletes graph rows, all via
   `_rewrite_tenant` → `_wipe_tenant`, which also deletes the photo files no row
   names any more (`media.MediaStore.sweep`). Append-only governs how a graph *evolves*; it never meant a user
   cannot erase or restore their own data. Both re-seed SELF (invariant 10), rebuild
   the FTS index, keep the tenant + its tz, and are atomic. A restore *replaces*
   rather than merges (a restored photo row keeps its file only when it names
   one of the caller's own files): merging two id spaces would either duplicate every entity or
   silently reconcile them (invariant 3), so ids are remapped and history (stale
   facts, retracted edges, notes) round-trips intact. **Every surface confirms
   first** — bot inline buttons (`gi`/`gx`, `ci`/`cx` for both /clear and
   /deleteaccount), CLI `--replace`, and
   `POST /clear`'s required `confirm` token. The server endpoints never ask; the
   client must have.
2. **Provenance.** Every fact, edge, contact and gift keeps
   `source_note_id`; notes are never deleted. "Why does it think this?"
   must always be answerable.
   Media rows keep both `local_path` (local-first source of truth) and
   `tg_file_id` (zero-bandwidth Telegram resend — an optimization, never
   the only copy). A `local_path` is served only from the tenant's own media
   directory (`MediaStore.resolve`) — a path is data, never a capability.
3. **Never silent-merge in the gray zone.** ER decisions: P≥0.90 auto-merge,
   0.55–0.90 requires user confirmation, <0.55 new entity.
   **P is necessary but not sufficient**: a merge also needs `MARGIN_BITS` of
   daylight over the runner-up, because strong evidence and ambiguous identity
   are different things. Four contacts named Meenu each score identically — the
   highest s_ctx among them is a coin flip, not an answer. A tie is the user's
   to break, and the ask carries every rival (`Resolution.rivals`), not
   the one that happened to win on context.
   **Ask, don't materialize.** An unresolved mention parks the whole note in
   `pending_reference` and writes NOTHING — no entity, no alias, no fact
   (`Engine._resolve_mention` → `_park`). It does not create a duplicate up front
   and offer to merge it later: an unanswered chip left that node behind forever,
   and the junk node then became the only exact-name candidate the NEXT note was
   asked about, so the question decayed with every repeat. Ambiguity is resolved
   BEFORE the write, never reconciled after it. The note is retained for
   provenance and ingests on the answer; `select_reference(candidate_id=None)` =
   "someone else", which creates the new entity at that moment and only then.
   **The slate is the union of two independent candidate sources** — neither
   suffices. Exact alias equality is structural and scoreless: two rows literally
   called "Sahal" are always a question ("a same-name collision has no safe
   score-based winner"). ER's rivals are evidential and see what strings cannot:
   "Sahal" vs the contact `Ma Hst Sahal` is a match on tokens and nothing at all
   on strings. Asking about only the exact set is what hid every labelled contact
   behind a bare-name duplicate. **But an uncontested exact match binds
   silently** — one row carries the name, nothing else competes, so there is no
   question to ask; ER is timid at cold start (`cap = log2(N+1)`) and would
   otherwise ask "which Abhijith?" of a graph holding exactly one.
   **The ask must be answerable without opening the DB**: candidates carry
   `describe_entity()` (kind + the one distinguishing fact) and render as
   tappable Telegram inline buttons, never a raw id pair. "Which Zoho did you
   mean? • Zohi (org, Doshak works here)" — not "may be person #4 → /merge 7 4".
   Never call a non-person entity a "person" in user-facing text.
   `merge_entity` / `POST /confirm` survive for merging two entities that already
   exist — the import review path (`needs_review`) and `/merge` — not for
   cleaning up nodes the ingester invented.
   **Same-name–different-person is layered, because it is undecidable from text
   alone** ("Sahal is a trainer now" against photographer-Sahal carries no
   distinguishing information; no detector is complete). Asks are spent only at
   high precision: (L1) an EXPLICIT introduction ("met another Sahal", LLM `new`
   field / grammar `person: another X`; `EntityOut.is_new`) never silently binds —
   it parks with the namesake in the slate (`suspected_new` phrases the ask;
   nobody matching creates silently, asking then is noise); (L2) a note asserting
   a FUNCTIONAL_RELATIONS edge whose target contradicts the bound entity's active
   slot parks with `conflict` ("job change, or a different Sahal?") — the recorded
   slot-holder joins the slate when SELF owns the slot ("my wife is Disha" vs
   recorded spouse: choosing her binds AND teaches the alias); checked only for
   mentions freshly bound THIS pass, so an answer is never re-asked; (L3) what
   slips through anyway is repaired by `split_fact` (`POST /split/{fact_id}`,
   bot `/split`) — merge_entity's inverse: that note's rows supersede-and-recreate
   under a new namesake (append-only: stale originals stay, vectors copy by blob),
   after which the name is ambiguous on purpose and every bare mention asks
   (self-heal). **L3 is also conversational**: "that was another Sahal" / "it was
   Shahal, not Sahal" / "no, the other Sahal" route through the corrector
   (`correct.detect_reattribution` + the LLM prompt's `wrong_person` field, either
   catches what the other misses) to `split_fact(target_id|new_name)` — facts
   MOVE, none die, and NOTHING is ingested from the correction text (an extractor
   would manufacture "was another Sahal" into a fact). Detection is tentative by
   design: the captured name must resolve to a person actually holding facts or
   the correction FALLS THROUGH to normal supersession — "she got another award"
   can never hijack anyone's facts. "The other X" with one holder forks a
   namesake (live finding: models emit other=true for "another X, not the
   photographer"; hinting there loses the correction); with 3+ it hints —
   `CorrectionResult.reattributed`/`hint`, rendered by the bot ("✂️ moved N
   fact(s) to …"). Whose facts move: the same-named person with the most recent
   active fact — conversational "that" is the last thing said; `/split <fact_id>`
   stays the surgical tool for older notes; (L4) declared nicknames ("I call her Disha" via extraction
   `aliases`, or `/alias Dishana = Disha` → `add_alias_explicit`) resolve without
   ever asking. Ingest applies FUNCTIONAL_RELATIONS supersession structurally
   (old slot edge flips stale with provenance; identity was settled by the ask
   upstream) — but ONLY against edges from EARLIER notes: one utterance cannot
   both assert and retract, so a single note naming two targets stays verbatim.
   Re-asserting a retracted edge revives it by status flip (UNIQUE holds the row —
   "moved back", "remarried").
4. **Briefings hard-cap at 3.** A briefing is glanceable in 5 seconds or
   it isn't a briefing.
5. **Single-file, self-hostable.** SQLite only — one file per deployment, owned
   by the server process. No cloud database, object storage, or sync in this repo.
   The server runs on the user's own machine OR a hosted VM; production is hosted,
   so nothing may assume "local" means "private" (see invariant 15).
   Permitted network egress: `LLMExtractor`, `GeminiEmbedder`, STT, and the
   Telegram API. When the server runs, it is the sole DB writer — never open a
   second write connection to the same file (a backup is a read-only reader;
   a schema migration runs at server startup or by `relation-os migrate` with the
   server stopped — never from another live process). In Docker that means exactly one
   `server` container per data volume (never scaled), on local disk — SQLite
   locking is unreliable on network filesystems.
6. **Interfaces over implementations.** Extractor and embedder are
   swappable contracts; downstream code must never know which is in use.
   Vectors from different embedders are NOT comparable: each `Embedder` carries a
   `tag`, the store records `meta('embedder')`, and a mismatch re-embeds every
   fact at startup (`embed.reconcile_embedder`). One embedder space per DB file.
16. **The lock guards SQLite only — never network I/O.** Extraction, embedding,
   and the correction target-selection LLM call all happen OUTSIDE `app.state.lock`
   (`Engine.prepare_note` → `PreparedNote`; `Engine.prepare_import` →
   `PreparedImport`, which re-embeds a whole dump; `Engine.prepare_contacts` →
   `PreparedContacts`, a contact file's name vectors; correctors'
   `phase_a`/`phase_b`/`phase_c`; `ask(query_vec=)`). One slow provider call under
   the lock freezes every tenant,
   including `/health`. Enforced by `tests/test_lock_hygiene.py`, not by comment.
17. **Per-tenant timezone.** `tenant.tz` (IANA, NULL = server-local) drives
   `date_anchors`, the synthesis prompt date, and slice rendering. A user 10 hours
   offset must get their own "yesterday" — a wrong `event_date` is permanent in an
   append-only graph.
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
 extractors may emit). **A third-person pronoun is never an entity either**
 (`is_pronoun_mention`): "she"/"he"/"they" resolve to a recent person or are
 stripped — no path mints a node named "she". (Possessives like "his"/"their"
 head a role phrase, handled by the edge path; "we"/"us"/"our" are SELF.) Facts and edges DO attach to SELF — "my name is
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
15. **Multi-tenant isolation.** A tenant is reached by an identity —
 `(provider, subject)` in `tenant_identity`, never a provider-specific column;
 for the bot that is Telegram sender `from.id` as `telegram:<id>` (`chat_id` is
 reply-only), for the CLI `cli:local`. The same subject under two providers is
 two tenants, and an unqualified id is refused, never guessed. The bot sends
 `X-User-Id` + `X-Internal-Token` on every request. **The API fails closed**: `server.main()` refuses to launch
 unless `ServerConfig.startup_error()` passes — a `server.internal_token` of
 ≥`MIN_TOKEN_LEN`(24) chars, or the dev-only `allow_unauthenticated: true` on a
 loopback bind. A loopback bind is NOT evidence of privacy: a hosted server binds
 127.0.0.1 behind its reverse proxy, and with no token anyone holding a Telegram
 id could read or erase that user's graph. The token is compared in constant
 time (`_require_internal`, `hmac.compare_digest`). Bot-only routes
 (`GET /v1/tenants/push-roster`) take the token and NO tenant identity — a
 tenant credential must never list other users. The server auto-provisions on
 first sight and scopes every Engine. Media lives under `media/<tenant_id>/`. A pre-tenant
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
   will later choke on. **This holds on the read path too**: the synthesis
   prompt precomputes a tenant-tz `Now:` clock (`Engine.local_now`) and a
   per-fact `(…ago)` age (`Engine.age_phrase`) so the model never subtracts two
   clocks to answer "how long ago" or fabricates a current time — see the
   answer.py row.
12. **Address people by id, not name.** Names are not unique (duplicates await a
   merge). Synthesis resolves names → ids once, then slices by id.

## Math constants (change only with justification + test update)
- ER: `z = 1.0·bits + 2.0·s_ctx + 0.2`; thresholds 0.90 / 0.55; `MARGIN_BITS` 1.5
  - `bits` = Fellegi-Sunter token evidence: `log2(m/u)` per agreeing token,
    `log2((1−m)/(1−u))` per mention token that finds no home, where
    `u = P(a random name carries this token)` measured from the tenant's own
    aliases (`Evidence.for_tenant`) and `m = max(0.9, u)`. Agreement is
    multi-level: exact → phonetic (`PHON_DISCOUNT` 0.8) → fuzzy JW≥0.92
    (`FUZZ_DISCOUNT` 0.5) → disagree. `W_BITS`/`BIAS` are FITTED so the old
    thresholds keep their meaning: bits=2.0 → P=0.90, bits=0.0 → P=0.55 at
    s_ctx=0. s_ctx = cosine(note vec, centroid of entity's fact vecs)
  - **Evidence is absolute, never normalized.** Dividing by the mention's total
    weight makes rarity cancel — a bare "Ins" scores 1.0 against all 15 `Ins *`
    contacts because 100% of its worthless information matched. Bits add.
  - **Identity is a competition, not a threshold.** A MATCH needs `MARGIN_BITS`
    of daylight over the runner-up AND over the NEW hypothesis
    (`novelty_bits`, a prior — deriving it from token rarity makes it the same
    quantity as the evidence and nothing ever resolves). Four people named Meenu
    score identically; the best s_ctx among them is a coin flip, not an answer,
    so all four go to the user (`Resolution.rivals`) — invariant 3.
  - `Evidence.cap = log2(N+1)` bounds a token's argument in EITHER direction: a
    sample of N cannot resolve a probability below ~1/N, so a df=1 typo must not
    claim unbounded evidence. Cold start is therefore timid by construction (a
    1-name corpus supports ~1 bit → confirm, never auto-merge).
  - `m = max(0.9, u)` is not cosmetic: as u→1 the model inverts (agreement pays
    negative bits, disagreement positive) because P(disagree|match)=1−m exceeds
    P(disagree|non-match)=1−u. The clamp makes a universal token worth ~0 both
    ways, which is the honest answer.
  - Import dedup uses `er.names_compatible` (structural, frequency-free), NOT
    the name score: a shared phone is worth ~30 bits and must dominate. "Arjun
    Rao" vs "Arjun Rao Zoho" reads as a contradiction to a token scorer while
    the phone says plainly it is one person.
- Retrieval: RRF with k=60 over {FTS5 BM25 top-20, cosine top-20};
  person-scoped pre-filter when the query names a resolved person
- Correction: cosine(new claim, stored claim) ≥ 0.45 auto-supersede, 0.25–0.45
  ask the user, < 0.25 ignore. Calibrated against the **lexical** hashing
  embedder ("works at Voicetech" vs "works at Voicestack" = 0.50; unrelated
  = 0.00). It cannot see "works at Infosys" vs "moved to Zoho" (0.00, no shared
  tokens) — `FUNCTIONAL_RELATIONS` edge retraction covers that structurally,
  and `LLMCorrector` covers it semantically. **These are the `hash` defaults**;
  thresholds are now per-embedder and config-overridable
  (`config.correction_thresholds`, `embed.t_retract`/`t_ask`). A semantic
  embedder MUST be re-tuned — `relation-os calibrate` proposes values.
- Briefing: `score = 3.0·is_loop + 1.0·e^(−λΔt) + 2.0·date_prox + 0.5·importance`
  - λ = ln2/45 (45-day recency half-life), date_prox = e^(−|days|/14)
  - pinned by `test_recency_decay_halves_at_45_days`
- Embeddings: 256-dim, L2-normalized (`EMBED_DIM` in db.py is the only knob).
  `GeminiEmbedder` truncates gemini-embedding-001 to 256 via Matryoshka
  (`outputDimensionality`), so the blob format is identical across embedders —
  only the space differs (see invariant 6).

## Graph slice line format (§11) — token-lean LLM context
```
P<id> name [| k:org|place|event|group] | a:alias1,alias2 | i:importance [| l:<channel> <ago>]
F<id> P<id> <yymmdd> <cat> text [@yyyy-mm-dd [hh:mm] (Ddd D Mon)] [!yearly] [!loop]
E P<id>(name) <relation> P<id>(name) [{role=... since=... date=...}]
PATH me -rel-> P<id>(name) <-rel- P<id>(name) ...
C P<id> <channel> <value>                       (contact details, max 5)
G P<id> given|received <item> [(occasion)] [@date]   (gift log, max 8)
```
`l:` = the last touch (`Engine.last_touch`: channel + `day_delta_phrase`, e.g.
`l:call 3d ago`) — "when did I last see Arjun?" is copied off the line, never
computed by the model. PATH lines are BFS chains (`engine.paths` → `cli.render_path`); from SELF they
start as `PATH me`, between two detected people as `PATH P<a>(name) …`. Arrow
direction preserves stored edge direction. Synthesis context adds the
`edges_within` neighborhood + SELF→each PATH + pairwise PATH when ≥2 people
are named (depth up to 8 — colleague/spouse chains outrun the old 4-hop cap).
The synthesis prompt tells the model never to suggest re-gifting a G-line item.
`event_date` (ISO date) and `event_time` (ISO `HH:MM`) are separate columns;
the time is display-only — `date_prox` scoring stays day-granular, so the
pinned math constants are unaffected. Serialize via `cli.event_suffix()` —
the ONE place event_date becomes text, so every consumer (slice, synthesis,
bot receipt) carries the precomputed `(Ddd D Mon)` weekday label
(`extract.date_label`; yearly rows month+day only — the stored year's weekday
is wrong for every later occurrence). Slice via `slice_entity_id()` (id) or
`slice_entity()` (name → id → slice).
Categories: fam wrk hea int pre evt. Whole-graph serialization is
forbidden; LLM calls get `slice(entity)` = P-line + top-K(15) ranked facts
+ 1-hop edges (~250 tokens regardless of graph size). Synthesis (`/answer`)
is the consumer: slices in, grounded natural-language answer out. The
synthesis prompt forbids inventing facts; keep that rule if editing PROMPT.
In server.py the LLM call happens OUTSIDE the db lock — keep it that way.

## Config (config.yaml — the ONLY config source, no env vars)
```yaml
db:       {path: relation_os.db, media_dir: media}
llm:      {provider: rule|anthropic|groq|gemini, model: null, anthropic_api_key: "", groq_api_key: "", gemini_api_key: ""}
stt:      {provider: groq, model: whisper-large-v3-turbo}
embed:    {provider: hash|gemini, t_retract: null, t_ask: null}
server:   {host: 127.0.0.1, port: 8321, internal_token: "<required>", allow_unauthenticated: false}
telegram: {bot_token: "", allowed_user_ids: [], server_url: http://127.0.0.1:8321, poll_timeout: 30}
briefing: {enabled: false, within_days: 3, hour: 8, quiet_start: 22, quiet_end: 7, poll_seconds: 60, opener: false}
```
`stt` uses `llm.groq_api_key` (whisper-large-v3-turbo runs on Groq).
`embed.provider: gemini` reuses `llm.gemini_api_key`; changing it re-embeds every
fact once at startup (`meta('embedder')` tag mismatch). `t_retract`/`t_ask` null =
per-embedder defaults (hash 0.45/0.25) — re-tune via `relation-os calibrate`.
`briefing.enabled` pushes to `telegram.allowed_user_ids`, or — when that list is
empty (a hosted bot with open signups) — to every tenant (`Bot.push_roster` →
`GET /v1/tenants/push-roster?provider=telegram` → `db.push_roster`, re-read each cycle).
`briefing.hour`/`quiet_start`/`quiet_end` (0–23, validated at load by `BriefingConfig.policy()`)
are read in EACH TENANT's clock by the server: the daily digest opens at `hour`,
nothing but a user-timed reminder is pushed in quiet hours (`quiet_start` > `quiet_end`
wraps midnight; equal = none). `poll_seconds` is only how often the bot asks —
a reminder is late by at most one poll, a duplicate is impossible (the ledger).
`briefing.opener: true` adds a one-line suggested message to overdue/follow-up pushes
(one LLM call each, ≤6 a user a day; ignored under `provider: rule`).
`provider: rule` = deterministic grammar parser, no key needed (tests, offline).
`server.internal_token` — REQUIRED (≥24 chars); every request must send it as
`X-Internal-Token` (the bot reads the same config and does). The server will not
start without it; `server.allow_unauthenticated: true` is the dev-only opt-out,
honored only on a loopback `host` (invariant 15).
Lookup: `--config PATH` (must exist) > `./config.yaml` > built-in defaults; unknown
keys are refused, never ignored. `relation-os init-config [PATH|-] [--docker]` writes
one from the packaged template (`relation_os/config.example.yaml`) with a fresh token.
Interpreter settings in the image (`PYTHONUNBUFFERED`) are not app config; the rule
"no env vars" is about relationOs settings.
config.yaml is gitignored territory — never commit keys; the template has none.
Rules: temperature ≤0.2; output must survive `_clean()` (strips
`<think>` blocks, markdown fences, stray prose). Prefer non-reasoning
models — this is pure structured extraction. Changing `PROMPT` requires
keeping the JSON schema identical or updating `extract()` parsing + tests
together.

## How to change this code (applies to EVERY edit, no exceptions)
Production-ready means the change would survive a Kotlin port and a 10k-entity
graph unchanged. Not "the test passes now".

- **Fix the root cause, never the symptom.** Before writing a line, state what
  the actual defect is — which function holds the wrong assumption, and why the
  current design let it happen. A special case bolted onto a caller because the
  callee is wrong is a patch, not a fix; fix the callee. If the same guard is
  needed in two places, the boundary is in the wrong place (see
  `extract.normalize_extraction` — ONE funnel, not a check per extractor).
- **Touch only the files the root cause lives in.** No drive-by refactors, no
  reformatting, no "while I was here". A diff that touches a file the bug does
  not live in must justify itself in the response.
- **Never invent a new path when one exists.** Extend the existing seam. Adding
  a second way to resolve a mention / write a fact / ask the user is how the
  invariants above rot — every one of them assumes a single path. Search for the
  existing mechanism first (`_resolve_mention`, `_extract`, `_park`,
  `normalize_event`, `clean_edge_attrs`, `_WIPE_ORDER`) and route through it.
- **SOLID, as it applies here:**
  - *SRP* — a function does one thing at one level of abstraction. Resolution
    does not write; writing does not resolve. That split is why invariant 3 holds.
  - *OCP* — new extractors/embedders/correctors/providers arrive by implementing
    the contract, never by adding an `if provider == …` to a call site.
  - *LSP* — every `Extractor`/`Embedder`/`Corrector` is substitutable; downstream
    code must not be able to tell which is in use (invariant 6). Tests run on the
    rule implementations precisely because that must be true.
  - *ISP* — contracts stay narrow (`embed(text)->list[float]` + `tag`). Do not
    widen a protocol to serve one caller; that caller wants its own helper.
  - *DIP* — the engine depends on the contracts in `extract.py`/`embed.py`, never
    on `llm_extract`/`GeminiEmbedder`. Construction lives in `config.py` alone.
- **Generic over the case in front of you, without over-building.** Solve the
  class of input, not the one transcript in the bug report — a rule keyed to one
  name, one phrasing, or one locale is a hardcode and will be rejected (see the
  stopword-list and `[a-z]`-tokenizer notes in the `er.py` row: both were the
  "works for my sample" version of a real fix). But do not build for a need that
  does not exist yet — the Roadmap section is the boundary.
- **Scale is a design constraint, not a later optimization.** Assume 10k
  entities and 100k facts. Every SQL is tenant-filtered and indexed; nothing
  serializes a whole graph; nothing is O(n) per mention when it can be O(1) via
  a snapshot (`er.Corpus` is built once per note per kind, once per contact
  import — never per mention).
- **Spend LLM tokens like they are the budget.** The graph slice is the contract:
  P-line + top-K(15) facts + 1-hop edges, ~250 tokens regardless of graph size.
  Prefer a deterministic computation over asking a model (invariant 11: dates are
  precomputed, traversal is BFS, the model only phrases). Do not add a prompt
  field, a context block, or a second LLM round-trip without saying in the
  response what it buys and what it costs. No LLM call inside the DB lock
  (invariant 16).
- **Test it properly, and say what you ran.** New behavior gets a pinning test
  that fails before the change and passes after; a bug fix gets a regression test
  reproducing the original input. Cover the boundary and the failure path, not
  just the happy one. Run `python -m pytest tests/ -q` and report the real result
  — if something fails or you skipped a step, say so plainly.
- **Schema changes are migrations.** Append `Migration(N+1, "what", fn)` to
  `db.MIGRATIONS`; never edit `SCHEMA` (the released v1 baseline) or a released
  step. A step runs inside a transaction — no `executescript`, no commit — and
  may move data as well as DDL. Pin it with a test that upgrades a file at
  version N and checks the rows survived.
- **Update `CLAUDE.md` in the same change** when behavior, a module's role, or an
  invariant moves. This file is the contract; a change that leaves it stale is
  unfinished.

## Testing conventions
- Every behavior claim in this file has a pinning test; new invariants
  need one too.
- Tests use `RuleExtractor` (deterministic) — never hit a network in tests;
  mock `LLMExtractor._call` only.
- In-memory DB (`db.connect(":memory:")`) per test.
- Upgrade tests seed old files with `tests.conftest.V1Engine` on a
  `v1_database` file, never the current `Engine` (see the db.py row).
- Tenants in tests are short keys (`make_engine("alice")`, `tenant_headers(42)`):
  `tests.conftest.identity` maps `"cli"` → `db.CLI_IDENTITY` and anything else
  → `telegram:<key>`. Server routes are called with their `/v1` path.
- `tests/test_messy_users.py` is the persona suite (multilingual, careless typist,
  sloppy LLM output, contact hoarder, restorer, shared-bot family, fat-finger admin,
  adversarial input, cross-timezone, the editor on a flaky connection — edits,
  retries, reused keys, erasing while requests are in flight, the keep-in-touch
  networker — dictated and one-tap touches, namesakes, backdating, hearsay, the
  forgetful keeper — reminders, snoozes, rhythms, dropped pushes, quiet hours, the
  reconnector — offered rhythms, follow-ups, openers): new
  messy-input classes go there. `_bot_on` runs the real bot against the real
  server (Telegram's own API calls are acknowledged, not sent).
- Never assert a relative-time direction ("in …"/"… ago") against a fixed
  calendar date — it is a time bomb that fails the day that date passes.

## Roadmap (do not build ahead of need)
- v1 complete: proactive pushes ship as `POST /due-briefings/claim` (dated facts,
  timed reminders, keep-in-touch nudges — leased in the ledger, acked by the bot)
  driven by the bot's `_briefing_loop`, timed per tenant by the server
  (`PushPolicy`), with `GET /due-briefings` + `/briefings` as the side-effect-free
  peek; plus rhythm offers, "ask how it went" follow-ups and an opt-in opener.
- v2: Kotlin port (Room/SQLDelight + MediaPipe LLM/embedder + WorkManager;
  watch = dumb capture terminal, briefings pre-pushed via Data Layer),
  multi-hop graph queries, stale-fact review screen
- Deliberately excluded from this repo: sync, sharing, photos, iOS
