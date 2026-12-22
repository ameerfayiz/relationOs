// Pip on the lock screen. The server decides what is due; this pins what the
// phone does with it on a phone as people have them: asleep, offline, killed
// between showing and acknowledging, tapped twice, signed out, said no to.
import 'dart:async';

import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/app/shell.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/credential.dart';
import 'package:relationos/core/api/errors.dart';
import 'package:relationos/core/api/models.dart';
import 'package:relationos/core/api/relation_api.dart';
import 'package:relationos/core/auth/account.dart';
import 'package:relationos/core/auth/secret_store.dart';
import 'package:relationos/core/changes.dart';
import 'package:relationos/core/outbox/outbox.dart';
import 'package:relationos/core/outbox/send.dart';
import 'package:relationos/features/people/person_screen.dart';
import 'package:relationos/features/today/today_screen.dart';
import 'package:relationos/features/you/settings_screen.dart';
import 'package:relationos/push/pushes.dart';
import 'package:relationos/push/tray.dart';
import 'package:relationos/ui/theme.dart';
import 'package:relationos/wear/relay.dart';

import 'support.dart';

Json _item(String reason, {int id = 7, String entity = 'Meera', String lead = 'lead',
        List<Json> briefing = const [], int ledger = 40, Json extra = const {}}) => {
      'reason': reason, 'entity_id': id, 'entity': entity, 'lead': lead,
      'briefing': briefing, 'ledger_ids': [ledger], ...extra,
    };

Json _fact(String text, {int id = 3, int? inDays = 0, String? every}) => {
      'fact_id': id, 'text': text, 'event_date': null, 'event_time': null,
      'is_loop': true, 'days_until': inDays, 'recurrence': every,
    };

Json _claim(List<Json> due, [int nextIn = 3600]) => {'due': due, 'next_in': nextIn};

/// A phone: its tray, its server, and what survives the app being killed.
class _Phone {
  _Phone(this.server, {FakeTray? tray, SecretStore? store})
      : tray = tray ?? FakeTray(granted: true),
        store = store ?? (MemorySecretStore()..values['pushes'] = 'on') {
    api = RelationApi(server.api());
    outbox = Outbox(store: MemoryOutboxStore(), send: (c) => sendCapture(api, c),
        backoff: (_) => const Duration(hours: 1));
    account = Account(api: api, anonymous: server.api(credential: const NoCredential()));
    pushes = Pushes(api: api, account: account, changes: changes, store: this.store,
        tray: this.tray, perform: WearRelay(api: api, outbox: outbox).handle,
        debounce: Duration.zero);
    addTearDown(outbox.dispose);
    addTearDown(pushes.dispose);
  }

  final FakeServer server;
  final FakeTray tray;
  final SecretStore store;
  final changes = Changes();
  late final RelationApi api;
  late final Outbox outbox;
  late final Account account;
  late final Pushes pushes;

  Future<void> start() async {
    await account.start();
    await pushes.start();
  }

  Iterable<Seen> calls(String method, String path) =>
      server.seen.where((r) => r.method == method && r.path == '/v1$path');
}

