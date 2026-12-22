import 'dart:async';
import 'dart:io';

import 'package:flutter_timezone/flutter_timezone.dart';
import 'package:material_ui/material_ui.dart';
import 'package:path_provider/path_provider.dart';

import 'app/app.dart';
import 'app/config.dart';
import 'app/services.dart';
import 'core/api/api_client.dart';
import 'core/api/credential.dart';
import 'core/api/relation_api.dart';
import 'core/auth/account.dart';
import 'core/auth/dev_server.dart';
import 'core/auth/id_token.dart';
import 'core/auth/secret_store.dart';
import 'core/auth/session.dart';
import 'core/changes.dart';
import 'core/outbox/outbox.dart';
import 'core/outbox/send.dart';
import 'features/talk/composer.dart';
import 'features/talk/dictation.dart';
import 'features/you/files.dart';
import 'wear/bridge.dart';
import 'wear/relay.dart';

/// The composition root: the one place objects are built and wired. Every
/// other file depends on the contracts these satisfy.
///
/// The same entrypoint runs in two ways and builds the same objects both
/// times: with the app on screen, and headless when the watch wakes the
/// phone (`WearRelayService` starts the shared engine without an activity).
/// One engine means one outbox file and one session — never two writers.
Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  final config = AppConfig.fromEnvironment();
  final files = await getApplicationSupportDirectory();

  final server = config.server;
  final dev = server == null ? DevServer(store: SecureSecretStore()) : null;
  final anonymous = ApiClient.following(() => server ?? dev!.server,
      credential: const NoCredential());
  final session = dev == null && config.devUser == null
      ? SessionCredential(store: SecureSecretStore(), anonymous: anonymous)
      : null;
  final Credential credential = dev ?? session ?? DevCredential(config.devUser!);
  final api = RelationApi(anonymous.withCredential(credential));

  final changes = Changes();
  final outbox = Outbox(
    store: FileOutboxStore(File('${files.path}/outbox.json')),
    send: (capture) => sendCapture(api, capture),
    onDelivered: (_, _) => changes.bump(),
  );
  final account = Account(
    api: api,
    anonymous: anonymous,
    session: session,
    dev: dev,
    idTokens: config.googleClientId == null ? null : GoogleIdTokenSource(config.googleClientId!),
    deviceTimezone: () async => (await FlutterTimezone.getLocalTimezone()).identifier,
  );
  account.addListener(() {
    if (account.state == AccountState.signedIn) outbox.resume();
  });

  await outbox.load();
  runApp(Services(
    api: api,
    account: account,
    outbox: outbox,
    changes: changes,
    dictation: const SystemDictation(),
    composer: Composer(),
    files: const DeviceFiles(),
    telegramBot: config.telegramBot,
    child: const RelationApp(),
  ));
  await account.start();
  await WearBridge(relay: WearRelay(api: api, outbox: outbox), account: account,
      changes: changes).attach();
  unawaited(outbox.drain());
}
