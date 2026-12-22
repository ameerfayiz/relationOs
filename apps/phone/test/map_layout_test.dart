// Where the map puts people: nobody on top of anybody, whatever the graph.
import 'dart:math';

import 'package:flutter_test/flutter_test.dart';
import 'package:relationos/features/people/map_layout.dart';

double _closest(Map<int, Offset> at) {
  final spots = at.values.toList();
  var best = double.infinity;
  for (var i = 0; i < spots.length; i++) {
    for (var j = i + 1; j < spots.length; j++) {
      best = min(best, (spots[i] - spots[j]).distance);
    }
  }
  return best;
}

void main() {
  test('random graphs: everyone placed once, apart, the center in the middle, '
      'and the same graph draws the same', () {
    final random = Random(7);
    for (var round = 0; round < 400; round++) {
      final n = 1 + random.nextInt(24);
      final nodes = [for (var i = 0; i < n; i++) i * 3];
      // A tree of any shape, plus cross ties, self ties and strays.
      final edges = <(int, int)>[
        for (var i = 1; i < n; i++)
          if (random.nextInt(12) > 0) (nodes[random.nextInt(i)], nodes[i]),
        for (var i = 0; i < random.nextInt(6); i++)
          (nodes[random.nextInt(n)], nodes[random.nextInt(n)]),
        (nodes.first, 9999), // the other end is not on the map
      ];
      final center = nodes[random.nextInt(n)];
      final at = layoutMap(center, nodes, edges);
      expect(at.keys.toSet(), nodes.toSet());
      expect(at[center], Offset.zero);
      if (n > 1) expect(_closest(at), greaterThan(44), reason: 'round $round: $edges');
      expect(layoutMap(center, nodes, edges), at);
    }
  });

  test('a hub of twenty is one ring; a friend of a friend sits further out', () {
    final at = layoutMap(0, [for (var i = 0; i <= 20; i++) i],
        [for (var i = 1; i <= 20; i++) (0, i)]);
    final far = {for (final o in at.values.skip(1)) o.distance.round()};
    expect(far, hasLength(1));
    expect(_closest(at), greaterThanOrEqualTo(55.9));
    final chain = layoutMap(0, [0, 1, 2], [(0, 1), (1, 2)]);
    expect(chain[2]!.distance, greaterThan(chain[1]!.distance));
  });
}
