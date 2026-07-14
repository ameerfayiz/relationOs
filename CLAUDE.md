# CLAUDE.md — Second Brain (voice-first personal CRM)

## What this is
Local-first "second brain": user speaks facts about people they know
("met Arjun, daughter got into med school, surgery next month"), engine
extracts entities into a relationship graph, and proactively surfaces
briefings (top-3 facts + open loops) before the user meets that person
again. This repo is the **core engine** — a reference implementation to be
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
| `db.py` | 3 | Schema. Single SQLite file: person/alias/fact/edge/note + FTS5 + fact_vec + er_log |
| `er.py` | 5 | Entity resolution: blocking → logistic score → match/confirm/new |
| `engine.py` | 6,7 | Ingest, RRF retrieval, briefing ranker, merge, loop resolution |
| `extract.py` | 4 | `Extraction` contract + `RuleExtractor` (deterministic grammar, used in tests) |
| `llm_extract.py` | 4 | `LLMExtractor`: Anthropic or Groq, env-configured, drop-in for RuleExtractor |
| `embed.py` | 2 | `embed(text)->list[float]` contract + hashing embedder |
| `cli.py` | 11 | CLI + slice serializer (line format below) |
| `config.py` | — | YAML config loader + extractor factory. Single source of truth; env vars are forbidden |
| `server.py` | — | FastAPI over the engine. **The server process is the only writer** of the DB file; all clients go through HTTP. Lock-serialized single connection |
| `telegram_bot.py` | — | stdlib long-polling bot; auth = telegram.allowed_user_ids allowlist. Text/voice = note; photo+caption = attach to person; /ask /brief /photo /people /confirm /done; "picture of X" natural ask; text ending "?" → /answer synthesis; /note forces ingest |
| `answer.py` | 11 | Synthesis: question → person detection (alias JW≥0.93 or JW≥0.85+phonetic) → slice context (≤3 people, RRF top-8 fallback + edges of retrieved people) → same-moment enrichment (sibling facts via shared source_note_id) → grounded LLM answer |
| `llm.py` | — | Shared LLMClient (Anthropic/Groq completion); used by llm_extract and answer |
| `stt.py` | — | Speech-to-text contract `transcribe(bytes, filename)->str` + GroqTranscriber (whisper-large-v3-turbo) + shared stdlib multipart encoder |

## Invariants — do not break
1. **Append-only facts.** Facts are never rewritten or deleted; only
   `status` flips (active|resolved|stale). History is the product.
2. **Provenance.** Every fact keeps `source_note_id`; notes are never
   deleted. "Why does it think this?" must always be answerable.
   Media rows keep both `local_path` (local-first source of truth) and
   `tg_file_id` (zero-bandwidth Telegram resend — an optimization, never
   the only copy).
3. **Never silent-merge in the gray zone.** ER decisions: P≥0.90 auto-merge,
   0.55–0.90 requires user confirmation (`merge_person`), <0.55 new person.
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

## Math constants (change only with justification + test update)
- ER: `z = 3.0·s_name + 1.5·s_phon + 2.0·s_ctx − 3.5`; thresholds 0.90 / 0.55
  - s_name = Jaro-Winkler vs best alias; s_phon = Metaphone match;
    s_ctx = cosine(note vec, centroid of person's fact vecs)
- Retrieval: RRF with k=60 over {FTS5 BM25 top-20, cosine top-20};
  person-scoped pre-filter when the query names a resolved person
- Briefing: `score = 3.0·is_loop + 1.0·e^(−λΔt) + 2.0·date_prox + 0.5·importance`
  - λ = ln2/45 (45-day recency half-life), date_prox = e^(−|days|/14)
  - pinned by `test_recency_decay_halves_at_45_days`
- Embeddings: 256-dim, L2-normalized (`EMBED_DIM` in db.py is the only knob)

## Graph slice line format (§11) — token-lean LLM context
```
P<id> name | a:alias1,alias2 | i:importance
F<id> P<id> <yymmdd> <cat> text [@yyyy-mm-dd [hh:mm]] [!loop]
E P<id>(name) <relation> P<id>(name)
```
Categories: fam wrk hea int pre evt. Whole-graph serialization is
forbidden; LLM calls get `slice(person)` = P-line + top-K(15) ranked facts
+ 1-hop edges (~250 tokens regardless of graph size). Synthesis (`/answer`)
is the consumer: slices in, grounded natural-language answer out. The
synthesis prompt forbids inventing facts; keep that rule if editing PROMPT.
In server.py the LLM call happens OUTSIDE the db lock — keep it that way.

## Config (config.yaml — the ONLY config source, no env vars)
```yaml
db:       {path: secondbrain.db}
llm:      {provider: rule|anthropic|groq, model: null, anthropic_api_key: "", groq_api_key: ""}
server:   {host: 127.0.0.1, port: 8321}
telegram: {bot_token: "", allowed_user_ids: [], server_url: http://127.0.0.1:8321, poll_timeout: 30}
```
`stt` uses `llm.groq_api_key` (whisper-large-v3-turbo runs on Groq).
`provider: rule` = deterministic grammar parser, no key needed (tests, offline).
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
