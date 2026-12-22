# The watch ↔ phone protocol (v1)

The Wear OS app holds no graph and no credential: it talks only to the phone
over the Wearable Data Layer, and the phone relays to the server's `/v1` with
its own session. This folder is the contract between the two — example
messages that **both sides test against**: `apps/phone/test/wear_relay_test.dart`
(the phone's relay answers in these shapes) and `apps/wear/protocol`'s tests
(the watch reads and writes them).

| Path | Direction | Carries |
|---|---|---|
| `/relationos/v1/request` | watch → phone (MessageClient) | one `request_*.json` |
| `/relationos/v1/reply` | phone → watch (MessageClient) | one `reply_*.json`, same `id` |
| `/relationos/v1/today` | phone → watch (DataItem, key `json`) | `today.json` |

**Requests.** `id` is made by the watch when the user acts (`wear:` + 128
random bits) and is the request's Idempotency-Key at the server, so a watch
that resends after a lost reply is saved once. `op`:

- `say {text}` — anything spoken (the watch's own speech-to-text); the server
  decides whether it is a note, a correction, a question or small talk. The
  phone puts it in its outbox: offline at the phone means *kept*, not lost.
- `done {fact_id, series}` · `snooze {fact_id, by: "1h"|"tomorrow"}` ·
  `touch {entity_id, channel}` · `quiet {entity_id, days}` ·
  `select {reference_id, candidate_id|null}` (null = someone new) ·
  `refresh {}` (publish today again).
- `show {what: "todos"|"week"|"routines"|"people"|"things"}` — a list read for
  the wrist, answered `done` with the server's rows as `lines`, whatever a tap can
  finish now as `offers`, and whoever a tap can open as `entries`. Reads nothing
  into it: which rows may be ticked is the phone screens' own rule.
- `card {entity_id}` — one person's or thing's page: `message` is the name, `lines`
  the briefing, last touch, rhythm, contacts (a thing's ties instead), `offers` the
  open to-dos about them.
- A phone older than an op or a list answers `refused`.

**Replies.** `status`: `done` (written or answered), `ask` (the note waits on
`question` — nothing saved until the user picks), `kept` (in the phone's
outbox), `offline` (a one-tap action the server could not be reached for —
not kept: the watch says so), `refused` (the server said no; `message` says
why), `signed_out` (open the phone app). `lines` are the receipt rows, `offers`
the finished-to-do offers, `entries` the people or things to open with `card`
(absent from an older phone: none), `answer` a question's answer — all text the server
wrote; the watch computes nothing.

**Today** is what the phone's Today screen shows, cut to the wrist: `items`
(`kind` reminder | meeting | reach | date | suggest, the server's `lead`, the
briefing `lines`, the `fact_id` a reminder's buttons act on, `repeats`),
`entity_id` whose page `card` opens (null for the user's own things),
`questions` (waiting "which X?"s), `waiting` (notes still in the phone's
outbox) and `signed_in`. The phone republishes it after every change; a
DataItem reaches the watch whenever the two next connect.

A change that breaks a field is a `v2` path beside this one, never an edit here.
