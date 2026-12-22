// How the people map finds its shape: nobody on top of anybody whatever the
// graph, everyone makes room when someone is pulled, and thousands of them
// cost no more than a frame has.
import 'dart:math';

import 'package:flutter_test/flutter_test.dart';
import 'package:relationos/features/people/map_physics.dart';

/// Ticks until it stands still; a map that never does is a battery drained.
int _settle(MapPhysics map, {int most = 1200}) {
  var ticks = 0;
  while (!map.settled) {
    map.tick();
    expect(++ticks, lessThan(most), reason: 'it never comes to rest');
  }
  return ticks;
}

double _between(MapPhysics map, int i, int j) =>
    sqrt(pow(map.x(i) - map.x(j), 2) + pow(map.y(i) - map.y(j), 2));

double _closest(MapPhysics map) {
  var best = double.infinity;
  for (var i = 0; i < map.length; i++) {
    for (var j = 0; j < i; j++) {
      best = min(best, _between(map, i, j));
    }
  }
  return best;
}

List<(double, double)> _spots(MapPhysics map) =>
    [for (var i = 0; i < map.length; i++) (map.x(i), map.y(i))];

/// A messy life: a few hubs, chains, cross ties, two ties for one pair,
/// people tied to themselves, strays, ties to someone who is not there.
(List<int>, List<(int, int)>) _life(Random random, int n) {
  final ids = [for (var i = 0; i < n; i++) i * 7 + 3]..shuffle(random);
  int any([int? most]) => ids[random.nextInt(most ?? n)];
  return (ids, [
    for (var i = 1; i < n; i++)
      if (random.nextInt(15) > 0)
        (random.nextBool() ? any(min(i, 4)) : any(i), ids[i]),
    for (var i = 0; i < n ~/ 4; i++) (any(), any()),
    if (n > 1) ...[(ids[0], ids[1]), (ids[1], ids[0]), (ids[0], ids[1])],
    (ids[0], ids[0]),
    (ids[0], -99),
  ]);
}

