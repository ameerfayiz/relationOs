// Talking to the app: the mic turns speech into words on the phone, and the
// words go the same way typed ones do — so a spoken question is answered,
// never filed as a note (the recording build saved every one of them).
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/app/shell.dart';
import 'package:relationos/features/talk/conversation.dart';
import 'package:relationos/features/talk/dictation.dart';
import 'package:relationos/features/talk/listening_screen.dart';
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

  testWidgets('the words show on the listening screen as they are heard', (tester) async {
    final ears = LiveDictation();
    final s = await _open(tester, ears);
    await _tap(tester, 'Talk to Pip');
    expect(find.text('ONE MOMENT'), findsOneWidget, reason: 'Android may be asking first');
    ears.hear!('');
    await tester.pumpAndSettle();
    expect(find.text('LISTENING'), findsOneWidget);
    for (final sofar in ['met Arjun', 'met Arjun for lunch']) {
      ears.hear!(sofar);
      await tester.pumpAndSettle();
      expect(find.textContaining(sofar, findRichText: true), findsOneWidget);
    }
    await _tap(tester, 'Stop');
    expect(ears.stops, 1);
    ears.end('Met Arjun for lunch.');
    await tester.pumpAndSettle();
    expect(find.byType(ListeningScreen), findsNothing);
    expect(_typed(tester), 'Met Arjun for lunch.');
    expect(_sent(s), isEmpty);
  });

  testWidgets('typing instead keeps the words so far and closes the microphone', (tester) async {
    final ears = LiveDictation();
    await _open(tester, ears);
    await _tap(tester, 'Talk to Pip');
    ears.hear!('met Arjun');
    await tester.pumpAndSettle();
    await tester.tap(find.text('Or type it here…'));
    await tester.pumpAndSettle();
    expect(ears.open, isFalse);
    expect(_typed(tester), 'met Arjun');
    expect(tester.widget<TextField>(_box).focusNode!.hasFocus, isTrue);
  });

  testWidgets('leaving forgets this take only, however the screen is left', (tester) async {
    final ears = LiveDictation();
    await _open(tester, ears);
    await _tap(tester, 'Talk to Pip');
    ears.end('met Leena');
    await tester.pumpAndSettle();
    final leave = [
      () => tester.tap(find.byTooltip('Close')),
      () => tester.binding.handlePopRoute(),
      () async => Navigator.of(tester.element(find.byType(ListeningScreen)))
          .popUntil((route) => route.isFirst),
    ];
    for (final go in leave) {
      await _tap(tester, 'Talk to Pip');
      ears.hear!('scrap that');
      await go();
      ears.hear!('scrap that please');       // a late word finds nobody
      await tester.pumpAndSettle();
      expect(ears.open, isFalse);
      expect(find.byType(Shell), findsOneWidget);
      expect(_typed(tester), 'met Leena');
    }
  });

  testWidgets('a long story on a small phone, in big letters: it fits and shows its end',
      (tester) async {
    final ears = LiveDictation();
    await _open(tester, ears);
    await tester.binding.setSurfaceSize(const Size(320, 568));
    tester.platformDispatcher.textScaleFactorTestValue = 1.6;
    addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
    await _tap(tester, 'Talk to Pip');
    ears.hear!(List.filled(80, 'and his daughter got into med school').join(' '));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    final scroll = tester.widget<SingleChildScrollView>(find.descendant(
        of: find.byType(ListeningScreen), matching: find.byType(SingleChildScrollView)));
    expect(scroll.reverse, isTrue);
    expect(tester.getRect(find.byTooltip('Stop')).bottom, lessThan(568));
  });

  for (final trouble in DictationTrouble.values) {
    testWidgets('${trouble.name}: says so and opens the keyboard', (tester) async {
      await _open(tester, FakeDictation(const [], trouble));
      await _tap(tester, 'Talk to Pip');
      expect(find.text(trouble.message), findsOneWidget);
      expect(tester.widget<TextField>(_box).focusNode!.hasFocus, isTrue);
    });
  }

  testWidgets('the platform channel: live words, trimmed; silence is null; trouble is typed',
      (tester) async {
    final messenger = tester.binding.defaultBinaryMessenger;
    const channel = SystemDictation.channel;
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
    final live = <String>[];
    void answer(Object? Function() f) => messenger.setMockMethodCallHandler(channel, (call) async {
          await messenger.handlePlatformMessage(channel.name,
              channel.codec.encodeMethodCall(const MethodCall('words', 'met')), (_) {});
          return f();
        });
    const dictation = SystemDictation();
    answer(() => ' met Arjun ');
    expect(await dictation.listen(live.add), 'met Arjun');
    expect(live, ['met']);
    answer(() => null);
    expect(await dictation.listen(live.add), isNull);
    answer(() => ' ');
    expect(await dictation.listen(live.add), isNull);
    for (final (code, trouble) in [
      ('unavailable', DictationTrouble.unavailable),
      ('refused', DictationTrouble.refused),
      ('failed', DictationTrouble.failed),
      ('something new', DictationTrouble.failed),
    ]) {
      answer(() => throw PlatformException(code: code));
      await expectLater(dictation.listen(live.add), throwsA(trouble));
    }
  });
}
