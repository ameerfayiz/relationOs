// The lists behind Today — Coming up, the week, routines, to-dos, People and
// a person's page — on the server's real answers and on messier ones: a
// packed month, a server older than this app, a small phone with big letters.
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/features/calendar/routines_screen.dart';
import 'package:relationos/features/calendar/upcoming_screen.dart';
import 'package:relationos/features/calendar/week_screen.dart';
import 'package:relationos/features/people/circle_screen.dart';
import 'package:relationos/features/people/people_screen.dart';
import 'package:relationos/features/people/person_screen.dart';
import 'package:relationos/features/today/todos_screen.dart';
import 'package:relationos/ui/theme.dart';
import 'package:relationos/ui/widgets.dart';

import 'support.dart';

Json _on(int id, int day, String who, String title, {bool loop = false, String? time,
    String? every, String? gift, bool? done}) => {
  'fact_id': id, 'entity_id': who == 'me' ? 0 : id, 'entity': who, 'category': 'evt',
  'text': title.toLowerCase(), 'title': title, 'date': '2026-05-0$day',
  'label': 'Day $day', 'when': 'in ${day}d', 'time': time, 'is_loop': loop,
  'recurrence': every, 'repeat': every, 'done': loop ? done ?? false : null, 'gift': ?gift,
};

/// Fri 1 – Thu 7 May 2026, then the rest of the month.
final Json month = {
  'start': '2026-05-01', 'end': '2026-05-31', 'days': 31, 'today': '2026-05-01',
  'prev': '2026-03-31', 'next': '2026-06-01', 'label': 'Fri 1 May – Sun 31 May',
  'strip': [
    for (final (i, dow) in ['Fri', 'Sat', 'Sun', 'Mon', 'Tue', 'Wed', 'Thu'].indexed)
      {'date': '2026-05-0${i + 1}', 'dow': dow, 'num': '${i + 1}'},
  ],
  'items': [
    for (var d = 1; d <= 7; d++)
      _on(1, d, 'me', 'Take meds', loop: true, time: '09:00', every: 'daily', done: d == 1),
    _on(2, 2, 'Arjun', 'Coffee', time: '10:30'),
    _on(3, 4, 'Mom', 'Birthday', every: 'yearly', gift: 'last gift: a saree, 12mo ago'),
    _on(4, 9, 'Sahal', 'Knee surgery'),
    _on(5, 9, 'Leena', 'Birthday', every: 'yearly', gift: 'no gift noted yet'),
  ],
};

Future<FakeServer> _show(WidgetTester tester, Widget screen, FakeServer s,
    {Size size = const Size(500, 1800), double text = 1}) async {
  await tester.binding.setSurfaceSize(size);
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(services(s, child: MaterialApp(
    theme: buildTheme(),
    builder: (context, child) => MediaQuery(
        data: MediaQuery.of(context).copyWith(
            disableAnimations: true, textScaler: TextScaler.linear(text)), child: child!),
    home: Scaffold(body: screen),
  )));
  await tester.pumpAndSettle();
  return s;
}

/// The same answer from a server that never heard of [gone].
Object? _without(Set<String> gone, Object? value) => switch (value) {
      final Map<String, Object?> m => {
          for (final e in m.entries)
            if (!gone.contains(e.key)) e.key: _without(gone, e.value),
        },
      final List<Object?> l => [for (final v in l) _without(gone, v)],
      _ => value,
    };

