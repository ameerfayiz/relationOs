// Today as designed: Pip's week on it, cards in the server's words, and each
// banner telling the truth — over the shapes the server answers with.
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/app/shell.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/errors.dart';
import 'package:relationos/core/outbox/outbox.dart';
import 'package:relationos/features/calendar/routines_screen.dart';
import 'package:relationos/features/calendar/upcoming_screen.dart';
import 'package:relationos/features/calendar/week_screen.dart';
import 'package:relationos/features/chat/search_screen.dart';
import 'package:relationos/features/people/person_screen.dart';
import 'package:relationos/features/today/today_screen.dart';
import 'package:relationos/features/today/todos_screen.dart';
import 'package:relationos/features/you/recap_screen.dart';
import 'package:relationos/features/you/you_screen.dart';
import 'package:relationos/ui/theme.dart';

import 'support.dart';

Json _fact(int id, String text, {String? repeats}) => {
      'fact_id': id, 'text': text, 'event_date': '2026-05-01', 'event_time': '09:00',
      'is_loop': true, 'recurrence': repeats, 'days_until': 0,
    };

Json _due(String reason, int id, String entity, String title, String detail,
        {List<Json> briefing = const [], int? every}) =>
    {
      'reason': reason, 'entity_id': id, 'entity': entity, 'lead': '$title — $detail',
      'title': title, 'detail': detail, 'briefing': briefing, 'every_days': ?every,
    };

/// A full day: something of every reason.
final dayFixture = {
  'label': 'Fri 1 May',
  'due': [
    _due('meeting', 1, 'Arjun', 'coffee with Arjun, Neha', '10:30 · in 12 min', briefing: [
      _fact(1, 'coffee'), _fact(2, 'knee surgery soon'), _fact(3, 'daughter got into med school'),
    ]),
    _due('reminder', 0, 'me', 'pay rent', '09:00 · monthly on the 1st',
        briefing: [_fact(4, 'pay rent', repeats: 'monthly')]),
    _due('reminder', 2, 'Rahul', 'return his tripod', '09:00 · Rahul',
        briefing: [_fact(5, 'return his tripod')]),
    _due('overdue', 3, 'Meera', 'Meera', '60 days · you aim for monthly'),
    _due('followup', 4, 'Sahal', 'Sahal', 'knee surgery, 2d ago · ask how it went?'),
    _due('suggest', 5, 'Leena', 'You talk to Leena about every 3 weeks',
        "Shall I nudge you if it's been longer than a month?", every: 30),
    _due('date', 6, 'Asha', 'Asha', 'birthday, in 2d', briefing: [
      {..._fact(6, 'birthday'), 'is_loop': false},
    ]),
  ],
};

Future<FakeServer> _show(WidgetTester tester, Widget screen,
    {FakeServer? server, Outbox? outbox, Size size = const Size(430, 2200),
    double text = 1}) async {
  final s = server ?? (FakeServer()..answers['GET /v1/due-briefings'] = dayFixture);
  await tester.binding.setSurfaceSize(size);
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(services(s, outbox: outbox, child: MaterialApp(
    theme: buildTheme(),
    builder: (context, child) => MediaQuery(
        data: MediaQuery.of(context).copyWith(
            disableAnimations: true, textScaler: TextScaler.linear(text)), child: child!),
    home: Scaffold(body: screen),
  )));
  await tester.pumpAndSettle();
  return s;
}

Future<void> _open(WidgetTester tester, Finder what, Type screen) async {
  await tester.tap(what);
  await tester.pumpAndSettle();
  expect(find.byType(screen), findsOneWidget);
  Navigator.of(tester.element(find.byType(screen))).pop();
  await tester.pumpAndSettle();
}

