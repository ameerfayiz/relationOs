import 'dart:async';
import 'dart:math' as math;
import 'dart:typed_data';
import 'dart:ui' as ui;

import 'package:flutter/scheduler.dart';
import 'package:flutter/semantics.dart';
import 'package:material_ui/material_ui.dart';

import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'map_physics.dart';

/// The shape and colours a kind is drawn with; `round` is a circle.
({double size, bool round, Tone tone}) lookOf(GraphNode n) => _looks[_lookIndex(n.kind)];

const _looks = [
  (size: 58.0, round: true, tone: Tone(Palette.pipFace, Palette.accent)),
  (size: 44.0, round: false, tone: Palette.blue),
  (size: 44.0, round: false, tone: Palette.mint),
  (size: 40.0, round: false, tone: Palette.yellow),
  (size: 44.0, round: true, tone: Palette.purple),
];

int _lookIndex(String kind) => switch (kind) {
      'self' => 0,
      'org' || 'place' => 1,
      'group' || 'event' => 2,
      'thing' => 3,
      _ => 4,
    };

/// The map itself: everybody in sight, drawn as one picture.
///
/// [MapPhysics] says where they are and [_MapPainter] draws them; a frame is
/// asked for only while something moves. Pull anyone and the rest make room.
/// The view keeps everyone in sight until the user moves it, and there is a
/// button to get that back.
class MapCanvas extends StatefulWidget {
  const MapCanvas({super.key, required this.graph, required this.middle, required this.picked,
      required this.paths, this.way = 0, required this.onPick, required this.onManage});

  final Graph graph;
  final int middle;
  final int? picked;

  /// The ways from you to the picked one; [way] is the one that stands out.
  final List<List<GraphStep>> paths;
  final int way;
  final void Function(GraphNode) onPick;
  final void Function(GraphNode) onManage;

  @override
  State<MapCanvas> createState() => _MapCanvasState();
}

class _MapCanvasState extends State<MapCanvas> with SingleTickerProviderStateMixin {
  /// How close to someone a finger must land, however small they are drawn.
  static const _reach = 24.0;

  /// What a frame may spend on the layout when nothing is shown of it.
  static const _budget = Duration(milliseconds: 8);

  final _physics = MapPhysics();
  final _camera = _Camera();
  final _redraw = _Redraw();
  final _clock = Stopwatch();
  late final Ticker _ticker = createTicker(_frame);
  late _Scene _scene;

  Offset _down = Offset.zero;
  double _scaleFrom = 1;
  Offset _drift = Offset.zero;
  int? _held;                // whoever is being pulled: the graph may change meanwhile
  bool _touched = false;
  int _rest = 0;             // frames to leave the layout alone
  int _stills = 0;           // times the map came to rest: what is read aloud is read anew
  bool _calm = false;

  @override
  void initState() {
    super.initState();
    _adopt();
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    _calm = MediaQuery.disableAnimationsOf(context);
    _scene.style(MediaQuery.textScalerOf(context).clamp(maxScaleFactor: 1.3),
        Directionality.of(context));
  }

  @override
  void didUpdateWidget(MapCanvas old) {
    super.didUpdateWidget(old);
    if (!identical(old.graph.raw, widget.graph.raw)) {
      final before = _scene;
      _adopt();
      _scene.style(before.scaler, before.direction);
      before.dispose();
    } else if (old.picked != widget.picked || old.way != widget.way ||
        !identical(old.paths, widget.paths)) {
      _light();
    }
  }

  void _adopt() {
    final nodes = widget.graph.nodes;
    _physics.adopt(widget.middle, [for (final n in nodes) n.id],
        [for (final e in widget.graph.edges) (e.a, e.b)]);
    _scene = _Scene(nodes, _physics);
    _light();
    _wake();
  }

  void _light() => _scene.light(widget.picked, widget.paths, widget.way);

  @override
  void dispose() {
    _ticker.dispose();
    _scene.dispose();
    _redraw.dispose();
    super.dispose();
  }

  void _wake() {
    if (!_ticker.isActive) unawaited(_ticker.start());
  }

