import 'package:material_ui/material_ui.dart';

import '../core/api/relation_api.dart';
import '../core/auth/account.dart';
import '../core/changes.dart';
import '../core/lock/app_lock.dart';
import '../core/outbox/outbox.dart';
import '../features/people/camera.dart';
import '../features/talk/composer.dart';
import '../features/talk/dictation.dart';
import '../features/you/files.dart';
import '../push/pushes.dart';

/// Everything a screen may use, built once by the composition root
/// (`main.dart`) and found with [Services.of]. Screens depend on these
/// objects, never construct them — a test hands in fakes the same way.
class Services extends InheritedWidget {
  const Services({
    super.key,
    required this.api,
    required this.account,
    required this.outbox,
    required this.changes,
    required this.dictation,
    required this.composer,
    required this.files,
    required this.camera,
    required this.pushes,
    required this.lock,
    this.telegramBot,
    required super.child,
  });

  final RelationApi api;
  final Account account;
  final Outbox outbox;
  final Changes changes;
  final Dictation dictation;
  final Composer composer;
  final Files files;
  final Camera camera;
  final Pushes pushes;
  final AppLock lock;

  /// The Telegram bot's username, for the account-linking deep link
  /// (`t.me/<bot>?start=link_<code>`); null = the user sends the bot the code.
  final String? telegramBot;

  static Services of(BuildContext context) {
    final s = context.dependOnInheritedWidgetOfExactType<Services>();
    assert(s != null, 'no Services above this widget');
    return s!;
  }

  @override
  bool updateShouldNotify(Services old) =>
      api != old.api || account != old.account || outbox != old.outbox ||
      changes != old.changes || dictation != old.dictation ||
      composer != old.composer || files != old.files || camera != old.camera ||
      pushes != old.pushes || lock != old.lock;
}
