import 'dart:async';
import 'dart:convert';

import 'package:flutter/services.dart';

import '../core/api/api_client.dart';

/// A button on a notification: [request] is what the watch would send for the
/// same tap (`apps/protocol`), so there is one meaning of "done" everywhere.
final class PushAction {
  const PushAction(this.label, this.request);

  final String label;
  final Json request;

  Json toJson() => {'label': label, 'request': request};

  static PushAction fromJson(Json j) =>
      PushAction(j['label']! as String, j['request']! as Json);
}

/// One notification, whole: Android hands it back with a tap, so an action
/// works after the app was closed and forgot it.
final class PushNote {
  const PushNote({required this.tag, required this.title, this.lines = const [],
      this.timed = false, this.actions = const [], this.entityId, this.entity});

  /// The same push shown twice replaces itself.
  final String tag;
  final String title;
  final List<String> lines;

  /// Something the user set a time for: it may make a sound. A nudge does not.
  final bool timed;
  final List<PushAction> actions;

  /// Whom a tap opens; null opens Today.
  final int? entityId;
  final String? entity;

  /// The same note, saying what came of a tap.
  PushNote saying(String message) => PushNote(tag: tag, title: title, lines: [message],
      timed: timed, actions: actions, entityId: entityId, entity: entity);

  Json toJson() => {
        'tag': tag, 'title': title, 'lines': lines, 'timed': timed,
        'actions': [for (final a in actions) a.toJson()],
        'entity_id': entityId, 'entity': entity,
      };

  static PushNote fromJson(Json j) => PushNote(
        tag: j['tag']! as String,
        title: j['title']! as String,
        lines: [for (final l in j['lines']! as List<Object?>) l! as String],
        timed: j['timed'] == true,
        actions: [for (final a in j['actions']! as List<Object?>) PushAction.fromJson(a! as Json)],
        entityId: (j['entity_id'] as num?)?.toInt(),
        entity: j['entity'] as String?,
      );
}

/// What the phone may do: show notifications at all, and wake to the minute.
typedef PushRights = ({bool show, bool exact});

/// The phone's notification tray and alarm clock.
abstract interface class PushTray {
  /// Whoever is told about taps and wake-ups.
  Future<void> attach({required Future<void> Function() onWake,
      required Future<void> Function(PushNote note, int action) onAction,
      required void Function(PushNote note) onOpen});

  Future<PushRights> rights();

  /// Ask the user; answers what they allowed.
  Future<PushRights> ask();

  /// Android's own page for waking to the minute.
  Future<void> askExact();

  Future<void> show(PushNote note);
  Future<void> clear(String tag);

  /// Look again in [seconds], app closed or not.
  Future<void> wake(int seconds);

  /// No more waking, and nothing of ours left on the lock screen.
  Future<void> stop();
}

/// Android's (`PushLink.kt`). Kotlin only carries: what to show, when and what
/// a tap means is decided here and on the server.
final class SystemTray implements PushTray {
  const SystemTray();

  static const channel = MethodChannel('app.relationos/push');
  static const _nothing = (show: false, exact: false);

  @override
  Future<void> attach({required Future<void> Function() onWake,
      required Future<void> Function(PushNote note, int action) onAction,
      required void Function(PushNote note) onOpen}) async {
    channel.setMethodCallHandler((call) async {
      switch (call.method) {
        case 'wake':
          await onWake();
        case 'action':
          final j = jsonDecode(call.arguments as String) as Json;
          await onAction(PushNote.fromJson(j['note']! as Json), (j['action']! as num).toInt());
        case 'open':
          onOpen(PushNote.fromJson(jsonDecode(call.arguments as String) as Json));
        default:
          throw MissingPluginException(call.method);
      }
      return null;
    });
    await _call<void>('ready');
  }

  Future<T?> _call<T>(String method, [Object? args]) async {
    try {
      return await channel.invokeMethod<T>(method, args);
    } on MissingPluginException {
      return null;                  // no tray on this platform
    }
  }

  Future<PushRights> _rights(String method) async {
    final r = await _call<Map<Object?, Object?>>(method);
    return r == null ? _nothing : (show: r['show'] == true, exact: r['exact'] == true);
  }

  @override
  Future<PushRights> rights() => _rights('rights');

  @override
  Future<PushRights> ask() => _rights('ask');

  @override
  Future<void> askExact() => _call<void>('askExact');

  @override
  Future<void> show(PushNote note) => _call<void>('show', jsonEncode(note.toJson()));

  @override
  Future<void> clear(String tag) => _call<void>('clear', tag);

  @override
  Future<void> wake(int seconds) => _call<void>('wake', seconds);

  @override
  Future<void> stop() => _call<void>('stop');
}