  void _frame(Duration _) {
    final moving = !_physics.settled;
    if (moving) _step();
    if (_drift != Offset.zero) {
      _camera.move(_drift);
      _drift = _drift.distance < .3 ? Offset.zero : _drift * .93;
    }
    // Asked not to animate: the map is shown where it ends up, not getting there.
    if (_calm && _held == null && !_physics.settled) return;
    final arrived = _camera.follow(_physics, jump: _calm);
    _redraw.now();
    if (_physics.settled && arrived && _drift == Offset.zero) {
      _ticker.stop();
      if (!_touched) setState(() => _stills++);
    }
  }

  void _step() {
    if (_rest > 0) {
      _rest--;
      return;
    }
    _clock
      ..reset()
      ..start();
    do {
      _physics.tick();
    } while (_calm && _held == null && !_physics.settled && _clock.elapsed < _budget);
    // A phone this map is heavy for moves it every other frame, or every
    // third: a finger on the map is still followed in all of them.
    if (!_calm) _rest = _clock.elapsed.inMilliseconds ~/ _budget.inMilliseconds;
  }

  int? _at(Offset spot) {
    int? best;
    var closest = double.infinity;
    for (var i = 0; i < _physics.length; i++) {
      final d = (_camera.see(_physics.x(i), _physics.y(i)) - spot).distance;
      if (d < closest && d <= math.max(_reach, _scene.look(i).size * _camera.scale / 2)) {
        closest = d;
        best = i;
      }
    }
    return best;
  }

  /// From here on the view is the user's: the ground stays put under a finger.
  void _start(ScaleStartDetails d) {
    if (!_camera.free) setState(() => _camera.free = true);
    _scaleFrom = _camera.scale;
    // Where the finger came down, not where it was once known to be a drag.
    final node = d.pointerCount == 1 ? _at(_down) : null;
    _touched = true;
    _held = node == null ? null : _physics.idAt(node);
    if (_held != null) _pull(d.localFocalPoint);
  }

  void _pull(Offset spot) {
    // Gone from the map under the finger: there is nothing left to pull.
    final node = _physics.indexOf(_held!);
    if (node == null) return;
    final to = _camera.stand(spot);
    _physics.hold(node, to.dx, to.dy);
    _wake();
  }

  void _update(ScaleUpdateDetails d) {
    if (_held != null) {
      if (d.pointerCount == 1) return _pull(d.localFocalPoint);
      _letGo();
      _scaleFrom = _camera.scale / d.scale;
    }
    _camera
      ..move(d.focalPointDelta)
      ..zoom(_scaleFrom * d.scale, d.localFocalPoint);
    _wake();
  }

  void _end(ScaleEndDetails d) {
    _touched = false;
    if (_held != null) return _letGo();
    if (!_calm) _drift = d.velocity.pixelsPerSecond / 60;
    _wake();
  }

  void _letGo() {
    _held = null;
    _physics.release();
    _wake();
  }

  void _everyone() {
    setState(() => _camera.free = false);
    _wake();
  }

  @override
  Widget build(BuildContext context) => LayoutBuilder(builder: (context, box) {
        if (_camera.window != box.biggest) {
          _camera.resize(box.biggest, _physics);
          _wake();
        }
        final nodes = _scene.nodes;
        void pick(int i) => widget.onPick(nodes[i]);
        void manage(int i) {
          if (!nodes[i].isYou) widget.onManage(nodes[i]);
        }

        return Stack(children: [
          Positioned.fill(
            child: Listener(
              onPointerDown: (e) {
                _down = e.localPosition;
                _drift = Offset.zero;
              },
              child: GestureDetector(
                behavior: HitTestBehavior.opaque,
                excludeFromSemantics: true,
                onTapUp: (d) {
                  if (_at(d.localPosition) case final i?) pick(i);
                },
                onLongPressStart: (d) {
                  if (_at(d.localPosition) case final i?) manage(i);
                },
                onScaleStart: _start,
                onScaleUpdate: _update,
                onScaleEnd: _end,
                child: RepaintBoundary(
                  child: CustomPaint(
                    size: Size.infinite,
                    painter: _MapPainter(_scene, _camera, _redraw, _stills, pick, manage),
                  ),
                ),
              ),
            ),
          ),
          if (_camera.free)
            Positioned(
              right: 8,
              top: 8,
              child: IconButton.filledTonal(
                tooltip: 'Show everyone',
                onPressed: _everyone,
                icon: const Icon(Icons.zoom_out_map_rounded, size: 20),
              ),
            ),
        ]);
      });
}

