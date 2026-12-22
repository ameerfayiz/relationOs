// The screens against real server answers (the fixtures), tapped as a
// person taps them: every action reaches the route the bot and the Mini
// App use, a write carries a fresh key, and nothing is decided on the phone.
import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/features/calendar/routines_screen.dart';
import 'package:relationos/features/calendar/week_screen.dart';
import 'package:relationos/features/people/people_screen.dart';
import 'package:relationos/features/people/person_screen.dart';
import 'package:relationos/features/review/review_screen.dart';
import 'package:relationos/features/talk/conversation.dart';
import 'package:relationos/features/today/today_screen.dart';
import 'package:relationos/features/you/you_screen.dart';
import 'package:relationos/ui/theme.dart';

import 'support.dart';

Future<FakeServer> _show(WidgetTester tester, Widget screen, {FakeServer? server, String? telegramBot = 'relationos_bot'}) async {
  final s = server ?? FakeServer();
  await tester.binding.setSurfaceSize(const Size(430, 2400));
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(services(s, telegramBot: telegramBot,
      child: MaterialApp(
        theme: buildTheme(),
        builder: (context, child) => MediaQuery(
            data: MediaQuery.of(context).copyWith(disableAnimations: true), child: child!),
        home: Scaffold(body: screen),
      )));
  await tester.pumpAndSettle();
  return s;
}

Seen _last(FakeServer s, String method, String prefix) =>
    s.seen.lastWhere((r) => r.method == method && r.path.startsWith(prefix));

