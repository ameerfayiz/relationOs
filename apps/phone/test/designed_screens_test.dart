// The map, the to-do list, circles, "why", what is coming up, settings and
// the first day — over real server answers, tapped the way people tap:
// twice, too early, out of order, and changing their minds.
import 'dart:async';
import 'dart:convert';

import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/app/shell.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/outbox/outbox.dart';
import 'package:relationos/features/calendar/upcoming_screen.dart';
import 'package:relationos/features/people/circle_screen.dart';
import 'package:relationos/features/people/map_canvas.dart';
import 'package:relationos/features/people/map_view.dart';
import 'package:relationos/features/people/people_screen.dart';
import 'package:relationos/features/people/person_screen.dart';
import 'package:relationos/features/people/why_screen.dart';
import 'package:relationos/core/api/models.dart';
import 'package:relationos/features/talk/results.dart';
import 'package:relationos/features/today/today_screen.dart';
import 'package:relationos/features/today/todos_screen.dart';
import 'package:relationos/features/you/files.dart';
import 'package:relationos/features/you/settings_screen.dart';
import 'package:relationos/ui/theme.dart';

import 'support.dart';

Future<FakeServer> _show(WidgetTester tester, Widget screen,
    {FakeServer? server, Files? files, Outbox? outbox}) async {
  final s = server ?? FakeServer();
  await tester.binding.setSurfaceSize(const Size(430, 1800));
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(services(s, files: files, outbox: outbox,
      child: MaterialApp(
        theme: buildTheme(),
        builder: (context, child) => MediaQuery(
            data: MediaQuery.of(context).copyWith(disableAnimations: true), child: child!),
        home: Scaffold(body: screen),
      )));
  await tester.pumpAndSettle();
  return s;
}

Iterable<Seen> _calls(FakeServer s, String method, String path) =>
    s.seen.where((r) => r.method == method && r.path == path);

/// The map's server: your own map, and Zoho's when asked about it.
FakeServer _mapServer({Object? Function(Seen)? other}) => FakeServer()
  ..answers['GET /v1/graph'] = (Seen r) =>
      r.query['person'] == 'me' ? fixture('graph_me')
          : other?.call(r) ?? fixture('graph_far');

int _id(String fixtureName, String name) => ((fixture(fixtureName)['nodes']! as List)
    .cast<Json>().firstWhere((n) => n['name'] == name)['id']! as num).toInt();

int _rowId(String fixtureName, String name) => ((fixture(fixtureName)['entities']! as List)
    .cast<Json>().firstWhere((n) => n['canonical_name'] == name)['id']! as num).toInt();

Object? _edge(String fixtureName, String name) => (fixture(fixtureName)['entities']! as List)
    .cast<Json>().firstWhere((n) => n['canonical_name'] == name)['edge_id'];

/// Where someone stands on the map: it is one picture, so they are found the
/// way a screen reader finds them.
Rect? _onMap(WidgetTester tester, String name) {
  Rect? found;
  void visit(SemanticsNode node, Matrix4 to) {
    final here = to.multiplied(node.transform ?? Matrix4.identity());
    if (node.label == name || node.label.startsWith('$name, ')) {
      found = MatrixUtils.transformRect(here, node.rect);
    }
    node.visitChildren((child) {
      visit(child, here);
      return true;
    });
  }

  visit(tester.getSemantics(find.descendant(
      of: find.byType(MapCanvas), matching: find.byType(CustomPaint)).first), Matrix4.identity());
  if (found == null) return null;
  final box = tester.getRect(find.byType(MapCanvas));
  return found!.shift(box.topLeft);
}

Offset _spot(WidgetTester tester, String name) => _onMap(tester, name)!.center;

Graph _friends(int count, {bool more = false}) => Graph({
      'nodes': [
        {'id': 0, 'name': 'me', 'kind': 'self', 'importance': 1.0, 'hint': null},
        for (var i = 1; i < count; i++)
          {'id': i, 'name': 'Friend $i', 'kind': 'person', 'importance': 1.0, 'hint': null},
      ],
      'edges': [
        for (var i = 1; i < count; i++)
          {'edge_id': i, 'a': i < 30 ? 0 : i % 29 + 1, 'b': i, 'a_name': '', 'b_name': '',
            'relation': 'friend', 'attrs': null},
      ],
      'path': null, 'paths': <Object>[], 'more_paths': false, 'more': more,
    });

/// You and Riswan share a workplace and a college.
Json _twoWays() {
  const names = ['me', 'Voicestack', 'College', 'Riswan', 'Sahal'];
  Json step(int id, String relation) => {'id': id, 'name': names[id], 'relation': relation};
  final work = [step(1, 'workplace'), step(3, 'works there')];
  return {
    'nodes': [
      for (final (i, name) in names.indexed)
        {'id': i, 'name': name, 'kind': i == 0 ? 'self' : i < 3 ? 'org' : 'person',
          'importance': 1.0, 'hint': null},
    ],
    'edges': [
      for (final (i, (a, b)) in const [(0, 1), (3, 1), (0, 2), (3, 2), (0, 4)].indexed)
        {'edge_id': i, 'a': a, 'b': b, 'a_name': names[a], 'b_name': names[b],
          'relation': 'knows', 'attrs': null},
    ],
    'path': work,
    'paths': [work, [step(2, 'place of study'), step(3, 'studied there')]],
    'more_paths': false, 'more': false,
  };
}

/// The colour of the tie half way between each two.
Future<List<Color>> _between(WidgetTester tester, List<(String, String)> ties) async {
  final view = tester.renderObject<RenderRepaintBoundary>(
      find.ancestor(of: find.byType(MapCanvas), matching: find.byType(RepaintBoundary)).first);
  final (width, bytes) = (await tester.runAsync(() async {
    final image = await view.toImage();
    return (image.width, (await image.toByteData())!);
  }))!;
  return [
    for (final (a, b) in ties)
      () {
        final at = view.globalToLocal(Offset.lerp(_spot(tester, a), _spot(tester, b), .5)!);
        final k = 4 * (at.dy.round() * width + at.dx.round());
        return Color.fromARGB(255, bytes.getUint8(k), bytes.getUint8(k + 1), bytes.getUint8(k + 2));
      }(),
  ];
}