class _Redraw extends ChangeNotifier {
  void now() => notifyListeners();
}

/// Where the map is looked at from: a spot on the ground is seen at
/// `spot * scale * stretch + offset`. The layout is as wide as it is tall and
/// a phone is not, so the ground is stretched to the window — nodes, drawn at
/// [scale], keep their shape and only gain room.
class _Camera {
  static const _closest = 2.5;

  /// Room for a node and its name at the edges.
  static const _edge = EdgeInsets.fromLTRB(46, 32, 46, 52);

  static const _most = 1.6;

  Size window = Size.zero;
  double scale = 1;
  double wide = 1, tall = 1;
  Offset offset = Offset.zero;

  /// Moved by the user: no longer following everyone about.
  bool free = false;
  bool _placed = false;
  double _whole = 1;         // the scale that shows everyone

  Offset see(double x, double y) =>
      Offset(x * scale * wide + offset.dx, y * scale * tall + offset.dy);
  Offset stand(Offset seen) =>
      Offset((seen.dx - offset.dx) / (scale * wide), (seen.dy - offset.dy) / (scale * tall));

  void resize(Size to, MapPhysics who) {
    offset += Offset(to.width - window.width, to.height - window.height) / 2;
    window = to;
    if (!_placed) follow(who, jump: true);
  }

  void move(Offset by) => offset += by;

  void zoom(double to, Offset around) {
    final next = to.clamp(math.min(_whole * .6, .5), _closest).toDouble();
    final ground = stand(around);
    scale = next;
    offset += around - see(ground.dx, ground.dy);
  }

  /// Keep everyone in sight; true once there is nothing left to move.
  bool follow(MapPhysics who, {required bool jump}) {
    var left = double.infinity, top = double.infinity;
    var right = -double.infinity, bottom = -double.infinity;
    for (var i = 0; i < who.length; i++) {
      left = math.min(left, who.x(i));
      right = math.max(right, who.x(i));
      top = math.min(top, who.y(i));
      bottom = math.max(bottom, who.y(i));
    }
    final room = _edge.deflateSize(window);
    if (who.length == 0 || room.width <= 0 || room.height <= 0) return true;
    final across = room.width / math.max(1, right - left);
    final down = room.height / math.max(1, bottom - top);
    _whole = math.min(1.1, math.min(across, down));
    if (free) return true;
    final w = (across / _whole).clamp(1.0, _most), t = (down / _whole).clamp(1.0, _most);
    final middle = _edge.topLeft + room.center(Offset.zero);
    final to = middle - Offset((left + right) * w, (top + bottom) * t) / 2 * _whole;
    if (jump || !_placed) {
      _placed = true;
      scale = _whole;
      wide = w;
      tall = t;
      offset = to;
      return true;
    }
    wide += (w - wide) * .16;
    tall += (t - tall) * .16;
    scale += (_whole - scale) * .16;
    offset += (to - offset) * .16;
    return (_whole - scale).abs() < .002 * _whole && (to - offset).distance < .5;
  }
}

/// Everything about the graph the painter needs in every frame, worked out
/// once: looks, who is named first, what is lit up, and each name laid out.
class _Scene {
  _Scene(this.nodes, this.physics)
      : looks = Uint8List.fromList([for (final n in nodes) _lookIndex(n.kind)]),
        lit = Uint8List(nodes.length),
        ties = Uint8List(physics.ties),
        seen = Float32List(2 * nodes.length),
        order = List.generate(nodes.length, (i) => i) {
    _byWeight();
  }

  final List<GraphNode> nodes;
  final MapPhysics physics;
  final Uint8List looks;

  /// Per node: [faint] while someone else is picked, up to [chosen].
  final Uint8List lit;
  static const plain = 0, faint = 1, near = 2, onPath = 3, chosen = 4;

  /// Per tie: how it is drawn, an index into [_MapPainter._ties].
  final Uint8List ties;

  /// Where each was last seen, x and y in turn.
  final Float32List seen;

  /// Whose name goes first where there is no room for all.
  final List<int> order;

  TextScaler scaler = TextScaler.noScaling;
  TextDirection direction = TextDirection.ltr;
  final _names = <int, TextPainter>{}, _initials = <int, TextPainter>{};

