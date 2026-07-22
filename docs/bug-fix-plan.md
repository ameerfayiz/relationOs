# relationOs — Stress-Run Fix Plan (Telegram trace, 2026-07-19)

Source: live Telegram stress run of 2026-07-19 (~35 messages, LLM extractor),
audited against CLAUDE.md invariants. 11 bugs (B1–B11) collapse into 5
architectural fixes (ARCH-1…5). All 420 tests green at time of audit.

**Discipline (same as the conversation-memory fix that shipped 2026-07-19):**
every phase starts with a test that recreates the *exact* trace failure and
fails against current code, then the fix, then the full suite. No fix lands
without its failing test having been observed to fail first.

**Test conventions (CLAUDE.md):** `RuleExtractor` or a mocked
`LLMExtractor._call` returning the JSON the live model plausibly emitted
(reconstructed from the trace) — never a network call; in-memory DB per test;
every fixed behavior gets a pinning test.

**Token budget policy:** every context/prompt addition in this plan is
precomputed server-side and bounded; the running total across all phases is
≤ ~10 tokens per fact line + ~10 tokens of prompt header. No new LLM calls
are introduced anywhere in this plan.

**Ordering rationale:** finish the temporal work already shipped (smallest,
highest confidence), then the data-safety fix (a silent wrong retraction is
the worst failure class in an append-only graph), then retrieval correctness,
then the extraction boundary (largest lift), then UX honesty. Phases are
independent; ship each as its own commit.

---

## Traceability

| Bug | Trace symptom | Phase |
|---|---|---|
| B2 | "since it is now 5:30 PM" (real: 1:29 PM); "this morning" mislabel | 1 |
| B3 | "reports to arjun actually" silently retracted "Is a client of Arjun" | 2 |
| B4 | "Who else was at beach" → "no information" while the fact exists | 3 |
| B1 | Aliased phantom "Arjun's daughter" in every later Arjun ask | 4 |
| B5 | "surgery … next." → invented `@2026-07-20` | 4 |
| B7 | "shootu" stored as fact text, never an alias | 4 |
| B11 | "Met another Arjun" stored verbatim; novelty marker in fact text | 4 |
| B8 | "saved 0 fact(s):" render; activity judged unsavable | 4 (prompt) + 5 (render) |
| B6 | Scarf gift invisible in save ack; junk "has a birthday" fact | 5 |
| B9 | Name correction showed no 🚫 supersession line | 5 |
| B10 | Two Arjuns, answers say bare "Arjun" | 5 |

Out of scope (model-quality, not architecture): the live model attributing
"met another Arjun at the gym" to the new Arjun instead of SELF (extraction
attribution), and its judgment call that "heading into shopping now" was
small talk — both get prompt nudges in Phase 4/5 but no engine mechanism.

---

## Phase 1 — ARCH-2: precomputed clock in synthesis (B2)

**Files:** `relation_os/answer.py` (PROMPT header, `_fact_line`),
`relation_os/cli.py` (slice line), `relation_os/engine.py` (age helper).

**Bug (reproduced):** asked "And how long ago was the mall thing?", the model
answered "about four hours ago, since it is now 5:30 PM" — real time 1:29 PM.
Root cause is in the temporal fix we shipped: fact lines carry saved stamps,
but the prompt header has only `Today's date` — no current time. Invariant 11
("never let the model do date arithmetic") is enforced at extraction via
`date_anchors` but has no synthesis-side equivalent, so the model was forced
to compute NOW − 13:28 with no NOW and fabricated one. Same root explains the
"this morning" mislabel of a 1:16 PM fact.

**Fix (the `date_anchors` principle applied to the read path):**
- PROMPT header: `Today's date: {date}` → `Now: {date} {time} ({weekday})`,
  values from `Engine.today_date()` + a tenant-tz `HH:MM` (reuse
  `local_stamp` machinery). ~6 tokens.
- Precomputed age per fact line: `_fact_line` (and the slice renderer in
  `cli.py`, same helper) appends a coarse bucket the model can copy —
  `(just now | Nm ago | Nh ago | Nd ago)` — computed server-side from
  `now − created_at`. One shared `age_phrase(now_ts, created_at)` helper on
  Engine, next to `local_stamp`. ~3 tokens/fact.
- PROMPT rules: "Never compute a time, date, or duration: the Now header and
  each line's (…ago) age are precomputed — copy the listed value. Morning =
  before 12:00, afternoon = 12:00–17:00, evening = after 17:00, judged by the
  stamp." (The buckets kill the "1:16 PM is morning" class.)
