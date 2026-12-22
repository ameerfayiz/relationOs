import 'dart:math' as math;
import 'dart:typed_data';

/// Where the map's nodes are, and how they make room for each other.
///
/// A force simulation: every tie is a rope that pulls its two ends together
/// once it is taut, every node pushes the others away, and no two ever stand
/// closer than [spacing] — so labels have room. It starts from a radial tree
/// (whoever is nearest the center, nearest the middle), so it opens almost in
/// place; it cools as it goes and then stops, and a drag warms it up again.
///
/// One [tick] is O(n log n) whatever the graph: the pushing is a Barnes-Hut
/// quadtree (a far-off crowd counts as one), the elbow room a uniform grid.
/// Everything lives in typed arrays that are reused, so a tick allocates
/// nothing. Pure: no widget, no clock, no chance — the same graph settles the
/// same way.
class MapPhysics {
  MapPhysics({this.spacing = 88});

  /// The least room between two nodes once the map has settled.
  final double spacing;

  static const _cooling = 0.0228, _cold = 0.004, _lively = 0.3;
  static const _slack = 1.0;              // px of overlap nobody can see
  static const _far = 0.9 * 0.9;          // Barnes-Hut opening angle, squared
  static const _golden = 2.399963229728653;

  List<int> _ids = const [];
  Map<int, int> _index = {};
  Float64List _x = Float64List(0), _y = Float64List(0);
  Float64List _vx = Float64List(0), _vy = Float64List(0);

  // Ties, by index: ends, rope length, pull, and how much of it moves `a`.
  Int32List _a = Int32List(0), _b = Int32List(0);
  Float64List _rope = Float64List(0), _pull = Float64List(0), _bias = Float64List(0);
  Int32List _degree = Int32List(0);

  double _heat = 0;
  double _crush = 0;
  int _held = -1;
  int _patience = 0;

  int get length => _ids.length;
  int idAt(int i) => _ids[i];
  int? indexOf(int id) => _index[id];
  double x(int i) => _x[i];
  double y(int i) => _y[i];
  int degree(int i) => _degree[i];

  /// The ties drawn: one between two nodes, however many things they are to
  /// each other.
  int get ties => _a.length;
  int tieA(int t) => _a[t];
  int tieB(int t) => _b[t];

  /// Nothing moves any more: no reason to tick.
  bool get settled => _held < 0 && _heat < _cold && (_crush <= _slack || _patience <= 0);

  /// Draw this graph. Whoever is on the map already keeps their place; someone
  /// new comes in beside whoever they are tied to, and the rest make room. The
  /// same graph again (another screen wrote something) moves nobody.
  void adopt(int center, List<int> ids, List<(int, int)> edges) {
    final before = _index, oldX = _x, oldY = _y, oldVx = _vx, oldVy = _vy;
    final oldIds = _ids, oldA = _a, oldB = _b;
    final held = _held < 0 ? null : _ids[_held];
    final n = ids.length;
    _ids = List.of(ids, growable: false);
    _index = {for (var i = 0; i < n; i++) _ids[i]: i};
    _x = Float64List(n);
    _y = Float64List(n);
    _vx = Float64List(n);
    _vy = Float64List(n);
    _held = held == null ? -1 : _index[held] ?? -1;
    _link(edges);

    final fresh = <int>[];
    for (var i = 0; i < n; i++) {
      final was = before[_ids[i]];
      if (was == null) {
        fresh.add(i);
      } else {
        _x[i] = oldX[was];
        _y[i] = oldY[was];
      }
    }
    if (n == 0) return;
    if (_same(_ids, oldIds) && _same(_a, oldA) && _same(_b, oldB)) {
      _vx = oldVx;
      _vy = oldVy;
      return;
    }
    if (fresh.length == n) {
      _seed(_index[center] ?? 0);
    } else if (fresh.isNotEmpty) {
      _seat(fresh);
    }
    _warm(fresh.length == n ? 1 : _lively);
  }

  static bool _same(List<int> a, List<int> b) {
    if (a.length != b.length) return false;
    for (var i = 0; i < a.length; i++) {
      if (a[i] != b[i]) return false;
    }
    return true;
  }

  /// Someone is being dragged: they go where the finger is, the rest follow.
  void hold(int i, double x, double y) {
    _held = i;
    _x[i] = x;
    _y[i] = y;
    _vx[i] = _vy[i] = 0;
    _warm(_lively);
  }