  ({double size, bool round, Tone tone}) look(int i) => _looks[looks[i]];

  void light(int? picked, List<List<GraphStep>> paths, int way) {
    final p = picked == null ? null : physics.indexOf(picked);
    final you = nodes.indexWhere((n) => n.isYou);
    lit.fillRange(0, lit.length, p == null ? plain : faint);
    // Each hop of each way, the one that stands out last: it wins a shared hop.
    final hops = <(int, int), int>{};
    for (final (i, path) in [...paths.indexed.where((w) => w.$1 != way),
        ...paths.indexed.where((w) => w.$1 == way)]) {
      int? from = you < 0 ? null : you;
      for (final step in path) {
        final to = physics.indexOf(step.id);
        if (from != null && to != null) {
          hops[(math.min(from, to), math.max(from, to))] =
              i == way ? _MapPainter._path : _MapPainter._otherPath;
        }
        from = to;
      }
    }
    for (var t = 0; t < physics.ties; t++) {
      final a = physics.tieA(t), b = physics.tieB(t);
      final own = p != null && (a == p || b == p);
      if (own) lit[a == p ? b : a] = near;
      ties[t] = hops[(math.min(a, b), math.max(a, b))] ??
          (p == null ? _MapPainter._plain : own ? _MapPainter._near : _MapPainter._faded);
    }
    for (final (a, b) in hops.keys) {
      lit[a] = lit[b] = onPath;
    }
    if (p != null) lit[p] = chosen;
    _byWeight();
  }

  void _byWeight() => order.sort((a, b) {
        final lights = lit[b].compareTo(lit[a]);
        if (lights != 0) return lights;
        final ties = physics.degree(b).compareTo(physics.degree(a));
        return ties != 0 ? ties : a.compareTo(b);
      });

  void style(TextScaler scaler, TextDirection direction) {
    if (scaler == this.scaler && direction == this.direction) return;
    _forget();
    this.scaler = scaler;
    this.direction = direction;
  }

  TextPainter name(int i) => _names[i] ??= _lay(nodes[i].shown, 12, Palette.ink, width: 104,
      lines: nodes[i].shown.contains(' ') ? 2 : 1);

  TextPainter initials(int i) => _initials[i] ??= _lay(
      nodes[i].isYou ? 'You' : Avatar.initials(nodes[i].name), 15, look(i).tone.ink);

  TextPainter _lay(String text, double size, Color ink, {double width = 60, int lines = 1}) =>
      TextPainter(
        text: TextSpan(text: text,
            style: (size < 15 ? Txt.small : Txt.strong).copyWith(fontSize: size, color: ink, height: 1.15)),
        textAlign: TextAlign.center,
        textDirection: direction,
        textScaler: scaler,
        maxLines: lines,
        ellipsis: '…',
      )..layout(maxWidth: width);

  void _forget() {
    for (final p in [..._names.values, ..._initials.values]) {
      p.dispose();
    }
    _names.clear();
    _initials.clear();
  }

  void dispose() => _forget();
}

/// Draws what is in the window and nothing else. Seen from afar a node is a
/// dot, and all dots of a colour are one call, as are all ties of a kind; up
/// close, where few fit, each has its shape, its initials and its name.
class _MapPainter extends CustomPainter {
  _MapPainter(this.scene, this.camera, _Redraw redraw, this.stills, this.onTap, this.onLongPress)
      : super(repaint: redraw);

  final _Scene scene;
  final _Camera camera;
  final int stills;
  final void Function(int) onTap;
  final void Function(int) onLongPress;

  static const _ties = [
    (color: Color(0xFFDCCFE8), width: 2.0),
    (color: Color(0xFFEFE9F4), width: 2.0),
    (color: Color(0xFFD9CCF3), width: 2.0),
    (color: Color(0xFFA88EE0), width: 3.5),
    (color: Color(0xFF6B4FA8), width: 4.5),
  ];
  static const _plain = 0, _faded = 1, _near = 2, _otherPath = 3, _path = 4;

  /// Below this a node is a dot, above [_lettered] it has its initials.
  static const _dot = 14.0, _lettered = 24.0;
  static const _smallest = 4.0;
  static const _mostNames = 90, _mostSpoken = 120;