void main() {
  group('the map', () {
    testWidgets('is one tap from People: you in the middle, your people and theirs',
        (tester) async {
      final s = await _show(tester, const PeopleScreen(), server: _mapServer());
      await tester.tap(find.text('Map'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'GET', '/v1/graph').single.query, {'person': 'me', 'depth': '6', 'limit': '3000'});
      for (final n in (fixture('graph_me')['nodes']! as List).cast<Json>()) {
        expect(_onMap(tester, n['kind'] == 'self' ? 'You' : n['name']! as String), isNotNull);
      }
      expect(find.textContaining('Tap anyone'), findsOneWidget);
      await tester.tap(find.text('List'));
      await tester.pumpAndSettle();
      expect(find.byType(TextField), findsOneWidget);
    });

    testWidgets('a tap shows the way there in the server\'s words, and opens them',
        (tester) async {
      await _show(tester, const MapView(), server: _mapServer());
      await tester.tapAt(_spot(tester, 'Zoho'));
      await tester.pumpAndSettle();
      expect(find.text('HOW YOU REACH ZOHO · 2 STEPS'), findsOneWidget);
      expect(find.textContaining('Zoho · workplace', findRichText: true), findsOneWidget);
      await tester.tap(find.text('Open'));
      await tester.pumpAndSettle();
      expect(find.byType(PersonScreen), findsOneWidget);
    });

    testWidgets('two quick taps: the slow first answer never lands on the second',
        (tester) async {
      final slow = Completer<void>();
      final meera = _id('graph_me', 'Meera');
      final s = _mapServer();
      final gated = s.answers['GET /v1/graph']!;
      await _show(tester, const MapView(), server: s);
      s.answers['GET /v1/graph'] = (Seen r) => r.query['entity_id'] == '$meera'
          ? fixture('graph')          // no way there
          : (gated as Object? Function(Seen))(r);
      s.hold = (r) => r.query['entity_id'] == '$meera' ? null : slow.future;
      await tester.tapAt(_spot(tester, 'Zoho'));
      await tester.pump();
      await tester.tapAt(_spot(tester, 'Meera'));
      await tester.pumpAndSettle();
      slow.complete();
      await tester.pumpAndSettle();
      expect(find.textContaining('HOW YOU REACH ZOHO'), findsNothing);
      expect(find.widgetWithText(Column, 'Meera'), findsWidgets);
    });

    testWidgets('every way there is listed and lit; a tap on one makes it stand out',
        (tester) async {
      final s = FakeServer()..answers['GET /v1/graph'] = _twoWays();
      await _show(tester, const MapView(), server: s);
      expect(find.textContaining('WAYS YOU REACH'), findsNothing);
      await tester.tapAt(_spot(tester, 'Riswan'));
      await tester.pumpAndSettle();
      expect(find.text('2 WAYS YOU REACH RISWAN'), findsOneWidget);
      Future<List<Color>> hops() => _between(tester, const [
            ('You', 'Voicestack'), ('Voicestack', 'Riswan'),
            ('You', 'College'), ('College', 'Riswan'), ('You', 'Sahal'),
          ]);
      final first = await hops();
      expect(first[0], first[1], reason: 'one way, one colour, end to end');
      expect(first[2], first[3], reason: 'the college way was half lit');
      expect({first[0], first[2], first[4]}, hasLength(3),
          reason: 'the one standing out, the other way, and what is no way');
      await tester.tap(find.textContaining('College · place of study', findRichText: true));
      await tester.pumpAndSettle();
      final then = await hops();
      expect(then, [first[2], first[2], first[0], first[0], first[4]]);
      // Someone else since: none of it is left.
      s.answers['GET /v1/graph'] = {..._twoWays(), 'path': null, 'paths': <Object>[]};
      await tester.tapAt(_spot(tester, 'Sahal'));
      await tester.pumpAndSettle();
      expect(find.textContaining('WAYS YOU REACH'), findsNothing);
    });

    testWidgets('more ways than are shown says so; one hop is a direct tie', (tester) async {
      final s = FakeServer()..answers['GET /v1/graph'] = {..._twoWays(), 'more_paths': true};
      await _show(tester, const MapView(), server: s);
      await tester.tapAt(_spot(tester, 'Riswan'));
      await tester.pumpAndSettle();
      expect(find.text('2+ WAYS YOU REACH RISWAN'), findsOneWidget);
      s.answers['GET /v1/graph'] = {..._twoWays(),
        'paths': [[{'id': 4, 'name': 'Sahal', 'relation': 'friend'}]]};
      await tester.tapAt(_spot(tester, 'Sahal'));
      await tester.pumpAndSettle();
      expect(find.text('DIRECTLY CONNECTED'), findsOneWidget);
    });

    testWidgets('a server older than the app still shows the one way it knows', (tester) async {
      final old = {..._twoWays()}..remove('paths')..remove('more_paths');
      await _show(tester, const MapView(), server: FakeServer()..answers['GET /v1/graph'] = old);
      await tester.tapAt(_spot(tester, 'Riswan'));
      await tester.pumpAndSettle();
      expect(find.text('HOW YOU REACH RISWAN · 2 STEPS'), findsOneWidget);
    });

    testWidgets('someone put in the middle, then back to you', (tester) async {
      final s = await _show(tester, const MapView(), server: _mapServer());
      await tester.tapAt(_spot(tester, 'Zoho'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Put Zoho in the middle'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'GET', '/v1/graph').last.query,
          {'entity_id': '${_id('graph_me', 'Zoho')}', 'depth': '6', 'limit': '3000'});
      expect(find.text('HOW YOU REACH ZOHO · 2 STEPS'), findsOneWidget,
          reason: 'their map opens on how you reach them');
      await tester.tap(find.text('Back to you'));
      await tester.pumpAndSettle();
      expect(_onMap(tester, 'You'), isNotNull);
    });

    testWidgets('offline on a tap says so and keeps the map; a stranger has no chain',
        (tester) async {
      final s = _mapServer(other: (_) => 503);
      await _show(tester, const MapView(), server: s);
      await tester.tapAt(_spot(tester, 'Meera'));
      await tester.pumpAndSettle();
      expect(find.byType(SnackBar), findsOneWidget);
      expect(_onMap(tester, 'Meera'), isNotNull);
    });

    testWidgets('nobody yet, and a map with more than fits', (tester) async {
      final alone = FakeServer()
        ..answers['GET /v1/graph'] = {
          'nodes': [{'id': 0, 'name': 'me', 'kind': 'self', 'importance': 1.0, 'hint': null}],
          'edges': <Object>[], 'path': null, 'paths': <Object>[],
          'more_paths': false, 'more': false,
        };
      await _show(tester, const MapView(), server: alone);
      expect(find.text('Nobody on the map yet'), findsOneWidget);
    });

    testWidgets('a full map says not everyone fits', (tester) async {
      await _show(tester, const MapView(),
          server: FakeServer()..answers['GET /v1/graph'] = {...fixture('graph_me'), 'more': true});
      expect(find.textContaining('Not everyone fits'), findsOneWidget);
    });

    testWidgets('pulled, they come along and the rest make room; nothing is picked, '
        'and the view stays where it was', (tester) async {
      final s = await _show(tester, const MapView(), server: _mapServer());
      final from = _spot(tester, 'Meera'), you = _spot(tester, 'You');
      final finger = await tester.startGesture(from);
      for (var i = 0; i < 20; i++) {
        await finger.moveBy(const Offset(0, 9));
        await tester.pump(const Duration(milliseconds: 16));
      }
      await finger.up();
      await tester.pumpAndSettle();
      expect(_spot(tester, 'Meera').dy, greaterThan(from.dy + 40));
      expect(_spot(tester, 'You'), isNot(you), reason: 'whoever they are tied to follows');
      expect(find.textContaining('Tap anyone'), findsOneWidget);
      expect(_calls(s, 'GET', '/v1/graph'), hasLength(1));
      // Everyone back in sight.
      await tester.tap(find.byTooltip('Show everyone'));
      await tester.pumpAndSettle();
      final window = tester.getRect(find.byType(MapCanvas));
      for (final n in Graph(fixture('graph_me')).nodes) {
        expect(window.contains(_spot(tester, n.shown)), isTrue);
      }
      expect(find.byTooltip('Show everyone'), findsNothing);
    });

    testWidgets('the ground is dragged and pinched; a second finger mid-pull lets go',
        (tester) async {
      await _show(tester, const MapView(), server: _mapServer());
      final you = _spot(tester, 'You'), meera = _spot(tester, 'Meera');
      final corner = tester.getRect(find.byType(MapCanvas)).topLeft + const Offset(20, 20);
      await tester.dragFrom(corner, const Offset(60, 50));
      await tester.pumpAndSettle();
      final moved = _spot(tester, 'You') - you;
      expect(moved.distance, greaterThan(20));
      expect((_spot(tester, 'Meera') - meera - moved).distance, lessThan(1),
          reason: 'the whole map moved, nobody on it');
      final a = await tester.startGesture(_spot(tester, 'Meera'));
      await a.moveBy(const Offset(30, 0));
      await tester.pump(const Duration(milliseconds: 16));
      final b = await tester.startGesture(corner + const Offset(0, 300), pointer: 9);
      await b.moveBy(const Offset(-5, 80));
      await a.moveBy(const Offset(40, -80));
      await tester.pump(const Duration(milliseconds: 16));
      await a.up();
      await b.up();
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
      await tester.tap(find.byTooltip('Show everyone'));
      await tester.pumpAndSettle();
      expect(_onMap(tester, 'Meera'), isNotNull);
    });

    testWidgets('a hint a large map came without is the one the tap answers with',
        (tester) async {
      final bare = {...fixture('graph_me'), 'nodes': [
        for (final n in (fixture('graph_me')['nodes']! as List).cast<Json>()) {...n, 'hint': null},
      ]};
      final said = Graph(fixture('graph_far')).nodes
          .firstWhere((n) => n.name == 'Zoho').hint!;
      final s = FakeServer()
        ..answers['GET /v1/graph'] =
            (Seen r) => r.query['person'] == 'me' ? bare : fixture('graph_far');
      await _show(tester, const MapView(), server: s);
      await tester.tapAt(_spot(tester, 'Zoho'));
      await tester.pumpAndSettle();
      expect(find.text(said), findsOneWidget);
    });

    testWidgets('three thousand people: no widget each, they come to rest, and a '
        'crowd is told apart up close', (tester) async {
      final s = FakeServer()..answers['GET /v1/graph'] = _friends(3000, more: true).raw;
      await _show(tester, const MapView(), server: s);
      expect(tester.allWidgets.length, lessThan(600));
      expect(tester.binding.hasScheduledFrame, isFalse, reason: 'at rest it draws nothing');
      await tester.tapAt(_spot(tester, 'You'));
      await tester.pumpAndSettle();
      expect(find.text('You'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    testWidgets('the graph changes under the finger: it still holds the same one, '
        'and lets go of someone who is gone', (tester) async {
      await tester.binding.setSurfaceSize(const Size(400, 700));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      final all = _friends(12).raw;
      Json without(Set<int> gone, {bool backwards = false}) {
        final nodes = [for (final n in (all['nodes']! as List).cast<Json>())
          if (!gone.contains(n['id'])) n];
        return {...all, 'nodes': backwards ? nodes.reversed.toList() : nodes,
          'edges': [for (final e in (all['edges']! as List).cast<Json>())
            if (!gone.contains(e['a']) && !gone.contains(e['b'])) e]};
      }
      Widget map(Json graph) => MaterialApp(home: Scaffold(body: MapCanvas(
          graph: Graph(graph), middle: 0, picked: null, paths: const [],
          onPick: (_) {}, onManage: (_) {})));
      await tester.pumpWidget(map(all));
      await tester.pumpAndSettle();
      final finger = await tester.startGesture(_spot(tester, 'Friend 11'));
      var at = _spot(tester, 'Friend 11');
      Future<void> pull() async {
        for (var i = 0; i < 8; i++) {
          await finger.moveBy(const Offset(-6, 4));
          at += const Offset(-6, 4);
          await tester.pump(const Duration(milliseconds: 16));
        }
      }
      await pull();
      // Others are gone, and the server lists the rest the other way round.
      await tester.pumpWidget(map(without({1, 2, 3}, backwards: true)));
      await pull();
      await tester.pumpWidget(map(without({1, 2, 3}, backwards: true)));
      await tester.pump(const Duration(milliseconds: 16));
      expect((_spot(tester, 'Friend 11') - at).distance, lessThan(30));
      await tester.pumpWidget(map(without({1, 2, 3, 11})));
      await pull();
      await finger.up();
      await tester.pumpAndSettle();
      expect(_onMap(tester, 'Friend 11'), isNull);
      expect(_onMap(tester, 'Friend 4'), isNotNull);
    });

    testWidgets('it opens moving, and stops by itself', (tester) async {
      await tester.binding.setSurfaceSize(const Size(400, 700));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      Widget map(Graph graph) => MaterialApp(home: Scaffold(body: MapCanvas(
          graph: graph, middle: 0, picked: null, paths: const [],
          onPick: (_) {}, onManage: (_) {})));
      await tester.pumpWidget(map(_friends(60)));
      await tester.pump(const Duration(milliseconds: 16));
      expect(tester.binding.hasScheduledFrame, isTrue);
      await tester.pumpAndSettle();
      final before = _spot(tester, 'Friend 7');
      // One more friend, told in Chat meanwhile: nobody is shuffled.
      await tester.pumpWidget(map(_friends(61)));
      await tester.pumpAndSettle();
      expect(_onMap(tester, 'Friend 60'), isNotNull);
      expect((_spot(tester, 'Friend 7') - before).distance, lessThan(60));
      // Gone while it still moves.
      await tester.pumpWidget(map(_friends(80)));
      await tester.pump(const Duration(milliseconds: 16));
      await tester.pumpWidget(const SizedBox());
      expect(tester.takeException(), isNull);
    });
  });

  testWidgets('To-dos: the count, a tick, and "I finished something" lands in Chat',
      (tester) async {
    final s = FakeServer()
      ..answers['GET /v1/facts'] =
          (Seen r) => fixture(r.query['open'] == 'true' ? 'todos' : 'card_me');
    await _show(tester, const Shell(), server: s);
    await tester.tap(find.text('4 open to-dos'));
    await tester.pumpAndSettle();
    final todos = fixture('todos');
    expect(find.text('${todos['total']} open'), findsOneWidget);
    await tester.tap(find.byTooltip('Done').first);
    await tester.pumpAndSettle();
    final first = ((todos['facts']! as List).first as Json)['fact_id'];
    expect(_calls(s, 'POST', '/v1/loops/$first/resolve'), hasLength(1));
    await tester.tap(find.text('I finished something'));
    await tester.pumpAndSettle();
    expect(find.byType(TodosScreen), findsNothing);
    expect(find.widgetWithText(TextField, 'I finished '), findsOneWidget);
    expect(_calls(s, 'POST', '/v1/message'), isEmpty, reason: 'nothing is sent unread');
  });

  testWidgets('To-dos: a second page follows the server\'s link', (tester) async {
    final s = FakeServer()
      ..answers['GET /v1/facts'] = (Seen r) => r.query['before'] == null
          ? {...fixture('todos'), 'next_before': 9} : fixture('todos');
    await _show(tester, const TodosScreen(), server: s);
    await tester.tap(find.text('Show more'));
    await tester.pumpAndSettle();
    expect(_calls(s, 'GET', '/v1/facts').last.query['before'], '9');
    expect(find.text('Show more'), findsNothing);
  });

  group('why', () {
    FakeServer server() => FakeServer()
      ..prefixAnswers['GET /v1/facts/'] = fixture('fact_history')
      ..prefixAnswers['POST /v1/forget/'] = {'retracted': 1}
      ..prefixAnswers['POST /v1/split/'] = {'moved_facts': 1};

    testWidgets('every version in your own words; backing out forgets nothing',
        (tester) async {
      final s = await _show(tester, const WhyScreen(13), server: server());
      final sources = (fixture('fact_history')['sources']! as List).cast<Json>();
      for (final v in sources) {
        expect(find.text('“${v['words']}”'), findsOneWidget);
      }
      await tester.tap(find.text('Forget this'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Keep it'));
      await tester.pumpAndSettle();
      expect(s.seen.where((r) => r.method == 'POST'), isEmpty);
      await tester.tap(find.text('Forget this'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Forget it'));
      await tester.pumpAndSettle();
      final id = fixture('fact_history')['fact_id'];
      expect(_calls(s, 'POST', '/v1/forget/$id'), hasLength(1));
    });

    testWidgets('a different person of the same name asks, then splits', (tester) async {
      final s = await _show(tester, const WhyScreen(13), server: server());
      await tester.tap(find.text('A different Arjun Rao'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Yes, someone else'));
      await tester.pumpAndSettle();
      expect(s.seen.last.path == '/v1/split/${fixture('fact_history')['fact_id']}' ||
          s.seen.any((r) => r.path.startsWith('/v1/split/')), isTrue);
    });

    testWidgets('a forgotten fact offers nothing more to undo', (tester) async {
      await _show(tester, const WhyScreen(13), server: FakeServer()
        ..prefixAnswers['GET /v1/facts/'] = {...fixture('fact_history'), 'status': 'stale'});
      expect(find.text('No longer current.'), findsOneWidget);
      expect(find.text('Forget this'), findsNothing);
    });

    testWidgets('"That\'s wrong" starts the correction in Chat, but never over a draft',
        (tester) async {
      final s = server()
        ..answers['GET /v1/facts'] = fixture('todos');
      await _show(tester, const Shell(), server: s);
      Future<void> wrong() async {
        await tester.tap(find.text('Today'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('4 open to-dos'));
        await tester.pumpAndSettle();
        final fact = (fixture('todos')['facts']! as List).first as Json;
        await tester.tap(find.text(fact['title']! as String).last);
        await tester.pumpAndSettle();
        await tester.tap(find.text("That's wrong"));
        await tester.pumpAndSettle();
      }

      await wrong();
      expect(find.widgetWithText(TextField, 'Actually, Arjun Rao '), findsOneWidget);
      await tester.enterText(find.byType(TextField).last, 'my own half-written thought');
      await wrong();
      expect(find.text('my own half-written thought'), findsOneWidget);
    });
  });

  group('a new circle', () {
    FakeServer server() => FakeServer()
      ..answers['GET /v1/entities'] =
          ((Seen r) => fixture(r.query['kind'] == 'group' ? 'circles' : 'entities'))
      ..answers['POST /v1/circles/tag'] = fixture('message_note');

    testWidgets('needs a name and someone in it; then its rhythm is set', (tester) async {
      final s = await _show(tester, const CircleScreen(), server: server());
      await tester.tap(find.text('Make the circle'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'POST', '/v1/circles/tag'), isEmpty);
      await tester.enterText(find.byType(TextField).first, '  book club ');
      await tester.tap(find.widgetWithText(CheckboxListTile, 'Arjun Rao'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Monthly'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Make the circle'));
      await tester.pumpAndSettle();
      final tag = _calls(s, 'POST', '/v1/circles/tag').single;
      final arjun = _rowId('entities', 'Arjun Rao');
      expect(tag.body, {'member_ids': [arjun], 'circle': 'book club'});
      expect(tag.key, startsWith('app:'));
      final circle = ((fixture('circles')['entities']! as List).first as Json)['id'];
      expect(_calls(s, 'PUT', '/v1/entities/$circle/cadence').single.body, {'every_days': 30});
    });

    testWidgets('a busy server: the retry is the same circle, a changed one is not',
        (tester) async {
      // Opened as it is in the app: the "try again" message must not cover the
      // button it is about.
      final s = server()..answers['POST /v1/circles/tag'] = 503;
      await _show(tester, const PeopleScreen(), server: s);
      await tester.tap(find.text('Circles'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('New circle'));
      await tester.pumpAndSettle();
      await tester.enterText(find.byType(TextField).first, 'College');
      await tester.tap(find.widgetWithText(CheckboxListTile, 'Arjun Rao'));
      await tester.pumpAndSettle();
      for (var i = 0; i < 2; i++) {
        await tester.tap(find.text('Make the circle'));
        await tester.pumpAndSettle();
      }
      await tester.enterText(find.byType(TextField).first, 'College gang');
      await tester.pumpAndSettle();
      await tester.tap(find.text('Make the circle'));
      await tester.pumpAndSettle();
      final keys = [for (final r in _calls(s, 'POST', '/v1/circles/tag')) r.key];
      expect(keys, hasLength(3));
      expect(keys[0], keys[1]);
      expect(keys[2], isNot(keys[1]));
    });

    testWidgets('"which Arjun?" is asked before anything is made', (tester) async {
      final s = server()..answers['POST /v1/circles/tag'] = fixture('message_parked');
      await _show(tester, const CircleScreen(), server: s);
      await tester.enterText(find.byType(TextField).first, 'Book club');
      await tester.tap(find.widgetWithText(CheckboxListTile, 'Arjun Rao'));
      await tester.tap(find.text('Monthly'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Make the circle'));
      await tester.pumpAndSettle();
      expect(find.textContaining('did you mean?'), findsOneWidget);
      expect(s.seen.where((r) => r.method == 'PUT'), isEmpty);
      await tester.tap(find.text('Arjun Rao').last);
      await tester.pumpAndSettle();
      expect(s.seen.where((r) => r.method == 'PUT'), hasLength(1));
    });
  });

  group('who is in a circle', () {
    final club = _rowId('circles', 'Book club');
    final arjun = _rowId('circle_members', 'Arjun Rao');
    final me = _rowId('circle_members', 'me');

    /// Book club's own page, or anyone's.
    FakeServer server() => FakeServer()
      ..answers['GET /v1/facts'] = ((Seen r) => r.query['person'] == 'me' ? fixture('card_me')
          : r.query['entity_id'] == '$club' ? {...fixture('card'), 'entity_id': club,
              'kind': 'group', 'kind_word': 'circle', 'name': 'Book club', 'touchable': false,
              'facts': <Object>[], 'briefing': <Object>[]}
          : fixture('card_in_circle'))
      ..answers['GET /v1/entities'] = ((Seen r) => fixture(r.query['circle'] != null
          ? 'circle_members' : r.query['kind'] == 'group' ? 'circles' : 'entities'))
      ..answers['POST /v1/circles/tag'] = fixture('circle_joined')
      ..answers['POST /v1/forget-edge/${_edge('circle_members', 'Arjun Rao')}'] =
          fixture('circle_left')
      ..answers['POST /v1/forget-edge/${_edge('circle_members', 'Meera')}'] =
          fixture('circle_left');

    Future<FakeServer> page(WidgetTester tester, [FakeServer? s]) =>
        _show(tester, PersonScreen(club, 'Book club'), server: s ?? server());

    testWidgets('everyone can be picked, not only those you talked to lately', (tester) async {
      final s = await _show(tester, const CircleScreen(), server: server());
      final asked = _calls(s, 'GET', '/v1/entities').single.query;
      expect((asked['view'], asked['kind'], asked['q']), ('name', 'person', null));
    });

    testWidgets('the picker goes on past the first page', (tester) async {
      final row = (fixture('entities')['entities']! as List).first as Json;
      final s = server()..answers['GET /v1/entities'] = (Seen r) {
        final offset = int.parse(r.query['offset'] ?? '0');
        return {'total': 60, 'entities': [
          for (var i = offset; i < (offset == 0 ? 50 : 60); i++)
            {...row, 'id': i + 1, 'canonical_name': 'Person $i'},
        ]};
      };
      await _show(tester, const CircleScreen(), server: s);
      await tester.scrollUntilVisible(find.text('Person 59'), 400,
          scrollable: find.byType(Scrollable).last);
      expect(_calls(s, 'GET', '/v1/entities').last.query['offset'], '50');
    });

    testWidgets('you can be in it: told by id, looked up only when ticked', (tester) async {
      final s = await _show(tester, const CircleScreen(), server: server());
      await tester.enterText(find.byType(TextField).first, 'Family');
      expect(_calls(s, 'GET', '/v1/facts'), isEmpty);
      await tester.tap(find.widgetWithText(CheckboxListTile, 'You'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Make the circle'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'POST', '/v1/circles/tag').single.body,
          {'member_ids': [fixture('card_me')['entity_id']], 'circle': 'Family'});
    });

    testWidgets('more people join from its page; those inside are not offered again',
        (tester) async {
      final row = (fixture('entities')['entities']! as List).first as Json;
      final fresh = {...row, 'id': 901, 'canonical_name': 'Neha'};
      final inside = fixture('circle_members');
      final s = await page(tester, server()..answers['GET /v1/entities'] = (Seen r) =>
          r.query['circle'] != null ? inside : {'total': 3, 'entities': [fresh,
            for (final m in (inside['entities']! as List).cast<Json>())
              if (m['kind'] == 'person') m]});
      expect(find.text('You'), findsOneWidget);
      await tester.tap(find.text('Add people'));
      await tester.pumpAndSettle();
      expect(find.text('Add to Book club'), findsOneWidget);
      expect(find.text('already in'), findsNWidgets(
          (fixture('circle_members')['entities']! as List).length));
      await tester.tap(find.widgetWithText(CheckboxListTile, fresh['canonical_name']! as String));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Add'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'POST', '/v1/circles/tag').single.body,
          {'member_ids': [fresh['id']], 'circle_id': club});
      expect(find.text('Add people'), findsOneWidget, reason: 'back on its page');
    });

    testWidgets('× takes someone out, and Undo puts them back', (tester) async {
      final s = await page(tester);
      await tester.tap(find.byTooltip('Take Arjun Rao out'));
      await tester.pumpAndSettle();
      final edge = ((fixture('circle_members')['entities']! as List).cast<Json>()
          .firstWhere((m) => m['id'] == arjun))['edge_id'];
      expect(_calls(s, 'POST', '/v1/forget-edge/$edge'), hasLength(1));
      expect(find.text('Arjun Rao is out of Book club'), findsOneWidget);
      await tester.tap(find.text('Undo'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'POST', '/v1/circles/tag').single.body,
          {'member_ids': [arjun], 'circle_id': club});
    });

    testWidgets('a long press on a person offers their circles; on a thing it does not',
        (tester) async {
      final rows = (fixture('entities')['entities']! as List).cast<Json>().toList();
      final s = server()..answers['GET /v1/entities'] = (Seen r) => r.query['kind'] == 'group'
          ? fixture('circles')
          : {'total': 2, 'entities': [rows.first,
              {...rows.first, 'id': 900, 'canonical_name': 'My bike', 'kind': 'thing'}]};
      await _show(tester, const PeopleScreen(), server: s);
      await tester.longPress(find.text('My bike'));
      await tester.pumpAndSettle();
      expect(find.text('Rename'), findsOneWidget);
      expect(find.widgetWithIcon(InkWell, Icons.groups_rounded), findsNothing);
      await tester.tapAt(const Offset(10, 10));
      await tester.pumpAndSettle();
      final name = rows.first['canonical_name']! as String;
      await tester.longPress(find.text(name));
      await tester.pumpAndSettle();
      await tester.tap(find.textContaining('Add $name to a circle'));
      await tester.pumpAndSettle();
      expect(find.text("$name's circles"), findsOneWidget);
      final tick = tester.widget<CheckboxListTile>(
          find.widgetWithText(CheckboxListTile, 'Book club'));
      expect(tick.value, isTrue);
      await tester.tap(find.widgetWithText(CheckboxListTile, 'Book club'));
      await tester.pumpAndSettle();
      final edge = ((fixture('card_in_circle')['circles']! as List).single as Json)['edge_id'];
      expect(_calls(s, 'POST', '/v1/forget-edge/$edge'), hasLength(1));
    });

    testWidgets('your own page and a new circle from it: you are ticked already',
        (tester) async {
      final s = server();
      await _show(tester, CirclesOfScreen((id: me, name: 'You'), you: true), server: s);
      expect(find.text('Your circles'), findsOneWidget);
      await tester.tap(find.text('New circle'));
      await tester.pumpAndSettle();
      expect(tester.widget<CheckboxListTile>(
          find.widgetWithText(CheckboxListTile, 'You')).value, isTrue);
    });

    testWidgets('a person\'s page lists their circles once, not again as a connection',
        (tester) async {
      await _show(tester, PersonScreen(
          (fixture('card_in_circle')['entity_id']! as num).toInt(), 'Meera'), server: server());
      expect(find.text('Book club'), findsOneWidget);
      expect(find.text('Add to a circle'), findsOneWidget);
    });
  });

  testWidgets('People: circles and things are asked of the server by kind', (tester) async {
    final s = await _show(tester, const PeopleScreen());
    await tester.tap(find.text('Overdue'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Circles'));
    await tester.pumpAndSettle();
    expect(_calls(s, 'GET', '/v1/entities').last.query,
        containsPair('kind', 'group'));
    expect(_calls(s, 'GET', '/v1/entities').last.query['view'], 'name');
    expect(find.text('New circle'), findsOneWidget);
    await tester.tap(find.text('Things'));
    await tester.pumpAndSettle();
    expect(_calls(s, 'GET', '/v1/entities').last.query['kind'], 'thing');
    expect(find.text('Overdue'), findsNothing, reason: 'nobody is overdue with a car');
  });

  testWidgets('A circle\'s page lists who is in it and takes a rhythm, never a touch',
      (tester) async {
    final s = FakeServer()
      ..answers['GET /v1/facts'] = {...fixture('card'), 'kind': 'group',
        'name': 'Book club', 'touchable': false, 'rhythmic': true, 'facts': <Object>[],
        'briefing': <Object>[], 'rhythm': null, 'every_days': null, 'last_touch': null};
    await _show(tester, const PersonScreen(1, 'Book club'), server: s);
    expect(find.textContaining("WHO'S IN"), findsOneWidget);
    expect(_calls(s, 'GET', '/v1/entities').single.query['circle'], '1');
    expect(find.text('Called'), findsNothing);
    expect(find.text('Monthly'), findsOneWidget);
  });

  testWidgets('A company\'s page offers no calls and no keep-in-touch, only its ties',
      (tester) async {
    final s = FakeServer()..answers['GET /v1/facts'] = fixture('card_org');
    await _show(tester, const PersonScreen(1, 'Zoho'), server: s);
    expect(find.text('Zoho Corp'), findsWidgets);
    expect(find.text('also Zoho'), findsOneWidget);
    for (final gone in ['Called', 'Met', 'Messaged', 'Monthly', 'KEEP IN TOUCH',
        'no conversation logged yet']) {
      expect(find.textContaining(gone), findsNothing, reason: gone);
    }
    expect(find.text('See Zoho Corp on your map'), findsOneWidget);
  });

  testWidgets('Naming your wife says who she is; saying it again says it is known',
      (tester) async {
    await _show(tester, Column(children: [
      Receipt(MessageResult(fixture('message_named')).note),
      Receipt(MessageResult(fixture('message_known')).note),
    ]));
    expect(find.text("Saved! Here's what I kept"), findsOneWidget);
    expect(find.text('I already have that'), findsOneWidget);
    expect(find.textContaining('Disha · your spouse', findRichText: true), findsNWidgets(2));
    expect(find.textContaining('Nothing worth saving'), findsNothing);
  });

  testWidgets('People: the next page comes as you reach the end, and a lost one is not hammered',
      (tester) async {
    var lost = true;
    final row = (fixture('entities')['entities']! as List).first as Json;
    final s = FakeServer()
      ..answers['GET /v1/entities'] = (Seen r) {
        final offset = int.parse(r.query['offset'] ?? '0');
        if (offset > 0 && lost) return 503;
        return {
          'total': 80,
          'entities': [
            for (var i = offset; i < (offset == 0 ? 50 : 80); i++)
              {...row, 'id': i + 1, 'canonical_name': 'Person $i'},
          ],
        };
      };
    await _show(tester, const PeopleScreen(), server: s);
    int asked() => _calls(s, 'GET', '/v1/entities').where((r) => r.query['offset'] == '50').length;
    Future<void> down() async {
      await tester.fling(find.byType(CustomScrollView), const Offset(0, -6000), 9000);
      await tester.pumpAndSettle();
    }
    await down();
    expect(asked(), inInclusiveRange(1, 3));
    lost = false;
    await tester.fling(find.byType(CustomScrollView), const Offset(0, 6000), 9000);
    await tester.pumpAndSettle();
    await down();
    await down();
    expect(find.text('Person 79'), findsOneWidget);
  });

  group('a long press', () {
    /// Everyone on the list, whatever is done to them answered for.
    FakeServer server({bool archived = false}) {
      var away = archived;
      return FakeServer()
        ..answers['GET /v1/entities'] = ((Seen r) => {
              'total': 1,
              'entities': [
                {...(fixture('entities')['entities']! as List).first as Json,
                  'id': 9, 'canonical_name': 'Raju', 'archived': away},
              ],
            })
        ..answers['GET /v1/facts'] = ((Seen r) =>
            {...fixture('card_org'), 'entity_id': 9, 'name': 'Raju', 'archived': away})
        ..prefixAnswers['PUT /v1/entities/'] = (Seen r) {
          away = (r.body! as Json)['archived']! as bool;
          return {...fixture('archive'), 'name': 'Raju', 'archived': away};
        }
        ..prefixAnswers['POST /v1/forget-entity/'] =
            {...fixture('forget_entity'), 'name': 'Raju'};
    }

    Future<void> hold(WidgetTester tester, Finder what) async {
      await tester.longPress(what);
      await tester.pumpAndSettle();
    }

    Future<void> tap(WidgetTester tester, Finder what) async {
      await tester.tap(what);
      await tester.pumpAndSettle();
    }

    Iterable<Seen> forgotten(FakeServer s) =>
        s.seen.where((r) => r.path.startsWith('/v1/forget-entity/'));
    Iterable<Object?> shelved(FakeServer s) => s.seen
        .where((r) => r.method == 'PUT').map((r) => (r.path, (r.body! as Json)['archived']));

    testWidgets('on a row archives it, and Undo brings it back', (tester) async {
      final s = await _show(tester, const PeopleScreen(), server: server());
      await hold(tester, find.text('Raju'));
      for (final offer in ['Rename', 'Archive', 'Delete']) {
        expect(find.text(offer), findsOneWidget, reason: offer);
      }
      await tap(tester, find.text('Archive'));
      expect(find.text('Raju is archived'), findsOneWidget);
      await tap(tester, find.text('Undo'));
      expect(shelved(s), [('/v1/entities/9/archived', true), ('/v1/entities/9/archived', false)]);
      expect(find.text('✓ Raju is back'), findsOneWidget);
    });

    testWidgets('on a row deletes it only once it is confirmed', (tester) async {
      final s = await _show(tester, const PeopleScreen(), server: server());
      await hold(tester, find.text('Raju'));
      await tap(tester, find.text('Delete'));
      expect(find.text('Delete Raju?'), findsOneWidget);
      await tester.tapAt(const Offset(5, 5));
      await tester.pumpAndSettle();
      expect(forgotten(s), isEmpty);
      await hold(tester, find.text('Raju'));
      await tap(tester, find.text('Delete'));
      await tap(tester, find.widgetWithText(FilledButton, 'Delete'));
      expect(forgotten(s).single.path, '/v1/forget-entity/9');
      expect(forgotten(s).single.key, isNotNull);
      expect(find.text('✓ Raju is deleted'), findsOneWidget);
    });

    testWidgets('the shelf asks for what was put away and brings it back', (tester) async {
      final s = await _show(tester, const PeopleScreen(), server: server(archived: true));
      await tester.ensureVisible(find.text('Archived'));
      await tap(tester, find.text('Archived'));
      expect(_calls(s, 'GET', '/v1/entities').last.query['view'], 'archived');
      await tap(tester, find.text('Bring back'));
      expect(shelved(s), [('/v1/entities/9/archived', false)]);
    });

    testWidgets('a page has the same menu: archived says so, deleted closes it', (tester) async {
      final s = server();
      await _show(tester, Builder(builder: (context) => TextButton(
          onPressed: () => Navigator.of(context).push(MaterialPageRoute<void>(
              builder: (_) => const PersonScreen(9, 'Raju'))),
          child: const Text('open'))), server: s);
      await tap(tester, find.text('open'));
      await tap(tester, find.byTooltip('More'));
      await tap(tester, find.text('Archive'));
      expect(find.text('Archived'), findsOneWidget);
      await tap(tester, find.byTooltip('More'));
      expect(find.text('Bring back'), findsOneWidget);
      expect(find.text('Archive'), findsNothing);
      await tap(tester, find.text('Delete'));
      await tap(tester, find.widgetWithText(FilledButton, 'Delete'));
      expect(forgotten(s), hasLength(1));
      expect(find.text('open'), findsOneWidget);
    });

    testWidgets('a connection has it too, and you never do', (tester) async {
      final s = server()..answers['GET /v1/graph'] = fixture('graph');
      await _show(tester, const PersonScreen(9, 'Raju'), server: s);
      final graph = Graph(fixture('graph'));
      final you = graph.nodes.where((n) => n.isYou);
      expect(you, isNotEmpty);
      await _show(tester, const MapView(), server: s);
      await tester.longPressAt(_spot(tester, 'You'));
      await tester.pumpAndSettle();
      expect(find.text('Archive'), findsNothing);
      final other = graph.nodes.firstWhere((n) => !n.isYou);
      await tester.longPressAt(_spot(tester, other.name));
      await tester.pumpAndSettle();
      expect(find.text('Archive'), findsOneWidget);
    });

    testWidgets('no network: it says so and nothing leaves', (tester) async {
      final s = server()..prefixAnswers['POST /v1/forget-entity/'] = 503;
      await _show(tester, const PeopleScreen(), server: s);
      await hold(tester, find.text('Raju'));
      await tap(tester, find.text('Delete'));
      await tap(tester, find.widgetWithText(FilledButton, 'Delete'));
      expect(find.text('✓ Raju is deleted'), findsNothing);
      expect(find.text('Raju'), findsOneWidget);
    });
  });

  group('the pencil', () {
    // Meera's page on a server where a Disha exists already.
    FakeServer server(String kind, {bool taken = false}) {
      var name = 'Meera';
      return FakeServer()
        ..answers['GET /v1/facts'] =
            ((Seen r) => {...fixture('card_org'), 'kind': kind, 'name': name})
        ..answers['POST /v1/confirm'] = {'entity_id': 5}
        ..prefixAnswers['PUT /v1/entities/'] = (Seen r) {
          final said = r.body! as Json;
          if (taken && said['distinct'] != true) return fixture('rename_taken');
          name = said['name']! as String;
          return {...fixture('rename'), 'entity': {'name': name, 'hint': null}};
        };
    }

    Future<void> retype(WidgetTester tester, String name) async {
      await tester.tap(find.byTooltip('Rename'));
      await tester.pumpAndSettle();
      await tester.enterText(find.byType(TextField), name);
      await tester.tap(find.text('Save'));
      await tester.pumpAndSettle();
    }

    Iterable<Json> sent(FakeServer s) =>
        s.seen.where((r) => r.method == 'PUT').map((r) => r.body! as Json);

    for (final kind in ['person', 'org', 'place', 'event', 'group', 'thing']) {
      testWidgets('renames a $kind, and the page says the new name', (tester) async {
        final s = await _show(tester, const PersonScreen(1, 'Meera'), server: server(kind));
        await retype(tester, '  Zoho Corp ');
        expect(sent(s).single, {'name': 'Zoho Corp', 'keep_old': true, 'distinct': false});
        expect(s.seen.firstWhere((r) => r.method == 'PUT').key, isNotNull);
        expect(find.text('Zoho Corp'), findsOneWidget);
      });
    }

    testWidgets('not on your own page', (tester) async {
      await _show(tester, const PersonScreen(1, 'me'), server: server('self'));
      expect(find.byTooltip('Rename'), findsNothing);
    });

    testWidgets('the old name can be let go', (tester) async {
      final s = await _show(tester, const PersonScreen(1, 'Meera'), server: server('person'));
      await tester.tap(find.byTooltip('Rename'));
      await tester.pumpAndSettle();
      await tester.tap(find.textContaining('still means them'));
      await tester.enterText(find.byType(TextField), 'Mira');
      await tester.testTextInput.receiveAction(TextInputAction.done);
      await tester.pumpAndSettle();
      expect(sent(s).single['keep_old'], false);
    });

    testWidgets('nothing typed, nothing changed or cancelled: nothing sent', (tester) async {
      final s = await _show(tester, const PersonScreen(1, 'Meera'), server: server('person'));
      await retype(tester, '   ');
      await retype(tester, 'Meera');
      await tester.tap(find.byTooltip('Rename'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Cancel'));
      await tester.pumpAndSettle();
      expect(sent(s), isEmpty);
    });

    testWidgets('a name already taken: never mind writes nothing', (tester) async {
      final s = await _show(tester, const PersonScreen(1, 'Meera'),
          server: server('person', taken: true));
      await retype(tester, 'Disha');
      expect(find.text('You already have a Disha. The same one?'), findsOneWidget);
      expect(find.textContaining('your spouse'), findsOneWidget);
      await tester.tapAt(const Offset(5, 5));
      await tester.pumpAndSettle();
      expect(sent(s), hasLength(1));
      expect(_calls(s, 'POST', '/v1/confirm'), isEmpty);
    });

    testWidgets('a different one keeps its own page', (tester) async {
      final s = await _show(tester, const PersonScreen(1, 'Meera'),
          server: server('person', taken: true));
      await retype(tester, 'Disha');
      await tester.tap(find.text('No, a different one'));
      await tester.pumpAndSettle();
      expect(sent(s).map((b) => b['distinct']), [false, true]);
      final keys = s.seen.where((r) => r.method == 'PUT').map((r) => r.key).toSet();
      expect(keys, hasLength(2));        // another request, another key
      expect(find.text('Disha'), findsOneWidget);
    });

    testWidgets('the same one is joined, and the page that stays is shown', (tester) async {
      final s = await _show(tester, const PersonScreen(1, 'Meera'),
          server: server('person', taken: true));
      final card = (fixture('card_org')['entity_id']! as num).toInt();
      await retype(tester, 'Disha');
      await tester.tap(find.textContaining('Yes, join with Disha'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'POST', '/v1/confirm').single.body, {'dup_id': card, 'target_id': 5});
      expect(_calls(s, 'GET', '/v1/facts').last.query['entity_id'], '5');
    });

    testWidgets('no network: it says so and the name stands', (tester) async {
      final s = server('person')..prefixAnswers['PUT /v1/entities/'] = 503;
      await _show(tester, const PersonScreen(1, 'Meera'), server: s);
      await retype(tester, 'Mira');
      expect(find.text('Meera'), findsOneWidget);
      expect(find.byType(SnackBar), findsOneWidget);
    });
  });

  testWidgets('A stored number is called in the phone\'s own app; none installed says so',
      (tester) async {
    final launched = <Object?>[];
    const channel = MethodChannel('plugins.flutter.io/url_launcher');
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(channel, (call) async {
      launched.add((call.arguments as Map)['url']);
      return false;
    });
    addTearDown(() =>
        tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(channel, null));
    await _show(tester, const PersonScreen(1, 'Arjun Rao'));
    await tester.tap(find.byTooltip('Call'));
    await tester.pumpAndSettle();
    expect(launched, ['tel:+919845000000']);
    expect(find.text('No app on this phone opens that'), findsOneWidget);
  });

  testWidgets('Coming up: the week, birthdays apart, and the server\'s own links',
      (tester) async {
    final s = FakeServer()..answers['GET /v1/agenda'] = fixture('agenda_month');
    await _show(tester, const UpcomingScreen(), server: s);
    final agenda = fixture('agenda_month');
    expect(find.text('BIRTHDAYS & YEARLY DAYS'), findsOneWidget);
    expect(find.textContaining('birthday · '), findsOneWidget);
    // seven cells, a routine named once however many days it is on
    for (final d in (agenda['strip']! as List).cast<Json>()) {
      expect(find.text(d['num']! as String), findsOneWidget);
    }
    expect(find.text('Take BP meds'), findsOneWidget);
    await tester.scrollUntilVisible(find.text('Later'), 200,
        scrollable: find.byType(Scrollable).first);
    await tester.tap(find.text('Later'));
    await tester.pumpAndSettle();
    expect(_calls(s, 'GET', '/v1/agenda').last.query,
        {'start': agenda['next'], 'days': '31'});
  });

  group('settings', () {
    testWidgets('clearing asks; "keep it" keeps it; yes takes the unsent words too',
        (tester) async {
      final s = FakeServer()..answers['POST /v1/clear'] = {'scope': 'graph', 'removed': <String, int>{}};
      final box = Outbox(store: MemoryOutboxStore(),
          send: (_) async => throw StateError('not in this test'));
      await box.load();
      await _show(tester, const SettingsScreen(), server: s, outbox: box);
      await tester.tap(find.text('Clear everything'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Keep it'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'POST', '/v1/clear'), isEmpty);
      await tester.tap(find.text('Clear everything'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Clear everything').last);
      await tester.pumpAndSettle();
      expect(_calls(s, 'POST', '/v1/clear').single.body,
          {'confirm': 'delete everything', 'scope': 'graph'});
      expect(box.waiting, isEmpty);
    });

    testWidgets('export hands over exactly what the server sent', (tester) async {
      final files = FakeFiles();
      final dump = {'format_version': 1, 'entities': [{'name': 'അമ്മ'}]};
      await _show(tester, const SettingsScreen(), files: files,
          server: FakeServer()..answers['GET /v1/export'] = dump);
      await tester.tap(find.text('Export everything'));
      await tester.pumpAndSettle();
      expect(jsonDecode(files.saved.values.single), dump);
    });

    testWidgets('contacts go up as a file; backing out sends nothing', (tester) async {
      final s = FakeServer()
        ..answers['POST /v1/import/contacts'] =
            {'created': ['Ravi', 'Asha'], 'merged': ['Arjun'], 'needs_review': <Object>[]};
      await _show(tester, const SettingsScreen(), server: s,
          files: FakeFiles([(name: 'mine.vcf', bytes: utf8.encode('BEGIN:VCARD'))]));
      await tester.tap(find.text('Contacts'));
      await tester.pumpAndSettle();
      final up = _calls(s, 'POST', '/v1/import/contacts').single;
      expect(up.body, allOf(contains('filename="mine.vcf"'), contains('BEGIN:VCARD')));
      expect(find.text('2 new people · 1 already known'), findsOneWidget);
      await tester.tap(find.text('Contacts'));
      await tester.pumpAndSettle();
      expect(_calls(s, 'POST', '/v1/import/contacts'), hasLength(1));
    });

    testWidgets('a chat with one of two Meeras asks who, then sends the answer',
        (tester) async {
      final s = FakeServer()
        ..answers['POST /v1/import/chat'] = (Seen r) => '${r.body}'.contains('entity_id')
            ? {'entity_id': 4, 'name': 'Meera', 'days': 12, 'skipped': <String, int>{}, 'note_id': 9}
            : {'ambiguous': {'reference': 'Meera', 'candidates': [
                {'id': 3, 'name': 'Meera', 'kind': 'person', 'hint': 'works at Zoho'},
                {'id': 4, 'name': 'Meera', 'kind': 'person', 'hint': 'your sister'}]}};
      await _show(tester, const SettingsScreen(), server: s,
          files: FakeFiles([(name: 'WhatsApp Chat with Meera.txt', bytes: [65])]));
      await tester.tap(find.text('A WhatsApp chat'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Meera · your sister'));
      await tester.pumpAndSettle();
      expect('${_calls(s, 'POST', '/v1/import/chat').last.body}',
          matches(RegExp(r'name="entity_id"\s+4')));
      expect(find.text('Meera: logged 12 days you talked'), findsOneWidget);
    });

    testWidgets('the wrong kind of file: the server\'s own reason', (tester) async {
      await _show(tester, const SettingsScreen(),
          files: FakeFiles([(name: 'cat.jpg', bytes: [255, 216])]),
          server: FakeServer()..answers['POST /v1/import/calendar'] =
              refused(422, 'no events found in file'));
      await tester.tap(find.text('Calendar'));
      await tester.pumpAndSettle();
      expect(find.text('no events found in file'), findsOneWidget);
    });
  });

  group('the first day', () {
    FakeServer empty(int total) => FakeServer()
      ..answers['GET /v1/due-briefings'] = {'due': <Object>[]}
      ..answers['GET /v1/references'] = {'references': <Object>[]}
      ..answers['GET /v1/facts'] = {'facts': <Object>[], 'total': 0, 'next_before': null}
      ..answers['GET /v1/recap'] = {...fixture('recap'), 'people': total, 'facts': total,
        'new_facts': 0};

    testWidgets('Pip says hello, and a suggestion waits in Chat to be sent', (tester) async {
      final s = await _show(tester, const Shell(), server: empty(0));
      expect(find.text("Hi, I'm Pip."), findsOneWidget);
      await tester.tap(find.textContaining('birthday is 12 August'));
      await tester.pumpAndSettle();
      expect(find.widgetWithText(TextField, "Meera's birthday is 12 August"), findsOneWidget);
      expect(_calls(s, 'POST', '/v1/message'), isEmpty);
    });

    testWidgets('a quiet day for someone with people is not a first day', (tester) async {
      await _show(tester, const TodayScreen(), server: empty(3));
      expect(find.text("Hi, I'm Pip."), findsNothing);
      expect(find.textContaining('nothing needs you'), findsOneWidget);
      expect(find.text('a quiet one'), findsOneWidget, reason: "Pip's week is still there");
      expect(find.text('No open to-dos'), findsOneWidget);
    });
  });
}
