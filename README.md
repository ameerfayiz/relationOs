# Second Brain — Core Engine MVP

Working, tested implementation of the design doc's pipeline. Pure Python,
one dependency (`jellyfish`), single SQLite file. This is the engine you
port to Kotlin for the Android/Wear app — every module maps 1:1.

## Run

```bash
pip install jellyfish pyyaml fastapi uvicorn pytest httpx
cp config.example.yaml config.yaml   # all settings + API keys (no env vars)
python -m secondbrain.server         # HTTP API on :8321
python -m secondbrain.telegram_bot   # needs telegram.bot_token; empty allowed_user_ids = allow all
# bot: each Telegram sender gets an isolated graph (X-Telegram-User-Id);
#      send text OR voice notes (whisper-large-v3-turbo via Groq) to save;
#      send a photo captioned with the person's name to attach it;
#      "/photo Arjun" or "show me picture of Arjun" to get it back;
#      end any message with "?" and the LLM answers by reasoning over the graph:
#      "What gift should I get Arjun?" -> grounded in pens + surgery + daughter
python -m pytest tests/            # must stay green

python -m secondbrain.cli note  "person: Arjun; alias: AJ; int: fountain pens"
python -m secondbrain.cli note  "person: Arjoon; loop: ask about surgery @2026-08-15"
#   -> CONFIRM? 'Arjoon' == person#1 (P=0.65)      gray zone, never silent-merges
python -m secondbrain.cli confirm 2 1
python -m secondbrain.cli brief Arjun              # loop-weighted top-3 briefing
python -m secondbrain.cli ask   "pens"             # BM25 + vector, RRF-fused
python -m secondbrain.cli slice AJ                 # ~15-token/line LLM context
```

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

## Kotlin port map

- `db.py` → Room/SQLDelight + FTS5 (bundled SQLite), vec blobs as ByteArray
- `er.py` → same math; JW + Metaphone are ~80 lines of Kotlin or Apache Commons Text
- `engine.py` → plain Kotlin class, WorkManager job for async ingest
- `extract` → MediaPipe LLM Inference API (Gemma), JSON-schema constrained
- `embed` → MediaPipe text embedder / LiteRT model

## Non-obvious behaviors the tests pin down

- Gray-zone (0.55–0.90) never auto-merges; `merge_person` is user-triggered.
- Resolved loops drop out of briefings but stay in the graph (provenance).
- Recency term is exactly 0.5 at 45 days (`test_recency_decay`).
- Briefings hard-cap at 3.
