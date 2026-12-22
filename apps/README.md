# relationOs apps

Clients of the server's `/v1` API — never a second engine. The graph, the
model calls and every decision (intent, identity, timing, dates, labels) stay
on the server; the apps render what its answers carry.

| Folder | What | Built with |
|---|---|---|
| `phone/` | The Android phone app: Today, People, Chat (tell or ask, typed or spoken), You, Week, Routines, Review | Flutter |
| `wear/` | The Wear OS app: talk, today, one-tap actions, a tile, a watch-face complication | Kotlin, Compose for Wear OS |
| `protocol/` | The watch ↔ phone contract (example messages both sides test against) | JSON |
| `speech/` | Android's speech recognizer, one source file both apps compile: words live on our own listening screen, never any audio | Kotlin |

```
watch ──Wearable Data Layer──▶ phone ──HTTPS /v1 (Bearer session)──▶ server
          (apps/protocol)        │  one outbox, one session
                                 └── WearRelayService wakes the app's one
                                     Flutter engine when the watch asks
```

## Phone (`phone/`)

```bash
cd apps/phone
flutter pub get
flutter analyze && flutter test
flutter run \
  --dart-define=RELATION_SERVER=https://relationos.example.com \
  --dart-define=GOOGLE_SERVER_CLIENT_ID=1234-abc.apps.googleusercontent.com \
  --dart-define=TELEGRAM_BOT=your_bot
```

| Define | |
|---|---|
| `RELATION_SERVER` | Required, and https, in a release build. A **test** build (debug or profile) without it asks for the server on its first screen and has no sign-in (below). |
| `GOOGLE_SERVER_CLIENT_ID` | The OAuth **web** client id your server lists in `auth.oidc_clients.google` (the ID token is minted for it). |
| `TELEGRAM_BOT` | Your bot's username: the You tab's "Link Telegram" opens `t.me/<bot>?start=link_<code>`; without it, the user copies `/link <code>` to the bot. |
| `RELATION_DEV_USER` | Test builds only: skip sign-in and send `X-User-Id` (works only against a loopback server with `allow_unauthenticated`). |

**Test build against your laptop** (no sign-in, no Google setup, no defines):

```bash
flutter build apk --profile --target-platform android-arm64   # ~25 MB: install this one
(cd ../wear && ./gradlew :app:assembleRelease)                # ~3 MB: the watch app beside it
```

`--profile` is the same app compiled and shrunk; a `--debug` APK is ~200 MB
because it carries three processors' engines and the uncompiled code. Shrinking
drops whatever nothing in the app refers to, so a resource only Android or Play
services looks up by name needs a `tools:keep` (see `res/raw/keep.xml`).

On the laptop, in `config.yaml`: `server.host: 0.0.0.0` and a
`server.internal_token` (`relation-os init-config` writes one), then
`relation-os serve` (or `docker compose up -d`, which publishes port 8321). The app's first screen asks for the laptop's address
(`192.168.1.5`, port 8321 unless you type one), that token, and whose memories
to open (`dev:me`, or `telegram:<id>` to share them with the bot — send the bot `/devices` to see yours). It connects
only once the server has answered, remembers it, and "Change" on the You tab
goes back to it. Plain http: use it on a network you trust. A release build has
none of this.

How it is put together (`lib/`):

- `core/api` — `ApiClient` (one `/v1` client: credential headers, one renew on
  a 401, errors mapped to `Offline`/`ServerBusy`/`Conflict`/`SignedOut`/`Refused`),
  `models.dart` (extension types over the server's JSON — no copying),
  `RelationApi` (one method per route).
- `core/auth` — `SessionCredential` (access token renewed before it lapses,
  one refresh at a time, the rotated refresh token stored in the platform
  keystore), `Account` (sign in with Google, sign out, the device's timezone
  sent once).
- `core/outbox` — every capture (typed or spoken) is saved on the device with
  its `Idempotency-Key` FIRST, then sent in order; offline, it waits and goes
  out by itself; a lost reply is resent under the same key and the server
  saves it once.
- `push/` — lock-screen notifications: the phone claims what is due, shows it,
  acknowledges it and sleeps on one alarm until the time the server named. No
  Google push service is involved. With the phone off or offline for three
  minutes, the Telegram bot sends it instead. A button on a notification is the
  same request the watch sends.
- `core/lock` — the app lock: your phone's own fingerprint or PIN.
- `features/*` — one folder per screen; every read is a `Loader`, every
  one-tap write `act()`, and a write bumps `Changes` so open screens reload.
- `wear/` — `WearRelay` (a watch request → the same API calls the screens
  make) and `WearBridge` (the channel to the Kotlin side).

The app computes no dates (pinned by a test that scans `lib/`): weekday labels,
distances ("in 2d"), the week's previous/next links all come from the server.

**The contract with the server** is pinned from both ends: `test/fixtures/*.json`
are real answers written by the server's own suite —

```bash
python -m tests.test_app_contract      # regenerate after a deliberate API change
python -m pytest tests/test_app_contract.py   # fails when an answer's shape drifts
```

— and the Dart tests read every getter of every fixture.

## Watch (`wear/`)

```bash
cd apps/wear
echo "sdk.dir=$ANDROID_HOME" > local.properties
./gradlew :protocol:test :app:testDebugUnitTest :app:lintDebug :app:assembleDebug
```

- `protocol/` — a pure-JVM module: the messages (`Messages.kt`), their one
  JSON spelling (`Wire`), and the `Courier` — the watch's outbox: anything
  said is kept on the watch first and handed to the phone in the order it was
  said; a one-tap action is never kept (it acts on what the wrist showed a
  moment ago). Tested against `apps/protocol/v1`.
- `app/` — `PhoneLink` (the Data Layer: a request to the node with the
  `relationos_phone` capability, the reply matched by id), `TodayStore` (the
  last today, so the screen and the tile show it with the phone away),
  `PhoneListenerService` (replies, today and the phone coming back in reach —
  even with the app closed), `WatchModel`, the screens (`ui/`), `TodayTile` and
  `TodayComplication` (the watch face: how many things today holds, or the first).

The watch holds no graph and no credential, and has no INTERNET permission.
The phone and the watch share the applicationId `app.relationos` and must be
signed with the same key — the Data Layer connects nothing else.

## Release signing

Both apps are signed with one key, which only you hold. Make it once, and keep
a copy somewhere safe: an app signed with another key cannot update this one.

```bash
cd apps
keytool -genkeypair -v -keystore release.jks -alias relationos \
  -keyalg RSA -keysize 4096 -validity 10000
cat > key.properties <<'EOF'
storeFile=release.jks
storePassword=<the password you chose>
keyAlias=relationos
keyPassword=<the same one>
EOF
```

Both files are git-ignored. Release builds of the phone and the watch then use
that key (`signing.gradle`); without it they fall back to the debug key and say
so — fine for your own devices, refused by a store. Google sign-in needs the
key's SHA-1 on its Android client id (`keytool -list -v -keystore release.jks`;
with Play App Signing, the one the Play Console shows). In the Play Console the
watch and phone files need different version codes.

## Tests on GitHub

`.github/workflows/tests.yml` runs the server's, the phone's and the watch's
suites on every push and pull request.

## Not built

iOS, a standalone (LTE) watch.