  void release() => _held = -1;

  void _warm(double heat) {
    _heat = math.max(_heat, heat);
    _patience = 240;
  }

  /// One step.
  void tick() {
    if (_held < 0) {
      _heat -= _heat * _cooling;
    }
    if (_heat < _cold) _patience--;
    final n = length;
    _pullTies();
    _pushApart();
    for (var i = 0; i < n; i++) {
      if (i == _held) continue;
      _vx[i] = (_vx[i] - _x[i] * _homing * _heat) * .6;
      _vy[i] = (_vy[i] - _y[i] * _homing * _heat) * .6;
      _x[i] += _vx[i];
      _y[i] += _vy[i];
    }
    _elbowRoom();
  }

  /// Everything drifts a little towards the middle, so nobody floats off.
  static const _homing = .02;

  void _link(List<(int, int)> edges) {
    final seen = <int>{};
    final n = length;
    final ends = <(int, int)>[];
    _degree = Int32List(n);
    for (final (p, q) in edges) {
      final a = _index[p], b = _index[q];
      if (a == null || b == null || a == b) continue;
      if (!seen.add(math.min(a, b) * n + math.max(a, b))) continue; // two ties, one rope
      ends.add((a, b));
      _degree[a]++;
      _degree[b]++;
    }
    final m = ends.length;
    _a = Int32List(m);
    _b = Int32List(m);
    _rope = Float64List(m);
    _pull = Float64List(m);
    _bias = Float64List(m);
    for (var i = 0; i < m; i++) {
      final (a, b) = ends[i];
      final da = _degree[a], db = _degree[b];
      _a[i] = a;
      _b[i] = b;
      // Long enough for everyone a hub holds to stand around it.
      _rope[i] = spacing * math.max(1.3, .6 * math.sqrt(math.max(da, db)));
      _pull[i] = 1 / math.min(da, db);
      _bias[i] = db / (da + db);
    }
  }

  // ---- where everyone starts ------------------------------------------------

  /// A radial tree: each branch gets the slice its people need, each step from
  /// the center its own band, as wide as the people in it need.
  void _seed(int center) {
    final n = length;
    final first = Int32List(n + 1);
    for (var i = 0; i < _a.length; i++) {
      first[_a[i] + 1]++;
      first[_b[i] + 1]++;
    }
    for (var i = 0; i < n; i++) {
      first[i + 1] += first[i];
    }
    final to = Int32List(first[n]), fill = Int32List.fromList(first);
    for (var i = 0; i < _a.length; i++) {
      to[fill[_a[i]]++] = _b[i];
      to[fill[_b[i]]++] = _a[i];
    }
    final parent = Int32List(n)..fillRange(0, n, -1);
    final level = Int32List(n);
    final order = <int>[center];
    parent[center] = center;
    void walk(int from) {
      for (var k = from; k < order.length; k++) {
        final i = order[k];
        for (var e = first[i]; e < first[i + 1]; e++) {
          if (parent[to[e]] >= 0) continue;
          parent[to[e]] = i;
          level[to[e]] = level[i] + 1;
          order.add(to[e]);
        }
      }
    }

    walk(0);
    // Tied to nobody shown: still on the map, around the center.
    for (var i = 0; i < n; i++) {
      if (parent[i] >= 0) continue;
      parent[i] = center;
      level[i] = 1;
      order.add(i);
      walk(order.length - 1);
    }
    final leaves = Float64List(n), used = Float64List(n), from = Float64List(n);
    final sweep = Float64List(n);
    for (var k = n - 1; k > 0; k--) {
      final i = order[k];
      if (leaves[i] == 0) leaves[i] = 1;
      leaves[parent[i]] += leaves[i];
    }
    final deepest = order.fold(0, (d, i) => math.max(d, level[i]));
    final crowd = Int32List(deepest + 1), placed = Int32List(deepest + 1);
    for (final i in order) {
      crowd[level[i]]++;
    }
    final outer = Float64List(deepest + 1);
    var total = 1;
    for (var l = 1; l <= deepest; l++) {
      total += crowd[l];
      outer[l] = math.max(outer[l - 1] + spacing, .6 * spacing * math.sqrt(total));
    }
    sweep[center] = 2 * math.pi;
    from[center] = -math.pi / 2;
    for (var k = 1; k < n; k++) {
      final i = order[k], p = parent[i], l = level[i];
      sweep[i] = sweep[p] * leaves[i] / leaves[p];
      from[i] = from[p] + used[p];
      used[p] += sweep[i];
      final angle = from[i] + sweep[i] / 2;
      // Spread through the band, never two neighbours at one depth.
      final share = ((placed[l]++ * .6180339887) % 1) * .8 + .2;
      final a = outer[l - 1] * outer[l - 1], b = outer[l] * outer[l];
      final radius = math.sqrt(a + (b - a) * share);
      _x[i] = radius * math.cos(angle);
      _y[i] = radius * math.sin(angle);
    }
  }