- `date_prox` scoring and all pinned math constants untouched — display only.

**Tests (`tests/test_conversation_context.py` additions + one unit file):**
1. *Exact case (fails first):* rebuild the mall exchange, ask "how long ago
   was the mall thing?" — the captured prompt must contain a `Now:` line with
   the tenant-tz clock and the mall fact line must carry an `(…ago)` token.
2. Unit-pin `age_phrase` buckets incl. tz boundary (Asia/Kolkata) and the
   day rollover.
3. Prompt-pin the "copy the listed value" rule (extend
   `test_prompt_demands_brief_plain_answers` pattern).

---

## Phase 2 — ARCH-3: relation-aware correction — structure vetoes the cosine (B3)

**Files:** `relation_os/extract.py` (vocabulary helper),
`relation_os/correct.py` (both correctors).

**Bug (reproduced):** "Rahul Reports to arjun actually" auto-retracted
"[Rahul] Is a client of Arjun". `client_of` and `reports_to` are distinct,
coexisting relations (client_of is documented multi-valued); "actually" was
additive. The corrector's decision is a single text-cosine scalar — two short
strings sharing "…to/of Arjun" cleared T_RETRACT (hash 0.45) — and the
structured relation vocabulary the system already holds never reaches the
retract decision. The follow-up answer then claimed both ("reports to Arjun
and is also his client"), i.e. inconsistent state.

**Fix (the ER lesson — layered structural ∪ evidential — ported to
corrections):**
- `extract.asserted_relation(text) -> str | None`: detect a recognized
  relation in a claim text via the existing `_REL_LOOKUP` tokens (single
  source of truth; no hand-kept list). Lives in extract.py because
  functional-ness and relation identity are vocabulary properties.
- Structural gate in `RuleCorrector` (and applied to `LLMCorrector`'s
  selected targets — grounding the model's choice, defense in depth): if the
  new claim and a candidate stored fact assert *recognized but different*
  relations, that pair is **vetoed** for auto-retract regardless of cosine —
  the correction lands as an additive assertion. Same relation, or one/none
  detected → existing cosine math unchanged. FUNCTIONAL_RELATIONS slot
  supersession (works_at vs works_at) is untouched — that path already keys
  on the *same* relation.
- No new decision path: the gate is a filter on the existing candidate list,
  exactly where MARGIN_BITS filters ER matches.

**Tests (new `tests/test_relation_veto.py`):**
1. *Exact case (fails first):* seed `[Rahul] Is a client of Arjun` via mocked
   `_call` JSON from the trace; correct with "Rahul reports to arjun
   actually" → the client fact **stays active**, `reports_to` is asserted,
   nothing enters pending_retractions for that pair.
2. *No-regression control:* "actually he just moved to Zoho" against a stored
   works_at fact/edge still supersedes (same functional slot).
3. Unit-pin `asserted_relation` on a handful of RELATIONS synonyms + a
   no-relation sentence → None.

---

## Phase 3 — ARCH-4: additive context — a person anchor narrows, never suppresses (B4)

**Files:** `relation_os/answer.py` (`Synthesizer.context`).

**Bug (reproduced):** "Who else was at beach" → "I don't have any
information" while `[me] Went to the beach with Disha and Arjun @2026-07-18`
sat in the graph. The question detected the `beach` entity; the extractor had
emitted no `attended`/`located_in` edge for that note, so slice(beach) +
`_same_moment` (which seeds only from the sliced pids' facts/edges) found
nothing — and the people-branch of `context()` is **mutually exclusive** with
content RRF, where FTS on "beach" trivially finds the fact. An orphan/thin
entity short-circuits to "no information". Hit twice in the trace.

**Fix:**
- The people branch becomes a union: after slices + graph lines +
  same-moment, run `eng.ask(question, top=GLOBAL_TOP_K)` and append (under a
  `# also relevant:` marker) lines whose F-id is not already present,
  rendered via `_fact_line`, capped at a new `AUGMENT_TOP_K = 4`.
  Deterministic, always-on (a conditional "only when thin" adds a mode the
  user can't predict); dedupe keeps rich-slice questions near-zero-cost.
  ≤ ~60 tokens worst case.
- `_same_moment` unchanged — it remains the precise instrument; RRF is the
  guarantee that a fact present in the graph is reachable from any anchor.

**Tests (`tests/test_answer.py` additions):**
1. *Exact case (fails first):* mocked `_call` JSON reproducing the beach note
   (entities beach/Disha/Arjun/Rahul, the me-fact, the client edge, **no**
   beach edges); `context("Who else was at beach", [(beach_id, "beach")])`
   must contain "Went to the beach with Disha and Arjun".
2. Dedupe pin: a fact already in a slice is not repeated by the augment
   block.
3. Existing same-moment tests stay green (they now have two routes to the
   same line — assertions are substring-based, unaffected).

---

## Phase 4 — ARCH-1: one extraction-normalization boundary (B1, B5, B7, B11 + B8 prompt)

**Files:** `relation_os/extract.py` (`normalize_extraction`, shared role-ref
regex), `relation_os/engine.py` (`_extract` funnels through it; `_ROLE_REF`
becomes the shared import), `relation_os/llm_extract.py` (prompt nudges).

**Bug family (reproduced):** the `Extraction` contract is trusted once typed,
but its hygiene guards are scattered and path-specific — `alias=False` lives
only in `_materialize_role_endpoint`, possessive-edge recovery only in
llm_extract, `normalize_event` validates date *shape* but not *licensing*.
So: the live model emitted "Arjun's daughter" as a top-level entity and it
was created **with alias tokens** (B1 — it then rivals every "Arjun" mention
forever and is offered as a referent for "he"); "surgery for his knee next."
gained an invented `@2026-07-20` that synthesis repeated as "tomorrow" (B5 —
permanent in an append-only graph); "everyone calls the photographer sahal
'shootu'" stored the nickname as fact text, so "shootu" resolves to nobody
(B7); "Met another Arjun" persisted its novelty marker verbatim (B11).

**Fix (one boundary, invariant-11 style — model output never reaches storage
unfiltered):** `normalize_extraction(ext, transcript, note_ts, tz) ->
Extraction`, called from `Engine._extract` so *every* extractor and every
write path (notes, corrections, reference-select re-extraction) passes
through it. Guards, each deterministic:

- **(B1) Role-phrase entity demotion.** An entity mention matching the role
  regex ("<base>'s <role>" where `role_relation` recognizes the role) is
  removed from `entities`/`aliases`. Facts/edges still reference the phrase,
  and the *existing* `_analyze_references` machinery
  (`_role_candidates` / `_materialize_role_endpoint`) handles it — anonymous
  holder, `alias=False`, correct edge. No new path: the top-level mention
  merely stops pre-empting the path built for exactly this. The regex is
  hoisted to extract.py as the single source; engine imports it. This is the
  fix `tests/test_role_placeholder.py` (WIP) anticipates — it must go green
  in this phase.
- **(B5) Date licensing.** `event_date` survives only when the transcript
  carries evidence for a date: an explicit form (ISO, `d/m`, month names) or
  a *complete* relative phrase (today/tomorrow/yesterday, `last|next` +
  weekday/week/month/year, a bare weekday). A dangling "next" with no unit
  licenses nothing → NULL, which is what invariant 11 already demands for
  unparseable dates — extended to unlicensed ones. Conservative by
  construction: strip only when *no* evidence exists ("met arjun today"
  keeps its date; "bday is march 3" keeps its date).
- **(B7) Nickname backstop.** A deterministic `calls <name> "<nick>"` /
  `call her <nick>` recovery into `aliases` (prompt stays primary; this
  catches the L4 miss the trace showed). Quoted-string capture only — never
  a guessed variant.
- **(B11) Novelty-marker hygiene.** `_NEW_PREFIX` (already applied to
  mentions) is also stripped from fact/participant text so "another X" never
  persists verbatim.
- **(B8, prompt half) llm_extract PROMPT nudge:** present-tense first-person
  activity statements ("heading into shopping now") are `evt`/`int` facts,
  not small talk.

**Tests (new `tests/test_extraction_boundary.py` + WIP file goes green):**
1. *Exact case B1 (fails first):* mocked `_call` returning the trace's note-3
   JSON (entity "Arjun's daughter" + facts + parent edge). After ingest:
   `detect_people("who is arjun")` finds only Arjun; no `alias_token` row
   carries the daughter's tokens; a later "Which Arjun?" slate (second Arjun
   introduced) contains exactly the two real Arjuns.
2. *Exact case B5 (fails first):* note-3 JSON with `event_date: 2026-07-20`
   on the surgery fact and `2026-07-19` on "met today" — post-ingest the
   surgery fact's event_date is NULL, met-today keeps its date.
3. *Exact case B7 (fails first):* shootu JSON with empty `aliases` — after
   ingest, `er.resolve("shootu", …)` finds photographer-Sahal.
4. B11: "met another Sahal" fact text stores without the marker; the
   existing `is_new` parking behavior is unchanged (control assertion).
5. Contract test: `normalize_extraction` is pure (no DB, no network) and
   idempotent — normalizing twice equals once.

---

## Phase 5 — ARCH-5: the save-ack is a write-receipt; namesakes disambiguate in prose (B6, B8 render, B9, B10)

**Files:** `relation_os/server.py` (`_note_response`),
`relation_os/telegram_bot.py` (ack render), `relation_os/answer.py`
(PROMPT rule).

**Bug (reproduced):** "Got disha a silk scarf for the birthday" ack'd as
`saved 1 fact(s): [Disha] has a birthday` — the gift row (which the later
birthday answer proved existed) was invisible, so a saved gift *looked* lost
(B6). "Heading into shopping now" rendered the mocked-in-CLAUDE.md
"saved 0 fact(s):" (B8). The aamir name correction showed no 🚫 line —
supersession either failed or was invisible (B9). With two Arjuns in
context, answers said bare "Arjun" (B10).

**Fix:**
- `_note_response` reports the **full write set** of the note — facts (as
  now) plus gifts, edges, contacts, and aliases written under that
  `source_note_id` (all carry provenance already; this is a read of what
  invariant 2 guarantees). The bot renders a receipt: `🎁 gift`, `↔ edge`,
  `✎ alias` lines. An empty write set renders "nothing worth saving from
  that" — never "saved 0 fact(s):".
- B9: pin the exact aamir/ameer correction text against `RuleCorrector`
  (hash cosine on the shared tokens must supersede `name is Ameer`); the
  receipt work makes any future silent miss visible as a missing 🚫 line.
- B10: PROMPT rule — when the context holds ≥2 entities sharing a
  canonical name, qualify each mention with its distinguishing fact
  ("Arjun — the one with the knee surgery"), the prose twin of
  `describe_entity`. ~15 prompt tokens, no per-fact cost.

**Tests:**
1. *Exact case B6 (fails first):* mocked `_call` with the scarf gift JSON —
   the `/notes` response and bot ack must name the gift.
2. B8: empty extraction → response renders the nothing-to-save phrasing;
   pinned in the bot test suite next to the parking-phrasing pin.
3. B9: correction fixture — old name fact flips stale, response carries the
   retraction, bot renders 🚫.
4. B10: prompt-pin the namesake rule; synthesis fixture with two Arjuns
   asserts the rule text is present in the prompt (model behavior itself is
   not unit-testable offline — the rule is the contract).

---

## Definition of done (every phase)

1. The exact-case test exists, was observed to **fail** against pre-fix code,
   and passes after.
2. `python -m pytest tests/ -q` fully green — no pinned constant, slice
   format, or lock-hygiene test weakened to get there.
3. CLAUDE.md module-map rows updated in the same commit (extract.py gains the
   boundary sentence; answer.py gains the clock/augment sentences; correct.py
   gains the veto sentence) — every behavior claim keeps a pinning test.
4. No new LLM calls, no new config keys, no schema migrations (Phase 1–5
   touch no tables; conversation_turn from the shipped fix is unchanged).
5. Token deltas stay within the budget stated per phase; the `_log_llm_input`
   line in the server log is the observable check during manual retest.

## Manual retest script (post-ship, live bot)

Replay the failing trace lines verbatim and compare:
1. "And how long ago was the mall thing?" → cites the real clock, no
   invented "now".
2. "Rahul reports to arjun actually" → ✅ only, **no** 🚫 forgot line;
   "how is rahul connected" mentions both client and reports-to.
3. "Who else was at beach" → names Disha, Arjun (and Rahul if recorded).
4. "Met arjun today, his daughter got into med school…" (fresh tenant) →
   follow-up "he's allergic to peanuts" ask lists **one** Arjun candidate,
   no "Arjun's daughter" button; "surgery … next." saves with no date.
5. "Everyone calls the photographer sahal 'shootu'" → ✎ alias receipt;
   "/note shootu called me" resolves to photographer-Sahal.
6. "Got disha a silk scarf for the birthday" → 🎁 receipt line.
