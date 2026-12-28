import 'dart:async';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:material_ui/material_ui.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/features/people/person_screen.dart';
import 'package:relationos/features/people/photos.dart';
import 'package:relationos/features/talk/results.dart';
import 'package:relationos/core/api/models.dart';
import 'package:relationos/features/you/you_screen.dart';
import 'package:relationos/ui/widgets.dart';

import 'support.dart';

Json photo(int id, {String? caption}) => {'media_id': id, 'caption': caption,
    'said': '12 Jul', 'tg_file_id': null, 'url': '/v1/media/file/$id'};

FakeServer _with(List<Json> photos) => FakeServer()
  ..answers['GET /v1/facts'] = {...fixture('card'), 'photos': photos};

Future<void> _open(WidgetTester tester, FakeServer server, Widget screen,
    {FakeCamera? camera}) async {
  PaintingBinding.instance.imageCache.clear();
  await tester.binding.setSurfaceSize(const Size(412, 1400));
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(services(server, camera: camera, child: MaterialApp(
    builder: (c, child) => MediaQuery(
        data: MediaQuery.of(c).copyWith(disableAnimations: true), child: child!),
    home: screen,
  )));
  await _settle(tester);
}

/// Pictures are decoded for real, outside the test's clock.
Future<void> _settle(WidgetTester tester) async {
  for (var i = 0; i < 4; i++) {
    await tester.runAsync(() => Future<void>.delayed(const Duration(milliseconds: 10)));
    await tester.pump(const Duration(milliseconds: 400));
  }
}

List<String> _asked(FakeServer s) => [
      for (final r in s.seen)
        if (r.path.startsWith('/v1/media/file/')) r.path.split('/').last,
    ];