void main() {
  test('any graph: everyone somewhere, nobody on anybody, at rest, and the '
      'same graph the same way', () {
    final random = Random(7);
    for (var round = 0; round < 60; round++) {
      final (ids, edges) = _life(random, 1 + random.nextInt(round < 50 ? 40 : 220));
      final center = ids[random.nextInt(ids.length)];
      final map = MapPhysics()..adopt(center, ids, edges);
      _settle(map);
      expect(_spots(map).every((s) => s.$1.isFinite && s.$2.isFinite), isTrue);
      expect(_closest(map), greaterThan(map.spacing * .9), reason: 'round $round');
      final again = MapPhysics()..adopt(center, ids, edges);
      _settle(again);
      expect(_spots(again), _spots(map));
    }
  });

  test('nobody, one, two, and two hundred who all start on one spot', () {
    final map = MapPhysics()..adopt(1, [], []);
    expect(map.settled, isTrue);
    map.tick();
    map.adopt(1, [1], []);
    _settle(map);
    expect(map.length, 1);
    map.adopt(1, [1, 2], [(1, 2)]);
    _settle(map);
    expect(_between(map, 0, 1), greaterThan(80));
    // Dropped on top of one another, one after the other.
    map.adopt(0, [for (var i = 0; i < 200; i++) i], []);
    for (var i = 0; i < 200; i++) {
      map.hold(i, 5, 5);
    }
    map.release();
    _settle(map);
    expect(_closest(map), greaterThan(map.spacing * .9));
  });

  test('two ties between two people are one rope', () {
    final map = MapPhysics()..adopt(1, [1, 2, 3], [(1, 2), (2, 1), (1, 2), (3, 3), (1, 9)]);
    expect(map.ties, 1);
    expect(map.degree(map.indexOf(1)!), 1);
    expect(map.degree(map.indexOf(3)!), 0);
  });

  test('pulled: they stay under the finger, their people come along, everyone '
      'makes room, and it rests again once let go', () {
    final map = MapPhysics()
      ..adopt(0, [for (var i = 0; i < 30; i++) i],
          [for (var i = 1; i < 20; i++) (0, i), for (var i = 20; i < 30; i++) (1, i)]);
    _settle(map);
    final friend = map.indexOf(25)!, hub = map.indexOf(1)!;
    final before = (map.x(friend), map.y(friend));
    for (var step = 1; step <= 120; step++) {
      map.hold(hub, 12.0 * step, -9.0 * step);
      map.tick();
      expect((map.x(hub), map.y(hub)), (12.0 * step, -9.0 * step));
    }
    for (var i = 0; i < 120; i++) {
      map.tick();               // the finger rests there: nobody gives up
    }
    expect(map.settled, isFalse);
    expect(map.x(friend) - before.$1, greaterThan(300));
    expect(map.y(friend) - before.$2, lessThan(-200));
    map.release();
    _settle(map);
    expect(_closest(map), greaterThan(map.spacing * .9));
  });

  test('the graph changes under it: whoever was there keeps their place, a new '
      'one comes in beside their own', () {
    final random = Random(11);
    var (ids, edges) = _life(random, 60);
    final map = MapPhysics()..adopt(ids.first, ids, edges);
    _settle(map);
    for (var round = 0; round < 25; round++) {
      final was = {for (var i = 0; i < map.length; i++) map.idAt(i): (map.x(i), map.y(i))};
      final gone = ids[1 + random.nextInt(ids.length - 1)];
      final fresh = 10000 + round, host = ids.first;
      ids = [...ids.where((i) => i != gone), fresh]..shuffle(random);
      edges = [...edges, (host, fresh)];
      map.adopt(host, ids, edges);
      expect(map.length, ids.length);
      expect(map.indexOf(gone), isNull);
      for (final id in ids.where((i) => i != fresh)) {
        final i = map.indexOf(id)!;
        expect((map.x(i), map.y(i)), was[id]);
      }
      expect(_between(map, map.indexOf(fresh)!, map.indexOf(host)!),
          lessThan(map.spacing * 1.01));
      _settle(map);
      expect(_closest(map), greaterThan(map.spacing * .9));
    }
  });

  test('the same graph read again moves nobody, at rest or on the way', () {
    final (ids, edges) = _life(Random(4), 50);
    final map = MapPhysics()..adopt(ids.first, ids, edges);
    final other = MapPhysics()..adopt(ids.first, ids, edges);
    for (var i = 0; i < 40; i++) {
      map.tick();
      other.tick();
      if (i % 9 == 0) map.adopt(ids.first, [...ids], [...edges]);
    }
    expect(_spots(map), _spots(other));
    _settle(map);
    final still = _spots(map);
    map.adopt(ids.first, ids, edges);
    expect(map.settled, isTrue);
    expect(_spots(map), still);
  });

  test('someone deleted while they were being pulled lets the map rest', () {
    final map = MapPhysics()..adopt(1, [1, 2, 3], [(1, 2), (1, 3)]);
    map.hold(map.indexOf(3)!, 400, 0);
    map.adopt(1, [1, 2], [(1, 2)]);
    _settle(map);
  });

  test('ten times the people is nowhere near a hundred times the work', () {
    double cost(int n) {
      final (ids, edges) = _life(Random(3), n);
      final map = MapPhysics()..adopt(ids.first, ids, edges);
      for (var i = 0; i < 30; i++) {
        map.tick();
      }
      // The quickest of many: what a tick costs, not what else the machine does.
      var best = 1 << 30;
      final clock = Stopwatch();
      for (var i = 0; i < 40; i++) {
        clock..reset()..start();
        map.tick();
        best = min(best, clock.elapsedMicroseconds);
      }
      return best.toDouble();
    }

    cost(500);                                     // warmed up
    expect(cost(5000) / cost(500), lessThan(40));
  });
}