  @override
  void paint(Canvas canvas, Size size) {
    final across = camera.scale * camera.wide, down = camera.scale * camera.tall;
    final seen = scene.seen;
    for (var i = 0; i < scene.nodes.length; i++) {
      seen[2 * i] = scene.physics.x(i) * across + camera.offset.dx;
      seen[2 * i + 1] = scene.physics.y(i) * down + camera.offset.dy;
    }
    canvas.clipRect(Offset.zero & size);
    _drawTies(canvas, size);
    final dots = 44 * camera.scale < _dot;
    final inSight = [
      for (final i in scene.order)
        if (_within(size, i)) i,
    ];
    dots ? _drawDots(canvas, inSight) : _drawNodes(canvas, inSight);
    _drawNames(canvas, size, inSight, clear: !dots);
  }

  bool _within(Size size, int i) {
    final room = 30 * math.max(1, camera.scale) + 24;
    final x = scene.seen[2 * i], y = scene.seen[2 * i + 1];
    return x > -room && y > -room && x < size.width + room && y < size.height + room;
  }

  void _drawTies(Canvas canvas, Size size) {
    final physics = scene.physics, seen = scene.seen;
    final thin = camera.scale.clamp(.35, 1.0);
    // Two triangles a tie, one batch a style.
    final corners = [for (final _ in _ties) Float32List(12 * physics.ties)];
    final used = List.filled(_ties.length, 0);
    for (var t = 0; t < physics.ties; t++) {
      final a = physics.tieA(t), b = physics.tieB(t);
      final ax = seen[2 * a], ay = seen[2 * a + 1], bx = seen[2 * b], by = seen[2 * b + 1];
      if (math.max(ax, bx) < 0 || math.min(ax, bx) > size.width ||
          math.max(ay, by) < 0 || math.min(ay, by) > size.height) {
        continue;
      }
      final style = scene.ties[t];
      final dx = bx - ax, dy = by - ay;
      final long = math.sqrt(dx * dx + dy * dy);
      if (long < .01) continue;
      final half = _ties[style].width * thin / 2 / long;
      final nx = -dy * half, ny = dx * half;
      final to = corners[style];
      var k = used[style];
      to[k++] = ax + nx;
      to[k++] = ay + ny;
      to[k++] = ax - nx;
      to[k++] = ay - ny;
      to[k++] = bx + nx;
      to[k++] = by + ny;
      to[k++] = bx + nx;
      to[k++] = by + ny;
      to[k++] = ax - nx;
      to[k++] = ay - ny;
      to[k++] = bx - nx;
      to[k++] = by - ny;
      used[style] = k;
    }
    for (final style in const [_faded, _plain, _near, _otherPath, _path]) {
      if (used[style] == 0) continue;
      final batch = ui.Vertices.raw(
          ui.VertexMode.triangles, Float32List.sublistView(corners[style], 0, used[style]));
      canvas.drawVertices(batch, BlendMode.src, Paint()..color = _ties[style].color);
      batch.dispose();
    }
  }

  void _drawDots(Canvas canvas, List<int> inSight) {
    final batches = <int, List<int>>{};
    for (final i in inSight.reversed) {          // whoever matters most, on top
      (batches[_shade(scene.lit[i]) * _looks.length + scene.looks[i]] ??= []).add(i);
    }
    for (final key in batches.keys.toList()..sort()) {
      final who = batches[key]!;
      final look = _looks[key % _looks.length], shade = key ~/ _looks.length;
      final at = Float32List(2 * who.length);
      for (var k = 0; k < who.length; k++) {
        at[2 * k] = scene.seen[2 * who[k]];
        at[2 * k + 1] = scene.seen[2 * who[k] + 1];
      }
      final deep = Color.lerp(look.tone.wash, look.tone.ink, .45)!;
      final wide = math.max(_smallest, look.size * camera.scale);
      canvas.drawRawPoints(ui.PointMode.points, at, Paint()
        ..color = shade == 0 ? Color.lerp(Palette.surface, deep, .3)! : deep
        ..strokeCap = look.round ? StrokeCap.round : StrokeCap.square
        ..strokeWidth = shade == 2 ? wide + 5 : wide);
    }
  }

  /// Faint ones underneath, then the rest, then who is picked and the way there.
  static int _shade(int light) => light == _Scene.faint ? 0 : light >= _Scene.onPath ? 2 : 1;