void main() {
  group('Coming up', () {
    FakeServer server() => FakeServer()..answers['GET /v1/agenda'] = month;

    testWidgets('the week names a routine once, a birthday with what you gave last',
        (tester) async {
      await _show(tester, const UpcomingScreen(), server());
      expect(find.text('THIS WEEK · 3 THINGS'), findsOneWidget);
      expect(find.text('Take meds'), findsOneWidget);
      expect(find.textContaining('last gift: a saree, 12mo ago'), findsNWidgets(2),
          reason: 'on its day, and among the birthdays');
      expect(find.textContaining('no gift noted yet'), findsOneWidget);
      expect(find.text('Knee surgery'), findsOneWidget, reason: 'after the week, not lost');
    });

    testWidgets('a day tapped shows that day; tapped again, the week', (tester) async {
      final s = await _show(tester, const UpcomingScreen(), server());
      await tester.tap(find.text('2'));
      await tester.pumpAndSettle();
      expect(find.text('SAT 2'), findsOneWidget);
      expect(find.text('Coffee'), findsOneWidget);
      expect(find.text('Take meds'), findsOneWidget, reason: 'the meds are on every day');
      await tester.tap(find.text('1'));
      await tester.pumpAndSettle();
      expect(find.text('TODAY'), findsOneWidget);
      expect(find.text('Coffee'), findsNothing);
      await tester.tap(find.text('1'));
      await tester.pumpAndSettle();
      expect(find.text('THIS WEEK · 3 THINGS'), findsOneWidget);
      expect(s.seen, hasLength(1), reason: 'the month is here already');
    });

    testWidgets('browsing on lets go of the day', (tester) async {
      final next = {...month, 'start': '2026-06-01', 'items': <Json>[]};
      final s = await _show(tester, const UpcomingScreen(), FakeServer()
        ..answers['GET /v1/agenda'] =
            (Seen r) => r.query['start'] == null ? month : next);
      await tester.tap(find.text('2'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Later'));
      await tester.pumpAndSettle();
      expect(s.seen.last.query['start'], '2026-06-01');
      expect(find.text('FRI 1 – THU 7 · 0 THINGS'), findsOneWidget);
      expect(find.text('Nothing this week.'), findsOneWidget);
    });
  });

  testWidgets('Routines: a cell a day; the rent, not due this week, is one line',
      (tester) async {
    Json routine(String title, List<String?> states, {required int due}) => {
      'fact_id': 1, 'entity_id': 0, 'entity': 'me', 'text': title, 'title': title,
      'time': '09:00', 'recurrence': 'daily', 'repeat': 'daily', 'done': 2, 'due': due,
      'days': [for (final (i, s) in states.indexed)
        {'date': '2026-05-0${i + 1}', 'label': 'Day ${i + 1}', 'state': s}],
      'last': {'date': '2026-04-01', 'label': 'Wed 1 Apr', 'when': '4w ago', 'done': true},
      'next': {'date': '2026-05-08', 'label': 'Fri 8 May', 'when': 'in 1d'},
    };
    final semantics = tester.ensureSemantics();
    await _show(tester, const RoutinesScreen(), FakeServer()
      ..answers['GET /v1/routines'] = {'routines': [
        routine('Meds', ['done', 'missed', 'moved', 'done', null, 'missed', 'open'], due: 5),
        routine('Pay rent', List.filled(7, null), due: 0),
      ]});
    expect(find.text('2 of 5'), findsOneWidget);
    expect(find.text('0 of 0'), findsNothing);
    for (final said in ['Day 1: done', 'Day 2: missed', 'Day 3: moved', 'Day 5: nothing due',
        'Day 7: open today']) {
      expect(find.bySemanticsLabel(said), findsOneWidget, reason: said);
    }
    expect(find.text('done Wed 1 Apr · next Fri 8 May'), findsOneWidget);
    expect(find.text('Done for today'), findsOneWidget);
    semantics.dispose();
  });

  testWidgets('A tie is a name and what they are to this page — you are "You"',
      (tester) async {
    Json edge(int a, String aName, String aIs, String rel, int b, String bName, String bIs) =>
        {'edge_id': a * 10 + b, 'a': a, 'a_name': aName, 'a_is': aIs, 'relation': rel,
          'b': b, 'b_name': bName, 'b_is': bIs, 'attrs': null};
    await _show(tester, const PersonScreen(1, 'Arjun Rao'), FakeServer()
      ..answers['GET /v1/graph'] = {'more': false, 'path': null, 'nodes': [
        {'id': 0, 'name': 'me', 'kind': 'self', 'hint': null, 'importance': 1.0},
        {'id': 1, 'name': 'Arjun Rao', 'kind': 'person', 'hint': 'x', 'importance': 1.0},
      ], 'edges': [
        edge(0, 'me', 'friend', 'friend', 1, 'Arjun Rao', 'friend'),
        edge(1, 'Arjun Rao', 'parent', 'parent', 7, 'Nisha', 'child'),
        edge(1, 'Arjun Rao', 'works there', 'works_at', 8, 'Zoho', 'workplace'),
      ]});
    for (final chip in ['You · friend', 'Nisha · child', 'Zoho · workplace']) {
      expect(find.text(chip), findsOneWidget, reason: chip);
    }
    expect(find.text('your friend'), findsOneWidget);
  });

  testWidgets('People: who is overdue wears it', (tester) async {
    await _show(tester, const PeopleScreen(), FakeServer()
      ..answers['GET /v1/entities'] = fixture('entities_overdue'));
    final row = (fixture('entities_overdue')['entities']! as List).first as Json;
    expect(find.widgetWithText(Tag, (row['last_touch']! as Json)['ago']! as String),
        findsOneWidget);
    expect(find.textContaining('days past your rhythm'), findsOneWidget);
  });

  testWidgets('a long list builds the rows in view, not all of them', (tester) async {
    final row = (fixture('todos')['facts']! as List).last as Json;
    await _show(tester, const TodosScreen(), FakeServer()
      ..answers['GET /v1/facts'] = {'next_before': null, 'total': 900, 'facts': [
        for (var i = 1; i <= 900; i++) {...row, 'fact_id': i, 'title': 'Thing $i'},
      ]}, size: const Size(400, 800));
    expect(find.text('900 open'), findsOneWidget);
    expect(find.byType(CardRow).evaluate().length, lessThan(40));
  });

  // Every screen, on every server it may meet, on the smallest phone.
  final screens = <String, (Widget, FakeServer Function())>{
    'coming up': (const UpcomingScreen(),
        () => FakeServer()..answers['GET /v1/agenda'] = month),
    'the week': (const WeekScreen(), FakeServer.new),
    'routines': (const RoutinesScreen(), FakeServer.new),
    'to-dos': (const TodosScreen(), FakeServer.new),
    'people': (const PeopleScreen(), FakeServer.new),
    'a person': (const PersonScreen(1, 'Arjun Rao'), FakeServer.new),
    'someone in a circle': (const PersonScreen(3, 'Meera'),
        () => FakeServer()..answers['GET /v1/facts'] = fixture('card_in_circle')),
    'a new circle': (const CircleScreen(), FakeServer.new),
    'their circles': (const CirclesOfScreen((id: 3, name: 'Meera')), () => FakeServer()
      ..answers['GET /v1/facts'] = fixture('card_in_circle')
      ..answers['GET /v1/entities'] = fixture('circles')),
  };
  for (final MapEntry(key: name, value: (screen, server)) in screens.entries) {
    testWidgets('$name: big letters on a small phone overflow nothing', (tester) async {
      final s = server();
      // The same answers with names and titles as long as people's really are.
      Object? long(Object? v) => switch (v) {
            final Map<String, Object?> m => {
                for (final e in m.entries)
                  e.key: const {'title', 'entity', 'canonical_name', 'gift', 'hint', 'b_name'}
                          .contains(e.key) && e.value is String && e.value != 'me'
                      ? '${e.value} Subramaniam Venkataraman the third' : long(e.value),
              },
            final List<Object?> l => [for (final x in l) long(x)],
            _ => v,
          };
      for (final MapEntry(:key, :value) in {...s.answers}.entries) {
        s.answers[key] = (Seen r) =>
            long(value is Object? Function(Seen) ? value(r) : value);
      }
      await _show(tester, screen, s, size: const Size(320, 640), text: 1.6);
      final scroll = find.byType(Scrollable).last;
      for (var i = 0; i < 10; i++) {
        await tester.drag(scroll, const Offset(0, -300), warnIfMissed: false);
        await tester.pump();
      }
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
    });

    testWidgets('$name: a server older than the app still fills it', (tester) async {
      final s = server();
      const newer = {'title', 'strip', 'gift', 'said', 'hint', 'a_is', 'b_is', 'dow', 'num'};
      for (final MapEntry(:key, :value) in {...s.answers}.entries) {
        s.answers[key] = (Seen r) =>
            _without(newer, value is Object? Function(Seen) ? value(r) : value);
      }
      await _show(tester, screen, s);
      expect(tester.takeException(), isNull);
      expect(find.byType(Bubble).evaluate().isNotEmpty
          || find.byType(SliverRowCard).evaluate().isNotEmpty, isTrue);
    });
  }
}
