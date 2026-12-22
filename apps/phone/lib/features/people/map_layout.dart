import 'dart:math' as math;
import 'dart:ui';

/// Where the map draws each node, around (0, 0) = [center].
///
/// A radial tree: whoever is tied to the center on the first ring, their own
/// people outside them, each branch given room by how many leaves it has. The
/// same graph always gives the same picture, and two nodes are never closer
/// than [spacing] however many there are. Pure: no widget, no clock.
Map<int, Offset> layoutMap(
  int center,
  List<int> nodes,
  List<(int, int)> edges, {
  double spacing = 56,
  double ring = 92,
}) {
  final adjacent = <int, List<int>>{for (final n in nodes) n: []};
  for (final (a, b) in edges) {
    adjacent[a]?.add(b);
    adjacent[b]?.add(a);
  }
  // Breadth first, so each node hangs off whoever is nearest the center.
  final children = <int, List<int>>{for (final n in nodes) n: []};
  final placed = {center};
  var frontier = [center];
  while (frontier.isNotEmpty) {
    final next = <int>[];
    for (final n in frontier) {
      for (final m in adjacent[n] ?? const <int>[]) {
        if (children.containsKey(m) && placed.add(m)) {
          (children[n] ??= []).add(m);
          next.add(m);
        }
      }
    }
    frontier = next;
  }
  // Tied to nobody shown: still on the map.
  for (final n in nodes) {
    if (placed.add(n)) (children[center] ??= []).add(n);
  }

  final weights = <int, int>{};
  int weigh(int n) => weights[n] = math.max(
      1, [for (final c in children[n] ?? const <int>[]) weigh(c)].fold(0, (a, b) => a + b));
  final leaves = weigh(center);
  // A chord is shorter than its arc: two neighbours a leaf apart on the
  // first ring must still clear [spacing].
  final first = leaves < 2 ? ring
      : math.max(ring, spacing / (2 * math.sin(math.pi / math.max(leaves, 2))));

  final at = <int, Offset>{center: Offset.zero};
  void place(int n, double from, double sweep, double radius) {
    final kids = children[n] ?? const <int>[];
    final total = kids.fold(0, (sum, c) => sum + weights[c]!);
    var angle = from;
    for (final c in kids) {
      final share = sweep * weights[c]! / total;
      at[c] = Offset.fromDirection(angle + share / 2, radius);
      place(c, angle, share, radius + ring);
      angle += share;
    }
  }

  place(center, -math.pi / 2, 2 * math.pi, first);
  return at;
}