  /// The [fresh] ones beside somebody they are tied to who has a place.
  void _seat(List<int> fresh) {
    final waiting = fresh.toSet();
    final beside = <int, List<int>>{};
    for (var i = 0; i < _a.length; i++) {
      if (waiting.contains(_a[i])) (beside[_a[i]] ??= []).add(_b[i]);
      if (waiting.contains(_b[i])) (beside[_b[i]] ??= []).add(_a[i]);
    }
    var turn = 0;
    void sit(int i, double x, double y) {
      final angle = turn++ * _golden;
      _x[i] = x + spacing * math.cos(angle);
      _y[i] = y + spacing * math.sin(angle);
      waiting.remove(i);
    }

    // Who hangs off whom: each round seats those tied to somebody seated.
    for (var moved = true; moved && waiting.isNotEmpty;) {
      moved = false;
      for (final i in waiting.toList()) {
        final host = beside[i]?.where((j) => !waiting.contains(j)).firstOrNull;
        if (host == null) continue;
        sit(i, _x[host], _y[host]);
        moved = true;
      }
    }
    for (final i in waiting.toList()) {
      sit(i, 0, 0);
    }
  }

  // ---- the forces -----------------------------------------------------------

  void _pullTies() {
    for (var i = 0; i < _a.length; i++) {
      final a = _a[i], b = _b[i];
      final dx = _x[b] + _vx[b] - _x[a] - _vx[a];
      final dy = _y[b] + _vy[b] - _y[a] - _vy[a];
      final far = math.sqrt(dx * dx + dy * dy);
      if (far <= _rope[i]) continue;
      final f = (far - _rope[i]) / far * _heat * _pull[i];
      final toA = _bias[i];
      _vx[a] += dx * f * toA;
      _vy[a] += dy * f * toA;
      _vx[b] -= dx * f * (1 - toA);
      _vy[b] -= dy * f * (1 - toA);
    }
  }

  // The quadtree, as arrays: cell c's quarters are _quarter[4c..4c+3] — 0 is
  // empty, k > 0 the cell k, k < 0 the node -k-1. _sum* / _mass add up what
  // stands inside, so a cell's middle is where its crowd is.
  Int32List _quarter = Int32List(0);
  Float64List _sumX = Float64List(0), _sumY = Float64List(0), _mass = Float64List(0);
  int _cells = 0;
  final Int32List _todo = Int32List(4 * 64);
  final Float64List _todoSize = Float64List(4 * 64);

  int _cell() {
    if (_cells == _mass.length) {
      final room = math.max(64, 2 * _cells);
      _quarter = Int32List(4 * room)..setAll(0, _quarter);
      _sumX = Float64List(room)..setAll(0, _sumX);
      _sumY = Float64List(room)..setAll(0, _sumY);
      _mass = Float64List(room)..setAll(0, _mass);
    }
    final c = _cells++;
    _quarter.fillRange(4 * c, 4 * c + 4, 0);
    _sumX[c] = _sumY[c] = _mass[c] = 0;
    return c;
  }