void main() {
  testWidgets("a full day, in the server's words, and every row leads somewhere",
      (tester) async {
    await _show(tester, const TodayScreen());
    expect(find.text('Fri 1 May · 6 things today'), findsOneWidget);
    expect(find.text('NEXT · 10:30 · IN 12 MIN'), findsOneWidget);
    expect(find.text('coffee with Arjun, Neha'), findsOneWidget);
    expect(find.text('knee surgery soon'), findsOneWidget);
    expect(find.text('09:00 · monthly on the 1st'), findsOneWidget);
    expect(find.text('birthday, in 2d'), findsOneWidget);
    expect(find.textContaining('coming up —'), findsNothing);

    await _open(tester, find.text("Pip's week is ready"), RecapScreen);
    await _open(tester, find.text('Brief me'), PersonScreen);
    await _open(tester, find.text('Your routines this week'), RoutinesScreen);
    await _open(tester, find.text('Meera'), PersonScreen);
    await _open(tester, find.text('Asha'), PersonScreen);
    await _open(tester, find.textContaining('open to-dos'), TodosScreen);
    await _open(tester, find.text('Coming up'), UpcomingScreen);
  });

  testWidgets('a routine offers its end, a one-off offers tomorrow', (tester) async {
    final s = await _show(tester, const TodayScreen());
    expect(find.text('Stop repeating'), findsOneWidget);
    expect(find.text('Tomorrow'), findsOneWidget);
    await tester.tap(find.text('Stop repeating'));
    await tester.pumpAndSettle();
    final stop = s.seen.lastWhere((r) => r.path.startsWith('/v1/loops/'));
    expect([stop.path, stop.body], ['/v1/loops/4/resolve', {'series': true}]);
    await tester.tap(find.text('Tomorrow'));
    await tester.pumpAndSettle();
    final later = s.seen.lastWhere((r) => r.path.endsWith('/snooze'));
    expect([later.path, later.body], ['/v1/facts/5/snooze', {'by': 'tomorrow'}]);
  });

  testWidgets('one tap on a row logs a call or a message; only the overdue can wait',
      (tester) async {
    final s = await _show(tester, const TodayScreen());
    await tester.tap(find.byTooltip('Messaged Sahal'));
    await tester.pumpAndSettle();
    final touch = s.seen.lastWhere((r) => r.path.endsWith('/touch'));
    expect([touch.path, touch.body], ['/v1/entities/4/touch', {'channel': 'message'}]);
    expect(find.text('Not this week'), findsOneWidget);
  });

  testWidgets("a rhythm idea is counted on Today and answered in Pip's week",
      (tester) async {
    final s = await _show(tester, const TodayScreen());
    expect(find.text('11 new things, 1 rhythm idea'), findsOneWidget);
    expect(find.textContaining('You talk to Leena'), findsNothing);
    await tester.tap(find.text("Pip's week is ready"));
    await tester.pumpAndSettle();
    expect(find.text('AN IDEA'), findsOneWidget);
    expect(find.text('FOLLOW UP'), findsOneWidget);
    await tester.tap(find.text('Yes, please'));
    await tester.pumpAndSettle();
    final set = s.seen.lastWhere((r) => r.method == 'PUT');
    expect([set.path, set.body], ['/v1/entities/5/cadence', {'every_days': 30}]);
    await tester.tap(find.text('No thanks'));
    await tester.pumpAndSettle();
    expect(find.text('AN IDEA'), findsNothing);
  });

  testWidgets('Me opens You, where Pip\'s week is a small card, not a banner',
      (tester) async {
    final s = FakeServer()
      ..answers['GET /v1/facts'] = (Seen r) =>
          fixture(r.query['open'] == 'true' ? 'todos' : 'card_me');
    await _show(tester, const Shell(), server: s);
    await tester.tap(find.text('Me'));
    await tester.pumpAndSettle();
    expect(find.byType(YouScreen), findsOneWidget);
    await _open(tester, find.text("Pip's week"), RecapScreen);
    await _open(tester, find.text('Your notes'), SearchScreen);
  });

  testWidgets('the week is one tap from Coming up', (tester) async {
    await _show(tester, const UpcomingScreen(), server: FakeServer());
    await _open(tester, find.text('Week'), WeekScreen);
  });

  for (final (why, says) in [
    (const ServerBusy('busy'), 'My thinking cap is busy'),
    (const LimitReached('used up'), "Today's AI allowance is used up"),
    (const Offline(), "I can't get an answer from your server"),
    (const SignedOut(), 'Sign in again'),
  ]) {
    testWidgets('a kept note says why it waits: ${why.runtimeType}', (tester) async {
      Object? error = why;
      final box = Outbox(store: MemoryOutboxStore(), send: (_) async {
        if (error case final e?) throw e;
        return fixture('message_note');
      });
      await box.load();
      final sent = box.submit(Capture('met Arjun', key: 'app:1'));
      await _show(tester, const TodayScreen(), outbox: box);
      expect(find.text('1 note kept on your phone'), findsOneWidget);
      expect(find.textContaining(says), findsOneWidget);
      error = null;
      box.resume();
      await box.drain();
      await sent;
      await tester.pumpAndSettle();
      expect(find.text('1 note kept on your phone'), findsNothing);
    });
  }

  testWidgets('a server that does not word the cards yet still reads', (tester) async {
    final old = {
      'due': [
        for (final d in (dayFixture['due']! as List).cast<Json>())
          {...d}..remove('title')..remove('detail'),
      ],
    };
    await _show(tester, const TodayScreen(),
        server: FakeServer()..answers['GET /v1/due-briefings'] = old);
    expect(tester.takeException(), isNull);
    expect(find.text('6 things today'), findsOneWidget);
    expect(find.text('Meera'), findsOneWidget);
  });

  testWidgets('one failed read among several says what failed', (tester) async {
    await _show(tester, const TodayScreen(),
        server: FakeServer()..answers['GET /v1/recap'] = 503);
    expect(find.textContaining('My thinking cap is busy'), findsOneWidget);
  });

  testWidgets('a small phone, big letters, a long name: nothing overflows', (tester) async {
    final long = {
      'label': 'Fri 1 May',
      'due': [
        for (final d in (dayFixture['due']! as List).cast<Json>())
          {...d, 'title': '${d['title']} Subramaniam Venkataraman the third'},
      ],
    };
    await _show(tester, const Shell(), size: const Size(320, 640), text: 1.6,
        server: FakeServer()..answers['GET /v1/due-briefings'] = long);
    for (var i = 0; i < 12; i++) {
      await tester.drag(find.byType(ListView).first, const Offset(0, -400));
      await tester.pump();
    }
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
  });
}