void main() {
  testWidgets('a page shows its photos, the newest as its face, each fetched once', (tester) async {
    final server = _with([photo(9, caption: 'at the gym'), photo(4)]);
    await _open(tester, server, const PersonScreen(1, 'Arjun Rao'));
    expect(find.byType(PhotoTile), findsNWidgets(2));
    expect(tester.widget<Avatar>(find.byType(Avatar).first).photo, isNotNull);
    expect(_asked(server)..sort(), ['4', '9']);
    expect(server.seen.where((r) => r.path.endsWith('/file/9')).first.headers['X-User-Id'],
        'telegram:42', reason: 'a picture is as private as a note');
    await tester.tap(find.byType(PhotoTile).first);
    await _settle(tester);
    expect(find.text('at the gym · 12 Jul'), findsOneWidget);
  });

  testWidgets('a crowd of photos asks only for the ones in sight', (tester) async {
    final server = _with([for (var i = 200; i > 0; i--) photo(i)]);
    await _open(tester, server, const PersonScreen(1, 'Arjun Rao'));
    expect(_asked(server).toSet().length, lessThan(12));
  });

  testWidgets('nobody pictured yet: initials, and a way to add one', (tester) async {
    final server = _with([]);
    await _open(tester, server, const PersonScreen(1, 'Arjun Rao'));
    expect(tester.widget<Avatar>(find.byType(Avatar).first).photo, isNull);
    expect(find.byTooltip('Add a photo'), findsOneWidget);
    expect(_asked(server), isEmpty);
  });

  for (final (label, opened) in [('Take a photo', 'camera'), ('Choose a photo', 'gallery')]) {
    testWidgets('$label: it goes on this page, by id, and the page is read again', (tester) async {
      final server = _with([]);
      final camera = FakeCamera(photo: (name: 'IMG_1.jpg', bytes: onePixel));
      await _open(tester, server, const PersonScreen(1, 'Arjun Rao'), camera: camera);
      final reads = server.seen.where((r) => r.path == '/v1/facts').length;
      await tester.tap(find.byTooltip('Add a photo'));
      await _settle(tester);
      await tester.tap(find.text(label));
      await _settle(tester);
      expect(camera.opened, [opened]);
      final sent = server.seen.singleWhere((r) => r.method == 'POST' && r.path == '/v1/media');
      expect(sent.body, allOf(contains('name="entity_id"\r\n\r\n${fixture('card')['entity_id']}'),
          contains('filename="IMG_1.jpg"')));
      expect(find.text('✓ photo saved'), findsOneWidget);
      expect(server.seen.where((r) => r.path == '/v1/facts').length, reads + 1);
    });
  }

  testWidgets('backing out, or a phone with no camera, sends nothing', (tester) async {
    for (final camera in [FakeCamera(),
        FakeCamera(trouble: PlatformException(code: 'no_available_camera'))]) {
      final server = _with([]);
      await _open(tester, server, const PersonScreen(1, 'Arjun Rao'), camera: camera);
      await tester.tap(find.byTooltip('Add a photo'));
      await _settle(tester);
      await tester.tap(find.text('Take a photo'));
      await _settle(tester);
      expect(server.seen.where((r) => r.method == 'POST'), isEmpty);
      expect(tester.takeException(), isNull);
    }
    expect(find.text('Your phone would not open that'), findsOneWidget);
  });

  testWidgets('a slow upload cannot be started twice', (tester) async {
    final server = _with([]);
    final gate = Completer<void>();
    server.hold = (r) => r.method == 'POST' ? gate.future : null;
    await _open(tester, server, const PersonScreen(1, 'Arjun Rao'),
        camera: FakeCamera(photo: (name: 'a.jpg', bytes: onePixel)));
    await tester.tap(find.byTooltip('Add a photo'));
    await _settle(tester);
    await tester.tap(find.text('Take a photo'));
    await _settle(tester);
    await tester.tap(find.byTooltip('Add a photo'));
    await _settle(tester);
    expect(find.text('Take a photo'), findsNothing);
    gate.complete();
    await _settle(tester);
    expect(server.seen.where((r) => r.method == 'POST').length, 1);
  });

  testWidgets('what the server refuses is said in its words', (tester) async {
    for (final (answer, said) in [
      (refused(422, 'that file is not a photo I can keep'), 'that file is not a photo I can keep'),
      (http.Response('Content Too Large', 413), 'That file is too big for your server.'),
    ]) {
      final server = _with([])..answers['POST /v1/media'] = answer;
      await _open(tester, server, const PersonScreen(1, 'Arjun Rao'),
          camera: FakeCamera(photo: (name: 'a.jpg', bytes: onePixel)));
      await tester.tap(find.byTooltip('Add a photo'));
      await _settle(tester);
      await tester.tap(find.text('Choose a photo'));
      await _settle(tester);
      expect(find.text(said), findsOneWidget);
    }
  });

  testWidgets('removing asks first', (tester) async {
    final server = _with([photo(9)]);
    await _open(tester, server, const PersonScreen(1, 'Arjun Rao'));
    await tester.tap(find.byType(PhotoTile));
    await _settle(tester);
    await tester.tap(find.byTooltip('Remove'));
    await _settle(tester);
    await tester.tap(find.text('Keep it'));
    await _settle(tester);
    expect(server.seen.where((r) => r.method == 'POST'), isEmpty);
    await tester.tap(find.byTooltip('Remove'));
    await _settle(tester);
    await tester.tap(find.text('Remove'));
    await _settle(tester);
    expect(server.seen.where((r) => r.method == 'POST').single.path, '/v1/forget-media/9');
    expect(find.byType(PhotoScreen), findsNothing);
  });

  testWidgets('a picture that is gone or garbled breaks nothing, and is asked for again',
      (tester) async {
    for (final broken in <Object>[404, 503, http.Response('<html>', 200)]) {
      final server = _with([photo(9)])..prefixAnswers['GET /v1/media/file/'] = broken;
      await _open(tester, server, const PersonScreen(1, 'Arjun Rao'));
      expect(find.byIcon(Icons.broken_image_outlined), findsOneWidget);
      expect(find.text('AR'), findsWidgets, reason: 'the initials stay underneath');
      expect(tester.takeException(), isNull);
      server.prefixAnswers['GET /v1/media/file/'] = http.Response.bytes(onePixel, 200);
      await tester.tap(find.byType(PhotoTile));
      await _settle(tester);
      expect(_asked(server).length, greaterThan(1));
      expect(find.text("I can't show this one"), findsNothing);
      await tester.pumpWidget(const SizedBox());
    }
  });

  testWidgets('your own photos are on You', (tester) async {
    final server = FakeServer()
      ..answers['GET /v1/facts'] = {...fixture('card_me'), 'photos': [photo(3)]};
    await _open(tester, server, const Scaffold(body: YouScreen()));
    expect(find.byType(PhotoTile), findsOneWidget);
    expect(find.byTooltip('Add a photo'), findsOneWidget);
  });

  group('"show me a photo of Arjun"', () {
    Future<FakeServer> ask(WidgetTester tester, Object answer, [String name = 'Arjun Rao']) async {
      final server = FakeServer()..prefixAnswers['GET /v1/media/'] = answer;
      await _open(tester, server, Scaffold(body: MessageResultView(
          MessageResult({'intent': 'photo', 'person': name}), onFix: () {})));
      return server;
    }

    testWidgets('shows them', (tester) async {
      final server = await ask(tester, fixture('photos'));
      expect(find.text('Here is Arjun Rao'), findsOneWidget);
      expect(find.byType(PhotoTile), findsOneWidget);
      expect(server.seen.first.path, '/v1/media/Arjun%20Rao');
    });

    testWidgets('two of that name: which one is asked, and a tap opens them', (tester) async {
      await ask(tester, {'person': 'Arjun', 'media': <Json>[], 'ambiguous': {
        'reference': 'Arjun', 'candidates': [
          {'id': 1, 'name': 'Arjun', 'kind': 'person', 'hint': 'works at Zoho'},
          {'id': 2, 'name': 'Arjun', 'kind': 'person', 'hint': 'chess'}]}}, 'Arjun');
      expect(find.text('Which Arjun did you mean?'), findsOneWidget);
      await tester.tap(find.byType(TieChip).last);
      await _settle(tester);
      expect(find.byType(PersonScreen), findsOneWidget);
    });

    testWidgets('nobody, or no photo, is said', (tester) async {
      await ask(tester, refused(404, 'no photos of Meera yet'), 'Meera');
      expect(find.text('no photos of Meera yet'), findsOneWidget);
    });

    testWidgets('any name reaches the server whole', (tester) async {
      final server = await ask(tester, fixture('photos'), 'A/C? #1 മീര');
      expect(Uri.decodeComponent(server.seen.first.path.split('/').last), 'A/C? #1 മീര');
    });
  });
}