void main() {
  testWidgets('Today: the reminder, the person to reach out to, the waiting question',
      (tester) async {
    final s = await _show(tester, const TodayScreen());
    expect(find.text('Call the plumber'), findsOneWidget,
        reason: 'a timed to-do is shown once, not as a reminder AND a date');
    expect(find.text('2 questions waiting'), findsOneWidget);
    expect(find.text('Meera'), findsOneWidget);
    expect(find.text('60 days · you aim for monthly'), findsOneWidget);
    expect(find.text('knee surgery, in 2d'), findsOneWidget);

    await tester.tap(find.text('Done').first);
    await tester.pumpAndSettle();
    expect(_last(s, 'POST', '/v1/loops/').path, '/v1/loops/5/resolve');

    await tester.tap(find.text('In 1 hour'));
    await tester.pumpAndSettle();
    final snooze = _last(s, 'POST', '/v1/facts/');
    expect([snooze.path, snooze.body], ['/v1/facts/5/snooze', {'by': '1h'}]);

    await tester.tap(find.byTooltip('Called Meera'));
    await tester.pumpAndSettle();
    final touch = _last(s, 'POST', '/v1/entities/');
    final meera = (fixture('due_briefings')['due']! as List<Object?>)
        .cast<Map<String, Object?>>()
        .firstWhere((d) => d['reason'] == 'overdue')['entity_id'];
    expect(touch.path, '/v1/entities/$meera/touch');
    expect(touch.body, {'channel': 'call'});
    expect(touch.key, matches(RegExp(r'^app:[0-9a-f]{32}$')));

    await tester.tap(find.text('Not this week'));
    await tester.pumpAndSettle();
    final quiet = _last(s, 'POST', '/v1/entities/');
    expect([quiet.path, quiet.body], ['/v1/entities/$meera/snooze', {'days': 7}]);
  });

  testWidgets('Today: two taps on Called are two actions, each with its own key',
      (tester) async {
    final s = await _show(tester, const TodayScreen());
    await tester.tap(find.byTooltip('Called Meera'));
    await tester.pumpAndSettle();
    await tester.tap(find.byTooltip('Called Meera'));
    await tester.pumpAndSettle();
    final keys = s.seen.where((r) => r.path.endsWith('/touch')).map((r) => r.key).toSet();
    expect(keys, hasLength(2));
  });

  testWidgets('Today: every write reloads what the screen shows', (tester) async {
    final s = await _show(tester, const TodayScreen());
    final reads = s.seen.where((r) => r.path == '/v1/due-briefings').length;
    await tester.tap(find.text('Done').first);
    await tester.pumpAndSettle();
    expect(s.seen.where((r) => r.path == '/v1/due-briefings').length, reads + 1);
  });

  testWidgets('Talk: a note is sent with a key and answered with its receipt',
      (tester) async {
    final s = await _show(tester, const Conversation());
    await tester.enterText(find.byType(TextField), 'met Arjun, his daughter got into med school');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pumpAndSettle();
    final sent = _last(s, 'POST', '/v1/message');
    expect(sent.body, {'text': 'met Arjun, his daughter got into med school'});
    expect(sent.key, startsWith('app:'));
    expect(find.text("Saved! Here's what I kept"), findsOneWidget);
    expect(find.textContaining('daughter got into med school'), findsWidgets);
    expect(find.textContaining('Deep Work'), findsOneWidget, reason: 'a gift is part of the receipt');
  });

  testWidgets('Talk: a namesake parks the note — the user picks, then it is saved',
      (tester) async {
    final s = FakeServer()..answers['POST /v1/message'] = fixture('message_parked');
    await _show(tester, const Conversation(), server: s);
    await tester.enterText(find.byType(TextField), 'another Arjun works at Zoho');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pumpAndSettle();
    expect(find.text('Which Arjun did you mean?'), findsOneWidget);
    expect(find.text('Nothing is saved until you choose.'), findsOneWidget);
    expect(find.text('Someone new'), findsOneWidget);
    await tester.tap(find.text('Arjun Rao'));
    await tester.pumpAndSettle();
    final pick = _last(s, 'POST', '/v1/references/');
    expect([pick.path, pick.body], ['/v1/references/2/select', {'candidate_id': 1}]);
    expect(find.text("Saved! Here's what I kept"), findsOneWidget);
  });

  testWidgets('Talk: "someone new" is an explicit null, never a guess', (tester) async {
    final s = FakeServer()..answers['POST /v1/message'] = fixture('message_parked');
    await _show(tester, const Conversation(), server: s);
    await tester.enterText(find.byType(TextField), 'another Arjun works at Zoho');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Someone new'));
    await tester.pumpAndSettle();
    expect(_last(s, 'POST', '/v1/references/').body, {'candidate_id': null});
  });

  testWidgets('Talk: a finished to-do is offered, and closed only on the tap',
      (tester) async {
    final s = FakeServer()..answers['POST /v1/message'] = fixture('message_done');
    await _show(tester, const Conversation(), server: s);
    await tester.enterText(find.byType(TextField), 'returned his tripod');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pumpAndSettle();
    expect(find.text('DOES THAT FINISH THIS?'), findsOneWidget);
    expect(s.seen.where((r) => r.path.startsWith('/v1/loops/')), isEmpty);
    await tester.tap(find.text('Yes, done'));
    await tester.pumpAndSettle();
    expect(_last(s, 'POST', '/v1/loops/').path, '/v1/loops/3/resolve');
    expect(find.text('✓ ticked off'), findsOneWidget);
  });

  testWidgets('Talk: a question gets the answer, small talk the reply', (tester) async {
    final s = FakeServer()..answers['POST /v1/message'] = fixture('message_question');
    await _show(tester, const Conversation(), server: s);
    await tester.enterText(find.byType(TextField), 'what do I know about Arjun Rao?');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pumpAndSettle();
    expect(find.textContaining('knee surgery is in 2d'), findsOneWidget);
    s.answers['POST /v1/message'] = fixture('message_chitchat');
    await tester.enterText(find.byType(TextField), 'hi');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pumpAndSettle();
    expect(find.textContaining('Good to hear from you'), findsOneWidget);
  });

  testWidgets('Talk offline: kept on the phone, said so, sent by itself later',
      (tester) async {
    final s = FakeServer()..answers['POST /v1/message'] = 503;
    await _show(tester, const Conversation(), server: s);
    await tester.enterText(find.byType(TextField), 'lent Rahul my tripod');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pumpAndSettle();
    expect(find.textContaining('I kept this and will send it by myself'), findsOneWidget);
  });

  testWidgets('Review: every waiting question, answered by a tap', (tester) async {
    final s = await _show(tester, const ReviewScreen());
    expect(find.text('Which Arjun did you mean?'), findsNWidgets(2));
    expect(find.textContaining('person: Arjun; int: chess'), findsOneWidget);
    await tester.tap(find.text('Arjun Rao').last);
    await tester.pumpAndSettle();
    expect(_last(s, 'POST', '/v1/references/').path, '/v1/references/1/select');
  });

  testWidgets('Week: done only where a tap means it — never a routine\'s later day',
      (tester) async {
    final s = await _show(tester, const WeekScreen());
    final agenda = fixture('agenda');
    expect(find.text(agenda['label']! as String), findsOneWidget);
    // today: the plumber (a one-shot) and the meds (a routine, today) —
    // two chips; the meds on later days and the rent (a routine, not today)
    // none: the route settles the occurrence nearest today.
    expect(find.byTooltip('Done'), findsNWidgets(2));
    await tester.tap(find.text('Later'));
    await tester.pumpAndSettle();
    expect(_last(s, 'GET', '/v1/agenda').query['start'], agenda['next'],
        reason: "the week ahead is the server's own link, not today + 7");
  });

  testWidgets('Routines: the strip, done of due, and a chip only when today is open',
      (tester) async {
    final s = await _show(tester, const RoutinesScreen());
    expect(find.text('Take BP meds'), findsOneWidget);
    expect(find.text('Done for today'), findsOneWidget, reason: 'the rent is not due today');
    await tester.tap(find.text('Done for today'));
    await tester.pumpAndSettle();
    expect(_last(s, 'POST', '/v1/loops/').path, '/v1/loops/7/resolve');
  });

  testWidgets('People: the page from the server, and the search goes to it', (tester) async {
    final s = await _show(tester, const PeopleScreen());
    expect(find.text('Arjun Rao'), findsOneWidget);
    expect(find.text('9w ago'), findsOneWidget);
    await tester.enterText(find.byType(TextField), 'arj');
    await tester.pump(const Duration(milliseconds: 300));
    await tester.pumpAndSettle();
    expect(_last(s, 'GET', '/v1/entities').query['q'], 'arj');
    await tester.tap(find.text('Overdue'));
    await tester.pumpAndSettle();
    expect(_last(s, 'GET', '/v1/entities').query['view'], 'overdue');
  });

  testWidgets('Person: the briefing, contacts, gifts, connections; a rhythm is a tap',
      (tester) async {
    final s = await _show(tester, const PersonScreen(1, 'Arjun Rao'));
    expect(find.text('Before you meet'.toUpperCase()), findsOneWidget);
    expect(find.text('+91 98450 00000'), findsOneWidget);
    expect(find.text('Deep Work'), findsOneWidget);
    expect(find.textContaining('friend'), findsWidgets);
    await tester.tap(find.text('Monthly'));
    await tester.pumpAndSettle();
    final put = _last(s, 'PUT', '/v1/entities/');
    expect([put.path, put.body], ['/v1/entities/1/cadence', {'every_days': 30}]);
  });

  testWidgets('You: the profile, devices, and a link that shows the match number',
      (tester) async {
    final s = FakeServer()
      ..answers['GET /v1/facts'] = fixture('card_me')
      ..answers['POST /v1/auth/link'] = fixture('auth_link');
    await _show(tester, const YouScreen(), server: s);
    expect(find.textContaining('Pixel 8'), findsOneWidget);
    expect(find.text('Meera'), findsWidgets);
    await tester.tap(find.text('Link Telegram'));
    await tester.pumpAndSettle();
    expect(find.text(fixture('auth_link')['match']! as String), findsOneWidget);
  });

  testWidgets('You: a build not told the bot\'s name still links — by the code',
      (tester) async {
    final copied = <Object?>[];
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.platform, (call) async {
      if (call.method == 'Clipboard.setData') copied.add((call.arguments as Map)['text']);
      return null;
    });
    addTearDown(() => tester.binding.defaultBinaryMessenger
        .setMockMethodCallHandler(SystemChannels.platform, null));
    await _show(tester, const YouScreen(), telegramBot: null, server: FakeServer()
      ..answers['GET /v1/facts'] = fixture('card_me')
      ..answers['POST /v1/auth/link'] = fixture('auth_link'));
    await tester.tap(find.text('Link Telegram'));
    await tester.pumpAndSettle();
    final command = '/link ${fixture('auth_link')['code']}';
    expect(find.text(command), findsOneWidget);
    expect(find.text(fixture('auth_link')['match']! as String), findsOneWidget);
    await tester.tap(find.text('Copy'));
    await tester.pumpAndSettle();
    expect(copied, [command]);
    expect(tester.takeException(), isNull);
  });

  test('the app computes no dates: every date and distance is the server\'s', () {
    // Invariant 11 for this client, as `app.js` pins it for the Mini App.
    final banned = RegExp(r'DateTime\.parse|\.weekday\b|Duration\(days|'
        r'DateFormat|\.difference\(|\.add\(const Duration\(days');
    final offenders = [
      for (final f in Directory('lib').listSync(recursive: true).whereType<File>())
        if (f.path.endsWith('.dart') && banned.hasMatch(f.readAsStringSync())) f.path,
    ];
    expect(offenders, isEmpty);
  });
}