void main() {
  const claim = 'POST /v1/due-briefings/claim';

  test('what is due is shown, acknowledged, and the phone sleeps until the next', () async {
    final phone = _Phone(FakeServer());
    await phone.start();
    expect(phone.calls('PUT', '/notifications/app').first.body, {'on': true});
    final due = DuePage(fixture('claim')).due;
    expect(phone.tray.showing, hasLength(due.length));
    expect(phone.calls('POST', '/notifications/ack').first.body,
        {'ids': [for (final d in due) ...d.ledgerIds]});
    expect(phone.tray.wakes.last, fixture('claim')['next_in']);
  });

  test('every reason reads as a person would say it, with the taps Today has', () {
    PushNote note(Json j) => Pushes.noteOf(DueItem(j));
    final rent = note(_item('reminder', entity: 'me', id: 0, lead: 'pay rent',
        briefing: [_fact('pay rent', every: 'monthly')]));
    expect((rent.title, rent.timed, rent.entityId), ('pay rent', true, null));
    expect(rent.lines, isEmpty);
    expect(rent.actions.map((a) => a.label), ['Done', 'In 1 hour', 'Tomorrow']);
    expect(rent.actions.first.request, {'id': 'app:push:40:done', 'op': 'done', 'fact_id': 3});

    final meet = note(_item('meeting', lead: 'coffee with Meera at 11:00 — in 30 min',
        briefing: [_fact('coffee'), _fact('new job'), _fact('likes filter coffee')]));
    expect(meet.lines, ['new job', 'likes filter coffee']);
    expect((meet.timed, meet.entityId), (true, 7));
    expect(meet.actions, isEmpty);

    final overdue = note(_item('overdue', lead: '60 days since you called Meera',
        briefing: [_fact('knee surgery')], extra: {'opener': 'How is the knee?'}));
    expect(overdue.lines, ['knee surgery', '“How is the knee?”']);
    expect(overdue.timed, isFalse);
    expect(overdue.actions.map((a) => a.request['op']), ['touch', 'touch', 'quiet']);

    final dated = note(_item('date', entity: 'me', lead: 'me — coming up', briefing: [
      _fact('dentist', inDays: 0), _fact('visa', inDays: 1), _fact('exam', inDays: 3)]));
    expect(dated.title, 'Coming up');
    expect(dated.lines, ['dentist · today', 'visa · tomorrow', 'exam · in 3 days']);

    // a reason from a newer server: still shown, with nothing to tap wrongly
    final later = note(_item('eclipse', lead: 'Look up', briefing: [_fact('sun', inDays: null)]));
    expect(later.title, 'Look up');
    expect(later.lines, ['sun']);
    expect(later.actions, isEmpty);
    for (final n in [rent, meet, overdue, dated, later]) {
      expect(n.actions.length, lessThanOrEqualTo(3), reason: 'Android shows three');
    }
  });

  test('offline it keeps trying; the server back, the reminder still comes', () async {
    final server = FakeServer()..answers[claim] = 503;
    final phone = _Phone(server);
    await phone.start();
    expect(phone.tray.showing, isEmpty);
    expect(phone.tray.wakes, [Pushes.retry]);
    server.answers[claim] = _claim([_item('reminder', briefing: [_fact('call the bank')])], 90);
    await phone.tray.onWake();                      // the alarm it set
    expect(phone.tray.showing, hasLength(1));
    expect(phone.tray.wakes.last, 90);
  });

  test('an acknowledgement that got lost shows the same push once more, in place', () async {
    final server = FakeServer()
      ..answers[claim] = _claim([_item('reminder', briefing: [_fact('call the bank')])])
      ..answers['POST /v1/notifications/ack'] = 503;
    final phone = _Phone(server);
    await phone.start();
    expect(phone.tray.wakes.last, Pushes.retry);
    server.answers['POST /v1/notifications/ack'] = fixture('ack');
    await phone.tray.onWake();
    expect(phone.tray.shown, hasLength(2));
    expect(phone.tray.showing, hasLength(1), reason: 'one tag, one notification');
  });

  test('ten wake-ups at once are one look, and one more for what came meanwhile', () async {
    final server = FakeServer()..answers[claim] = _claim([]);
    final phone = _Phone(server);
    await phone.start();
    final before = phone.calls('POST', '/due-briefings/claim').length;
    final gate = Completer<void>();
    server.hold = (r) => r.path.endsWith('/claim') ? gate.future : null;
    final looks = [for (var i = 0; i < 10; i++) phone.pushes.check()];
    await Future<void>.delayed(Duration.zero);
    gate.complete();
    await looks.wait;
    expect(phone.calls('POST', '/due-briefings/claim').length - before, 2);
  });

  test('something said in the app is looked at right away', () async {
    final server = FakeServer()..answers[claim] = _claim([]);
    final phone = _Phone(server);
    await phone.start();
    server.answers[claim] = _claim([_item('reminder', briefing: [_fact('call the bank')])], 60);
    phone.changes..bump()..bump()..bump();
    await Future<void>.delayed(const Duration(milliseconds: 20));
    expect(phone.tray.showing, hasLength(1));
    expect(phone.tray.wakes.last, 60);
  });

  group('a tap on a notification', () {
    late FakeServer server;
    late _Phone phone;
    final overdue = _item('overdue', briefing: [_fact('knee surgery')]);
    setUp(() async {
      server = FakeServer()..answers[claim] = _claim([overdue]);
      phone = _Phone(server);
      await phone.start();
      server.answers[claim] = _claim([]);
    });

    test('is the same request the watch sends, and clears it', () async {
      await phone.tray.onAction(phone.tray.showing.values.single, 0);
      final touch = phone.calls('POST', '/entities/7/touch').single;
      expect(touch.body, {'channel': 'call'});
      expect(phone.tray.showing, isEmpty);
    });

    test('tapped twice, or delivered twice, is one call logged', () async {
      final note = phone.tray.showing.values.single;
      await [phone.tray.onAction(note, 0), phone.tray.onAction(note, 0)].wait;
      final keys = {for (final t in phone.calls('POST', '/entities/7/touch')) t.key};
      expect(keys, hasLength(1), reason: 'one key: the server writes it once');
    });

    test('works after the app was killed: the note carries everything', () async {
      final note = phone.tray.showing.values.single;
      final reborn = _Phone(server, tray: phone.tray, store: phone.store);
      await reborn.start();
      await reborn.tray.onAction(note, 2);
      expect(reborn.calls('POST', '/entities/7/snooze').single.body, {'days': 7});
      expect(reborn.tray.showing, isEmpty);
    });

    test('that did not get through says so and can be tapped again', () async {
      final note = phone.tray.showing.values.single;
      server.answers['POST /v1/entities/7/touch'] = 503;
      await phone.tray.onAction(note, 0);
      final again = phone.tray.showing.values.single;
      expect(again.lines.single, contains("can't reach your server"));
      expect(again.actions.length, note.actions.length);
      server.answers.remove('POST /v1/entities/7/touch');
      await phone.tray.onAction(again, 0);
      expect(phone.tray.showing, isEmpty);
    });
  });

  test('saying no is remembered and nothing is ever claimed', () async {
    final server = FakeServer();
    final phone = _Phone(server, tray: FakeTray(), store: MemorySecretStore());
    await phone.start();
    expect(phone.pushes.undecided, isTrue);
    await phone.pushes.decline();
    phone.changes.bump();
    await phone.tray.onWake();
    await Future<void>.delayed(const Duration(milliseconds: 10));
    expect(server.seen.where((r) => r.path.contains('due-briefings')), isEmpty);
    final next = _Phone(server, tray: phone.tray, store: phone.store);
    await next.start();
    expect(next.pushes.undecided, isFalse);
  });

  test('Android refusing leaves the pushes with the bot', () async {
    final phone = _Phone(FakeServer(), tray: FakeTray(allows: false), store: MemorySecretStore());
    await phone.start();
    expect(await phone.pushes.turnOn(), isFalse);
    expect(phone.calls('PUT', '/notifications/app'), isEmpty);
    expect(phone.pushes.on, isFalse);
  });

  test('a server that cannot be told leaves it off, not half on', () async {
    final server = FakeServer()..answers['PUT /v1/notifications/app'] = 503;
    final phone = _Phone(server, tray: FakeTray(), store: MemorySecretStore());
    await phone.start();
    await expectLater(phone.pushes.turnOn(), throwsA(isA<ServerBusy>()));
    expect(phone.pushes.on, isFalse);
  });

  test('allowed once, then taken back in Android\'s settings: off until it returns', () async {
    final phone = _Phone(FakeServer());
    await phone.start();
    phone.tray.granted = false;
    await phone.pushes.refreshRights();
    expect(phone.pushes.on, isFalse);
    final claims = phone.calls('POST', '/due-briefings/claim').length;
    await phone.tray.onWake();
    expect(phone.calls('POST', '/due-briefings/claim').length, claims,
        reason: 'claiming what cannot be shown would swallow it');
    phone.tray.granted = true;
    await phone.pushes.refreshRights();
    expect(phone.pushes.on, isTrue);
  });

  test('switched off: the bot has them again, nothing is left on the lock screen', () async {
    final phone = _Phone(FakeServer());
    await phone.start();
    await phone.pushes.turnOff();
    expect(phone.calls('PUT', '/notifications/app').last.body, {'on': false});
    expect(phone.tray.showing, isEmpty);
    expect(phone.tray.stops, 1);
  });

  testWidgets('Today offers it once; a yes turns it on', (tester) async {
    final server = FakeServer();
    final phone = _Phone(server, tray: FakeTray(), store: MemorySecretStore());
    await phone.start();
    await tester.binding.setSurfaceSize(const Size(430, 1800));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(services(server, pushes: phone.pushes, child: MaterialApp(
        theme: buildTheme(),
        builder: (context, child) => MediaQuery(
            data: MediaQuery.of(context).copyWith(disableAnimations: true), child: child!),
        home: const Scaffold(body: TodayScreen()))));
    await tester.pumpAndSettle();
    expect(find.textContaining('Shall I tell you'), findsOneWidget);
    await tester.tap(find.text('Yes, please').first);
    await tester.pumpAndSettle();
    expect(phone.pushes.on, isTrue);
    expect(find.textContaining('Shall I tell you'), findsNothing);
    await tester.pump(const Duration(seconds: 5));
  });

  testWidgets('the settings switch, and being on time', (tester) async {
    final server = FakeServer();
    final phone = _Phone(server, tray: FakeTray(exact: false), store: MemorySecretStore());
    await phone.start();
    await tester.binding.setSurfaceSize(const Size(430, 1800));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(services(server, pushes: phone.pushes, child: MaterialApp(
        theme: buildTheme(), home: const SettingsScreen())));
    await tester.pumpAndSettle();
    expect(find.text('Be on time'), findsNothing);
    await tester.tap(find.text('Notifications'));
    await tester.pumpAndSettle();
    expect(phone.pushes.on, isTrue);
    await tester.tap(find.text('Be on time'));
    await phone.pushes.refreshRights();             // back from Android's page
    await tester.pumpAndSettle();
    expect(find.text('Be on time'), findsNothing);
    await tester.tap(find.text('Notifications'));
    await tester.pumpAndSettle();
    expect(phone.pushes.on, isFalse);
    await tester.pump(const Duration(seconds: 5));
  });

  testWidgets('tapping it opens the person, from wherever the app was', (tester) async {
    final server = FakeServer();
    final phone = _Phone(server);
    await phone.start();
    await tester.binding.setSurfaceSize(const Size(430, 1800));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    // tapped while the app was still starting
    phone.tray.onOpen(Pushes.noteOf(DueItem(_item('overdue', entity: 'Meera'))));
    await tester.pumpWidget(services(server, pushes: phone.pushes, child: MaterialApp(
        theme: buildTheme(),
        builder: (context, child) => MediaQuery(
            data: MediaQuery.of(context).copyWith(disableAnimations: true), child: child!),
        home: const Shell())));
    await tester.pumpAndSettle();
    expect(find.byType(PersonScreen), findsOneWidget);
    // and again with that screen open: one screen, not a pile of them
    phone.tray.onOpen(Pushes.noteOf(DueItem(_item('reminder', entity: 'me', id: 0,
        briefing: [_fact('call the bank')]))));
    await tester.pumpAndSettle();
    expect(find.byType(PersonScreen), findsNothing);
    expect(find.byType(TodayScreen), findsOneWidget);
  });
}