  void _pushApart() {
    final n = length;
    if (n < 2) return;
    var left = _x[0], right = _x[0], top = _y[0], bottom = _y[0];
    for (var i = 1; i < n; i++) {
      left = math.min(left, _x[i]);
      right = math.max(right, _x[i]);
      top = math.min(top, _y[i]);
      bottom = math.max(bottom, _y[i]);
    }
    final side = math.max(right - left, bottom - top) + 1;
    _cells = 0;
    _cell();
    for (var i = 0; i < n; i++) {
      _plant(i, left, top, side);
    }

    final push = 1.4 * spacing * spacing / 60 * _heat;
    for (var i = 0; i < n; i++) {
      final x = _x[i], y = _y[i];
      var vx = 0.0, vy = 0.0;
      var top = 0;
      _todo[top] = 0;
      _todoSize[top++] = side;
      while (top > 0) {
        final c = _todo[--top];
        final size = _todoSize[top];
        final mass = _mass[c];
        final dx = x - _sumX[c] / mass, dy = y - _sumY[c] / mass;
        final d = dx * dx + dy * dy;
        if (size * size < _far * d) {
          final f = push * mass / d;
          vx += dx * f;
          vy += dy * f;
          continue;
        }
        for (var q = 4 * c; q < 4 * c + 4; q++) {
          final k = _quarter[q];
          if (k > 0) {
            _todo[top] = k;
            _todoSize[top++] = size / 2;
          } else if (k < 0 && k != -i - 1) {
            final j = -k - 1;
            final dx = x - _x[j], dy = y - _y[j];
            // Never a kick: two in one spot are the grid's to part.
            final f = push / math.max(dx * dx + dy * dy, 100);
            vx += dx * f;
            vy += dy * f;
          }
        }
      }
      _vx[i] += vx;
      _vy[i] += vy;
    }
  }

  void _plant(int i, double left, double top, double side) {
    final x = _x[i], y = _y[i];
    var c = 0;
    for (var depth = 0;; depth++) {
      _sumX[c] += x;
      _sumY[c] += y;
      _mass[c] += 1;
      side /= 2;
      var q = 4 * c;
      if (x >= left + side) {
        left += side;
        q += 1;
      }
      if (y >= top + side) {
        top += side;
        q += 2;
      }
      final k = _quarter[q];
      if (k == 0) {
        _quarter[q] = -i - 1;
        return;
      }
      if (k > 0) {
        c = k;
        continue;
      }
      // Somebody stands there: a cell for the two of them. In (nearly) one
      // spot no cell will tell them apart; the grid does, by position.
      if (depth > 40) return;
      final j = -k - 1;
      final cell = _cell();
      _quarter[q] = cell;
      _sumX[cell] = _x[j];
      _sumY[cell] = _y[j];
      _mass[cell] = 1;
      final r = _x[j] >= left + side / 2 ? 1 : 0, s = _y[j] >= top + side / 2 ? 2 : 0;
      _quarter[4 * cell + r + s] = -j - 1;
      c = cell;
    }
  }

  // The grid: cells of [spacing], hashed; _head[h] is the last node in a slot
  // and _next[i] the one before it.
  Int32List _head = Int32List(0), _next = Int32List(0), _gx = Int32List(0), _gy = Int32List(0);

  /// Whoever stands too close steps back, both half the way.
  void _elbowRoom() {
    final n = length;
    if (_next.length != n) {
      var slots = 16;
      while (slots < 2 * n) {
        slots *= 2;
      }
      _head = Int32List(slots);
      _next = Int32List(n);
      _gx = Int32List(n);
      _gy = Int32List(n);
    }
    final mask = _head.length - 1;
    _head.fillRange(0, _head.length, -1);
    int slot(int gx, int gy) => (gx * 73856093 ^ gy * 19349663) & mask;
    _crush = 0;
    for (var i = 0; i < n; i++) {
      final gx = _gx[i] = (_x[i] / spacing).floor(), gy = _gy[i] = (_y[i] / spacing).floor();
      for (var cx = gx - 1; cx <= gx + 1; cx++) {
        for (var cy = gy - 1; cy <= gy + 1; cy++) {
          for (var j = _head[slot(cx, cy)]; j >= 0; j = _next[j]) {
            // Two cells may share a slot: take each node from its own.
            if (_gx[j] != cx || _gy[j] != cy) continue;
            _part(i, j);
          }
        }
      }
      final h = slot(gx, gy);
      _next[i] = _head[h];
      _head[h] = i;
    }
  }

  void _part(int i, int j) {
    var dx = _x[i] - _x[j], dy = _y[i] - _y[j];
    var d = math.sqrt(dx * dx + dy * dy);
    if (d >= spacing) return;
    if (d < .01) {
      final angle = i * _golden; // one spot: any way out, but each their own
      dx = math.cos(angle);
      dy = math.sin(angle);
      d = 1;
      _crush = spacing;
    } else {
      _crush = math.max(_crush, spacing - d);
    }
    final step = (spacing - d) / d * (i == _held || j == _held ? .7 : .35);
    if (i != _held) {
      _x[i] += dx * step;
      _y[i] += dy * step;
    }
    if (j != _held) {
      _x[j] -= dx * step;
      _y[j] -= dy * step;
    }
  }
}
