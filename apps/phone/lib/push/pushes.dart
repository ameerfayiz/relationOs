import 'dart:async';

import 'package:flutter/foundation.dart';

import '../core/api/api_client.dart';
import '../core/api/errors.dart';
import '../core/api/models.dart';
import '../core/api/relation_api.dart';
import '../core/auth/account.dart';
import '../core/auth/secret_store.dart';
import '../core/changes.dart';
import 'tray.dart';

/// Pip on the lock screen: what the server says is due, shown as it falls
/// due, with the app closed.
///
/// The server decides what and when, as it does for the bot — this phone
/// claims, shows, acknowledges, and sleeps for exactly as long as the answer
/// says (`next_in`). A claim whose showing failed is offered again; a phone
/// that is off leaves the item to the Telegram bot a few minutes later. A
/// button is the watch's own request, answered by [perform] (the relay).
class Pushes extends ChangeNotifier {
  Pushes({
    required this.api,
    required this.account,
    required this.changes,
    required this.store,
    required this.tray,
    required this.perform,
    this.debounce = const Duration(seconds: 2),
  });

  final RelationApi api;
  final Account account;
  final Changes changes;
  final SecretStore store;
  final PushTray tray;
  final Future<Json> Function(Json request) perform;
  final Duration debounce;

  static const _key = 'pushes';

  /// After a look that could not reach the server.
  static const retry = 300;

  String? _choice;
  PushRights _rights = (show: false, exact: false);
  PushNote? _opened;
  Timer? _soon;
  Future<void>? _looking;
  bool _again = false;
  bool _started = false;

  /// The user said yes, and Android still lets us.
  bool get on => _choice == 'on' && _rights.show;

  /// Never answered: worth offering once.
  bool get undecided => _started && _choice == null;

  /// Android may wake us minutes late until the user allows exact alarms.
  bool get late => on && !_rights.exact;

  Future<void> start() async {
    _choice = await store.read(_key);
    _started = true;
    account.leaving = _leave;
    account.addListener(_accountMoved);
    changes.addListener(_changed);
    await tray.attach(onWake: check, onAction: act, onOpen: _open);
    await refreshRights();
    notifyListeners();
    await _resume();
  }

  @override
  void dispose() {
    _soon?.cancel();
    account.removeListener(_accountMoved);
    changes.removeListener(_changed);
    super.dispose();
  }

  /// The user may have changed Android's settings while away.
  Future<void> refreshRights() async => _allowed(await tray.rights());

  void _allowed(PushRights rights) {
    if (rights == _rights) return;
    _rights = rights;
    notifyListeners();
  }

  /// Ask Android, tell the server, and look at once. False when the user
  /// did not allow notifications. Throws the `ApiException` when the server
  /// was not told; nothing is on then.
  Future<bool> turnOn() async {
    _allowed(await tray.ask());
    if (!_rights.show) return false;
    await api.takePushes(true);
    await _choose('on');
    await check();
    return true;
  }

  Future<void> turnOff() async {
    await _choose('off');
    await tray.stop();
    await api.takePushes(false);
  }

  /// "Not now": not offered again on its own; Settings still has it.
  Future<void> decline() => _choose('off');

  Future<void> _choose(String choice) async {
    _choice = choice;
    await store.write(_key, choice);
    notifyListeners();
  }

  Future<void> _resume() async {
    if (!on || account.state != AccountState.signedIn) return;
    try {
      await api.takePushes(true);     // another phone of theirs may have left
    } on ApiException {
      // said again at the next start; claiming works either way
    }
    await check();
  }

  Future<void> _leave() async {
    if (_choice != 'on') return;
    await tray.stop();
    try {
      await api.takePushes(false);
    } on ApiException {
      // unreachable: the bot takes over by itself, a few minutes late
    }
  }

  void _accountMoved() {
    switch (account.state) {
      case AccountState.signedIn:
        unawaited(_resume());
      case AccountState.signedOut:
        if (_choice == 'on') unawaited(tray.stop());
      case AccountState.starting:
        break;
    }
  }