  void _drawNodes(Canvas canvas, List<int> inSight) {
    final paint = Paint();
    for (final i in inSight.reversed) {
      final look = scene.look(i), light = scene.lit[i];
      final faint = light == _Scene.faint;
      final at = Offset(scene.seen[2 * i], scene.seen[2 * i + 1]);
      final half = look.size * camera.scale / 2;
      final rim = math.max(1.5, 3 * camera.scale);
      final corner = look.round ? half : half * .62;
      void shape(double r, Color color) => canvas.drawRRect(
          RRect.fromRectAndRadius(Rect.fromCircle(center: at, radius: r),
              Radius.circular(math.max(0, corner - (half - r)))),
          paint..color = color);
      shape(half, light == _Scene.chosen ? _ties[_path].color
          : light == _Scene.onPath ? _ties[_otherPath].color : Palette.surface);
      shape(half - rim, faint ? Color.lerp(Palette.surface, look.tone.wash, .5)! : look.tone.wash);
      if (faint || 2 * half < _lettered) continue;
      final text = scene.initials(i);
      canvas
        ..save()
        ..translate(at.dx, at.dy)
        ..scale(math.min(1.6, camera.scale));
      text.paint(canvas, Offset(-text.width / 2, -text.height / 2));
      canvas.restore();
    }
  }

  /// As many names as there is room for, at a size one can read whatever the
  /// zoom: the picked one's first, then whoever has the most ties. [clear]
  /// keeps them off other nodes too (dots are drawn over).
  void _drawNames(Canvas canvas, Size size, List<int> inSight, {required bool clear}) {
    final taken = <Rect>[];
    final ground = Paint()..color = Palette.surface.withValues(alpha: .72);
    var looked = 0;
    for (final i in inSight) {
      if (taken.length >= _mostNames || looked++ > 600) break;
      final light = scene.lit[i];
      if (light == _Scene.faint || scene.nodes[i].isYou && clear) continue;
      final text = scene.name(i);
      final half = math.max(_smallest, scene.look(i).size * camera.scale) / 2;
      final x = scene.seen[2 * i] - text.width / 2, y = scene.seen[2 * i + 1];
      bool fits(Rect name) => !taken.any(name.overlaps) &&
          !(clear && inSight.any((j) => j != i && _covers(name, j)));
      // Under the node, or over it when somebody is in the way.
      var rect = Offset(x, y + half + 1) & text.size;
      if (!fits(rect)) {
        final above = Offset(x, y - half - 1 - text.height) & text.size;
        if (fits(above)) {
          rect = above;
        } else if (light != _Scene.chosen) {
          continue;
        }
      }
      taken.add(rect.inflate(clear ? 1 : 7));
      canvas.drawRRect(RRect.fromRectAndRadius(
          Rect.fromLTRB(rect.left - 3, rect.top, rect.right + 3, rect.bottom),
          const Radius.circular(5)), ground);
      text.paint(canvas, rect.topLeft);
    }
  }

  bool _covers(Rect name, int j) {
    final half = scene.look(j).size * camera.scale / 2 - 2;
    final x = scene.seen[2 * j], y = scene.seen[2 * j + 1];
    return x + half > name.left && x - half < name.right &&
        y + half > name.top && y - half < name.bottom;
  }

  @override
  bool shouldRepaint(_MapPainter old) => true;     // rebuilt only when something changed

  /// A screen reader hears who is in sight, once the map stands still.
  @override
  SemanticsBuilderCallback get semanticsBuilder => (size) => [
        for (final i in scene.order.where((i) => _within(size, i)).take(_mostSpoken))
          CustomPainterSemantics(
            key: ValueKey(scene.nodes[i].id),
            rect: Rect.fromCircle(
                center: camera.see(scene.physics.x(i), scene.physics.y(i)),
                radius: math.max(_MapCanvasState._reach, scene.look(i).size * camera.scale / 2)),
            properties: SemanticsProperties(
              button: true,
              selected: scene.lit[i] == _Scene.chosen,
              label: [scene.nodes[i].shown, ?scene.nodes[i].hint].join(', '),
              textDirection: scene.direction,
              onTap: () => onTap(i),
              onLongPress: scene.nodes[i].isYou ? null : () => onLongPress(i),
            ),
          ),
      ];

  @override
  bool shouldRebuildSemantics(_MapPainter old) => true;
}
