// "Same person?" and Pip's week, over real server answers.
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/features/people/people_screen.dart';
import 'package:relationos/features/people/person_screen.dart';
import 'package:relationos/features/people/same_person_screen.dart';
import 'package:relationos/features/you/files.dart';
import 'package:relationos/features/you/recap_screen.dart';
import 'package:relationos/features/you/settings_screen.dart';
import 'package:relationos/ui/theme.dart';
import 'package:relationos/ui/widgets.dart';

import 'support.dart';

Future<FakeServer> _show(WidgetTester tester, Widget screen, FakeServer s, {Files? files}) async {
  await tester.binding.setSurfaceSize(const Size(430, 2000));
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(services(s, files: files, child: MaterialApp(
    theme: buildTheme(),
    builder: (context, child) => MediaQuery(
        data: MediaQuery.of(context).copyWith(disableAnimations: true), child: child!),
    home: Scaffold(body: screen),
  )));
  await tester.pumpAndSettle();
  return s;
}

/// A server holding [pairs], each answered at most once.
class _Pairs {
  _Pairs(List<Json> pairs) : open = [...pairs];
  final List<Json> open;
  final Map<int, bool> answered = {};

  FakeServer server() => FakeServer()
    ..answers['GET /v1/same-person'] = ((Seen _) => {'questions': open, 'total': open.length})
    ..prefixAnswers['POST /v1/same-person/'] = (Seen r) {
      final id = int.parse(r.path.split('/').last);
      final at = open.indexWhere((q) => q['id'] == id);
      if (at < 0) return refused(404, 'no open question: $id');
      open.removeAt(at);
      answered[id] = (r.body! as Json)['same']! as bool;
      return fixture('same_person_answer');
    };
}

Json _pair(int id, String a, String b, {bool shared = false}) => {
      'id': id, 'reason': shared ? 'identifier' : 'name',
      'a': {'id': id * 10, 'name': a, 'kind': 'person', 'hint': 'your friend', 'contacts': ['1']},
      'b': {'id': id * 10 + 1, 'name': b, 'kind': 'person', 'hint': null, 'contacts': <String>[]},
    };

void main() {
  testWidgets('each side says what tells it apart; one tap answers it', (tester) async {
    final pairs = _Pairs((fixture('same_person')['questions']! as List).cast<Json>());
    await _show(tester, const SamePersonScreen(), pairs.server());
    expect(find.text('Mom'), findsOneWidget);
    expect(find.text('Amma'), findsOneWidget);
    expect(find.text('+91 90000 22222'), findsOneWidget);
    expect(find.text('+91 90000 33333'), findsOneWidget);
    expect(find.textContaining('Merge the'), findsNothing, reason: 'only one shares a number');
    await tester.tap(find.text('Same person').first);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Two people').first);
    await tester.pumpAndSettle();
    expect(pairs.answered, {1: true, 2: false});
    expect(find.text('All sorted'), findsOneWidget);
  });

  testWidgets('merging the sure ones asks first, skips the rest, survives a race',
      (tester) async {
    final pairs = _Pairs([_pair(1, 'Mom', 'Amma', shared: true), _pair(2, 'Ravi', 'Ravi'),
      _pair(3, 'AJ', 'Arjun', shared: true), _pair(4, 'Dad', 'Appa', shared: true)]);
    await _show(tester, const SamePersonScreen(), pairs.server());
    await tester.tap(find.text('Merge the 3 that share a number or email'));
    await tester.pumpAndSettle();
    expect(find.textContaining('Mom and Amma'), findsOneWidget);
    await tester.tap(find.text('Not yet'));
    await tester.pumpAndSettle();
    expect(pairs.answered, isEmpty);
    // an earlier merge (or the chat) already settled one of them
    pairs.open.removeWhere((q) => q['id'] == 3);
    await tester.tap(find.text('Merge the 3 that share a number or email'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Merge'));
    await tester.pumpAndSettle();
    expect(pairs.answered, {1: true, 4: true});
    expect(find.text('Ravi'), findsNWidgets(2));
  });

  testWidgets('People says when pairs wait, and nothing when none do', (tester) async {
    final pairs = _Pairs([_pair(1, 'Mom', 'Amma', shared: true)]);
    final s = await _show(tester, const PeopleScreen(), pairs.server());
    expect(find.text('Are these two the same person?'), findsOneWidget);
    final people = (fixture('entities')['entities']! as List).length;
    expect(find.byType(CardRow), findsNWidgets(people));
    await tester.tap(find.text('Are these two the same person?'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Two people'));
    await tester.pumpAndSettle();
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(find.text('Are these two the same person?'), findsNothing);
    // a view or a search is about something else: not even asked
    s.seen.clear();
    await tester.tap(find.text('Overdue'));
    await tester.pumpAndSettle();
    expect(s.seen.where((r) => r.path.endsWith('same-person')), isEmpty);
  });

  testWidgets('a server older than the app still lists people', (tester) async {
    await _show(tester, const PeopleScreen(),
        FakeServer()..answers['GET /v1/same-person'] = refused(404, 'Not Found'));
    expect(find.byType(CardRow), findsWidgets);
  });

  testWidgets('an import that was not sure goes straight to asking', (tester) async {
    final pairs = _Pairs((fixture('same_person')['questions']! as List).cast<Json>());
    await _show(tester, const SettingsScreen(), pairs.server()
      ..answers['POST /v1/import/contacts'] = fixture('import_contacts'),
        files: FakeFiles([(name: 'people.csv', bytes: [1])]));
    await tester.tap(find.text('Contacts'));
    await tester.pumpAndSettle();
    expect(find.byType(SamePersonScreen), findsOneWidget);
  });

  testWidgets("Pip's week shows the server's counts and opens people", (tester) async {
    await _show(tester, const RecapScreen(), FakeServer());
    final r = fixture('recap');
    expect(find.text(r['label']! as String), findsOneWidget);
    expect(find.textContaining('I know ${r['people']} people now'), findsOneWidget);
    expect(find.textContaining('means Mom'), findsOneWidget);
    expect(find.text('ticked off'), findsOneWidget);
    await tester.tap(find.text('Mom').first);
    await tester.pumpAndSettle();
    expect(find.byType(PersonScreen), findsOneWidget);
  });

  testWidgets('a first, empty week is quiet, not broken', (tester) async {
    await _show(tester, const RecapScreen(), FakeServer()
      ..answers['GET /v1/due-briefings'] = {'due': <Json>[]}
      ..answers['GET /v1/recap'] = {
        'label': 'Mon 3 May – Sun 9 May', 'people': 0, 'facts': 0, 'new_facts': 0,
        'new_people': {'count': 0, 'people': <Json>[]}, 'names': <Json>[], 'asked': 0,
        'asked_before': 0, 'done': 0, 'missed': 0, 'catch_ups': {'count': 0, 'people': 0},
      });
    expect(find.text('A quiet week for my memory'), findsOneWidget);
    expect(find.text('NEW FACES'), findsNothing);
    expect(find.text('WHAT I LEARNED'), findsNothing);
  });
}