  void _changed() {
    _soon?.cancel();
    _soon = Timer(debounce, () => unawaited(check()));
  }

  /// Show what is due and sleep until the server's next moment. One look at a
  /// time; asked for during one, another follows.
  Future<void> check() {
    if (_looking case final looking?) {
      _again = true;
      return looking;
    }
    return _looking = _look().whenComplete(() => _looking = null);
  }

  Future<void> _look() async {
    do {
      _again = false;
      if (!on || account.state != AccountState.signedIn) return;
      try {
        final page = await api.claim();
        final shown = <int>[];
        for (final item in page.due) {
          await tray.show(noteOf(item));
          shown.addAll(item.ledgerIds);
        }
        if (shown.isNotEmpty) await api.acknowledge(shown);
        await tray.wake(page.nextIn ?? retry);
      } on SignedOut {
        return;
      } on ApiException {
        await tray.wake(retry);
      }
    } while (_again);
  }

  /// A button was tapped, perhaps with the app closed since it was shown.
  Future<void> act(PushNote note, int action) async {
    final reply = await perform(note.actions[action].request);
    if (reply['status'] != 'done') {
      return tray.show(note.saying(reply['message'] as String? ?? 'Try again in a moment.'));
    }
    await tray.clear(note.tag);
    changes.bump();
  }

  void _open(PushNote note) {
    _opened = note;
    notifyListeners();
  }

  /// The notification the user opened the app with, once.
  PushNote? takeOpened() {
    final note = _opened;
    _opened = null;
    return note;
  }

  /// A due item as a notification, with the actions Today gives it.
  @visibleForTesting
  static PushNote noteOf(DueItem item) {
    final tag = 'push:${item.ledgerIds.firstOrNull ?? '${item.reason}:${item.entityId}'}';
    final first = item.briefing.firstOrNull;
    // One button of one push is one action, however often Android delivers it.
    PushAction ask(String label, String op, Json args) =>
        PushAction(label, {'id': 'app:$tag:$op', 'op': op, ...args});
    PushAction touch(String label, String channel) => PushAction(label, {
          'id': 'app:$tag:$channel', 'op': 'touch',
          'entity_id': item.entityId, 'channel': channel,
        });
    String when(DueFact f) => switch (f.daysUntil) {
          null => f.text,
          0 => '${f.text} · today',
          1 => '${f.text} · tomorrow',
          final d => '${f.text} · in $d days',
        };
    return PushNote(
      tag: tag,
      title: item.reason == 'date' && item.entity == 'me' ? 'Coming up' : item.lead,
      timed: item.reason == 'reminder' || item.reason == 'meeting',
      lines: switch (item.reason) {
        'reminder' => [if (item.entity != 'me') item.entity],
        'suggest' => const [],
        // the headline already says the first one
        'meeting' || 'followup' => [for (final f in item.briefing.skip(1)) f.text],
        'overdue' => [
            for (final f in item.briefing) f.text,
            if (item.opener case final opener?) '“$opener”',
          ],
        _ => [for (final f in item.briefing) when(f)],
      },
      actions: switch (item.reason) {
        'reminder' when first != null => [
            ask('Done', 'done', {'fact_id': first.factId}),
            ask('In 1 hour', 'snooze', {'fact_id': first.factId, 'by': '1h'}),
            ask('Tomorrow', 'snooze', {'fact_id': first.factId, 'by': 'tomorrow'}),
          ],
        'overdue' => [
            touch('Called', 'call'),
            touch('Messaged', 'message'),
            ask('Not this week', 'quiet', {'entity_id': item.entityId, 'days': 7}),
          ],
        'followup' => [touch('Called', 'call'), touch('Messaged', 'message')],
        _ => const [],
      },
      entityId: item.reason == 'suggest' || item.entity == 'me' ? null : item.entityId,
      entity: item.entity,
    );
  }
}
