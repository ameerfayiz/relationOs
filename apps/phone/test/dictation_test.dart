// Talking to the app: the mic turns speech into words on the phone, and the
// words go the same way typed ones do — so a spoken question is answered,
// never filed as a note (the recording build saved every one of them).
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/app/shell.dart';
import 'package:relationos/features/talk/conversation.dart';
import 'package:relationos/features/talk/dictation.dart';
import 'package:relationos/ui/theme.dart';

import 'support.dart';

Future<FakeServer> _open(WidgetTester tester, Dictation dictation) async {
  final s = FakeServer();
  await tester.binding.setSurfaceSize(const Size(430, 1200));
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(services(s,
      dictation: dictation,
      child: MaterialApp(
        theme: buildTheme(),
        builder: (context, child) => MediaQuery(
            data: MediaQuery.of(context).copyWith(disableAnimations: true), child: child!),
        home: const Shell(),
      )));
  await tester.pumpAndSettle();
  return s;
}

Future<void> _tap(WidgetTester tester, String tooltip) async {
  await tester.tap(find.byTooltip(tooltip));
  await tester.pumpAndSettle();
}

final _box = find.descendant(of: find.byType(Conversation), matching: find.byType(TextField));

String _typed(WidgetTester tester) => tester.widget<TextField>(_box).controller!.text;

List<Object?> _sent(FakeServer s) =>
    [for (final r in s.seen) if (r.path == '/v1/message') r.body];

void main() {
  testWidgets('a spoken question from Today: read it, send it, get the answer in Chat',
      (tester) async {
    final s = await _open(tester, FakeDictation(['what do I know about Arjun Rao?']));
    s.answers['POST /v1/message'] = fixture('message_question');
    await _tap(tester, 'Talk to Pip');
    expect(_typed(tester), 'what do I know about Arjun Rao?');
    expect(_sent(s), isEmpty, reason: 'a misheard name can be fixed first');
    await _tap(tester, 'Send');
    expect(_sent(s), [{'text': 'what do I know about Arjun Rao?'}]);
    expect(find.textContaining('knee surgery is in 2d'), findsOneWidget);
  });

  testWidgets('a rambler: several takes join up, and backing out keeps the words',
      (tester) async {
    final s = await _open(tester, FakeDictation(['met Arjun', null, 'his daughter got into med school']));
    for (var i = 0; i < 3; i++) {
      await _tap(tester, 'Talk to Pip');
    }
    await _tap(tester, 'Send');
    expect(_sent(s), [{'text': 'met Arjun his daughter got into med school'}]);
    expect(_typed(tester), isEmpty);
  });

  testWidgets('telling and asking are one conversation, still there after a look at Today',
      (tester) async {
    await _open(tester, FakeDictation(['met Leena']));
    await _tap(tester, 'Talk to Pip');
    await _tap(tester, 'Send');
    await tester.tap(find.text('Today').last);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Chat').last);
    await tester.pumpAndSettle();
    expect(find.text('met Leena'), findsOneWidget);
    expect(find.byType(Conversation), findsOneWidget);
  });

  testWidgets('a phone without a recognizer: says so and opens the keyboard', (tester) async {
    await _open(tester, FakeDictation(const [], false));
    await _tap(tester, 'Talk to Pip');
    expect(find.textContaining('no speech recognizer'), findsOneWidget);
    expect(tester.widget<TextField>(_box).focusNode!.hasFocus, isTrue);
  });

  testWidgets('the platform channel: words trimmed, silence is null, a failure is typed',
      (tester) async {
    final messenger = tester.binding.defaultBinaryMessenger;
    addTearDown(() => messenger.setMockMethodCallHandler(SystemDictation.channel, null));
    void answer(Object? Function() f) =>
        messenger.setMockMethodCallHandler(SystemDictation.channel, (call) async => f());
    const dictation = SystemDictation();
    answer(() => ' met Arjun ');
    expect(await dictation.listen(), 'met Arjun');
    answer(() => null);
    expect(await dictation.listen(), isNull);
    answer(() => ' ');
    expect(await dictation.listen(), isNull);
    answer(() => throw PlatformException(code: 'unavailable'));
    await expectLater(dictation.listen(), throwsA(isA<DictationUnavailable>()));
  });
}
