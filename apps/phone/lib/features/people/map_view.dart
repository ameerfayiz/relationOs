import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'manage.dart';
import 'map_layout.dart';
import 'person_screen.dart';

/// The people map (`GET /graph`, two hops, as many ties as fit a screen):
/// you in the middle, whoever you are tied to around you, their people
/// outside them. Tapping someone lights up how you reach them — the chain is
/// the server's, never walked here — and any of them can be put in the
/// middle to see further.
class MapView extends StatefulWidget {
  const MapView({super.key, this.center});

  /// Who is in the middle at first; null = you.
  final int? center;

  @override
  State<MapView> createState() => _MapViewState();
}

class _MapViewState extends State<MapView> {
  late int? _center = widget.center;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Loader<Graph>(
      key: ValueKey(_center),
      load: () => api.graph(_center, depth: 2),
      builder: (context, graph, _) => _Map(
        graph,
        center: _center,
        onCenter: (id) => setState(() => _center = id),
      ),
    );
  }
}

/// A person's own map, from their page.
class MapScreen extends StatelessWidget {
  const MapScreen(this.center, this.name, {super.key});

  final int center;
  final String name;

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: Text('$name on your map')),
        body: MapView(center: center),
      );
}

class _Map extends StatefulWidget {
  const _Map(this.graph, {required this.center, required this.onCenter});

  final Graph graph;
  final int? center;
  final void Function(int? id) onCenter;

  @override
  State<_Map> createState() => _MapState();
}

class _MapState extends State<_Map> {
  /// Someone else's map opens on how you reach them.
  late int? _picked = widget.center;
  late List<GraphStep>? _path = widget.graph.path;
  bool _looking = false;

  @override
  void didUpdateWidget(_Map old) {
    super.didUpdateWidget(old);
    if (identical(old.graph.raw, widget.graph.raw)) return;
    // The graph changed under the map: what was picked may be gone.
    _picked = widget.center;
    _path = widget.graph.path;
  }

  Future<void> _manage(GraphNode n) async {
    final gone = await manage(context, n.id, n.name, kind: n.kind);
    // Whoever the map stood on is no more.
    if (gone != null && mounted && n.id == widget.center) widget.onCenter(gone.into);
  }

  Future<void> _pick(GraphNode n) async {
    setState(() {
      _picked = n.id;
      _path = null;
      _looking = !n.isYou;
    });
    if (n.isYou) return;
    List<GraphStep>? path;
    try {
      path = (await Services.of(context).api.graph(n.id)).path;
    } on Object catch (e) {
      if (mounted) showError(context, e);
    }
    // Another tap since: this answer is about someone no longer picked.
    if (!mounted || _picked != n.id) return;
    setState(() {
      _path = path;
      _looking = false;
    });
  }

  @override
  Widget build(BuildContext context) {
    final nodes = widget.graph.nodes;
    final you = nodes.where((n) => n.isYou).firstOrNull;
    final middle = widget.center ?? you?.id ?? nodes.first.id;
    final picked = nodes.where((n) => n.id == _picked).firstOrNull;
    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 4, 16, 120),
      children: [
        if (widget.center != null)
          Align(
            alignment: Alignment.centerLeft,
            child: Pill('Back to you', icon: Icons.my_location_rounded,
                onPressed: () => widget.onCenter(null)),
          ),
        const SizedBox(height: 8),
        SizedBox(
          height: 400,
          child: Bubble(
            padding: EdgeInsets.zero,
            child: ClipRRect(
              borderRadius: BorderRadius.circular(Radii.card),
              child: _Canvas(
                key: ValueKey(middle),
                graph: widget.graph,
                middle: middle,
                picked: picked?.id,
                path: {
                  if (_path != null && you != null) you.id,
                  for (final s in _path ?? const <GraphStep>[]) s.id,
                },
                onPick: _pick,
                onManage: _manage,
              ),
            ),
          ),
        ),
        const SizedBox(height: 12),
        if (nodes.length == 1)
          const EmptyState(title: 'Nobody on the map yet',
              body: 'Tell me how you know someone: “Arjun is my friend, he works at Zoho”.')
        else
          _Sheet(
            picked,
            path: _path,
            looking: _looking,
            onCenter: picked == null || picked.id == middle ? null
                : () => widget.onCenter(picked.isYou ? null : picked.id),
          ),
        if (widget.graph.more)
          const Padding(
            padding: EdgeInsets.only(top: 10),
            child: Text('Not everyone fits. Put someone in the middle to see around them.',
                style: Txt.small, textAlign: TextAlign.center),
          ),
      ],
    );
  }
}

/// The shape and colours a kind is drawn with.
({double size, double corner, Tone tone}) _look(GraphNode n) => switch (n.kind) {
      'self' => (size: 58, corner: 29, tone: const Tone(Palette.pipFace, Palette.accent)),
      'org' || 'place' => (size: 44, corner: 14, tone: Palette.blue),
      'group' || 'event' => (size: 44, corner: 14, tone: Palette.mint),
      'thing' => (size: 40, corner: 12, tone: Palette.yellow),
      _ => (size: 44, corner: 22, tone: Palette.purple),
    };

class _Canvas extends StatefulWidget {
  const _Canvas({super.key, required this.graph, required this.middle, required this.picked,
      required this.path, required this.onPick, required this.onManage});

  final Graph graph;
  final int middle;
  final int? picked;
  final Set<int> path;
  final void Function(GraphNode) onPick;
  final void Function(GraphNode) onManage;

  @override
  State<_Canvas> createState() => _CanvasState();
}

class _CanvasState extends State<_Canvas> {
  static const _labelWidth = 84.0;
  final _view = TransformationController();
  Size? _fitted;

  @override
  void dispose() {
    _view.dispose();
    super.dispose();
  }

  /// Everything in sight at first; after that the view is the user's.
  void _fit(Size window, double side) {
    if (_fitted == window) return;
    _fitted = window;
    final scale = math.min(1.0, window.shortestSide / side);
    _view.value = Matrix4.translationValues(
            (window.width - side * scale) / 2, (window.height - side * scale) / 2, 0)
        .scaledByDouble(scale, scale, 1, 1);
  }

  @override
  Widget build(BuildContext context) {
    final nodes = widget.graph.nodes;
    final edges = widget.graph.edges;
    final at = layoutMap(widget.middle, [for (final n in nodes) n.id],
        [for (final e in edges) (e.a, e.b)]);
    final reach = at.values.fold(0.0, (r, o) => math.max(r, o.distance));
    final side = 2 * (reach + _labelWidth / 2 + 12);
    final spots = {for (final e in at.entries) e.key: e.value + Offset(side / 2, side / 2)};
    final picked = widget.picked;
    final near = {
      ?picked,
      ...widget.path,
      for (final e in edges)
        if (e.a == picked) e.b else if (e.b == picked) e.a,
    };
    return LayoutBuilder(builder: (context, box) {
      _fit(box.biggest, side);
      return InteractiveViewer(
        transformationController: _view,
        constrained: false,
        boundaryMargin: const EdgeInsets.all(120),
        minScale: .3,
        maxScale: 2.5,
        child: SizedBox.square(
          dimension: side,
          child: Stack(children: [
            Positioned.fill(
              child: CustomPaint(painter: _Edges([
                for (final e in edges)
                  if ((spots[e.a], spots[e.b]) case (final a?, final b?))
                    (a, b, widget.path.contains(e.a) && widget.path.contains(e.b)
                        ? _Tie.path
                        : e.a == picked || e.b == picked ? _Tie.near : _Tie.other),
              ])),
            ),
            for (final n in nodes)
              if (spots[n.id] case final spot?)
                Positioned(
                  left: spot.dx - _labelWidth / 2,
                  top: spot.dy - _look(n).size / 2,
                  width: _labelWidth,
                  child: _Node(
                    n,
                    picked: n.id == picked,
                    onPath: widget.path.contains(n.id),
                    faint: picked != null && !near.contains(n.id),
                    onTap: () => widget.onPick(n),
                    onLongPress: n.isYou ? null : () => widget.onManage(n),
                  ),
                ),
          ]),
        ),
      );
    });
  }
}

enum _Tie {
  path(Color(0xFF6B4FA8), 4),
  near(Color(0xFFC9B6F2), 3),
  other(Color(0xFFE4DAEC), 2);

  const _Tie(this.color, this.width);
  final Color color;
  final double width;
}

class _Edges extends CustomPainter {
  const _Edges(this.lines);

  final List<(Offset, Offset, _Tie)> lines;

  @override
  void paint(Canvas canvas, Size size) {
    for (final (a, b, tie) in lines) {
      canvas.drawLine(a, b, Paint()
        ..color = tie.color
        ..strokeWidth = tie.width
        ..strokeCap = StrokeCap.round);
    }
  }

  @override
  bool shouldRepaint(_Edges old) => old.lines != lines;
}

class _Node extends StatelessWidget {
  const _Node(this.node, {required this.picked, required this.onPath, required this.faint,
      required this.onTap, required this.onLongPress});

  final GraphNode node;
  final bool picked;
  final bool onPath;
  final bool faint;
  final VoidCallback onTap;
  final VoidCallback? onLongPress;

  @override
  Widget build(BuildContext context) {
    final look = _look(node);
    final rim = picked ? _Tie.path.color : onPath ? const Color(0xFFB9A2EC) : Palette.surface;
    return Semantics(
      button: true,
      selected: picked,
      label: [node.shown, ?node.hint].join(', '),
      excludeSemantics: true,
      onTap: onTap,
      onLongPress: onLongPress,
      child: GestureDetector(
        behavior: HitTestBehavior.opaque,
        onTap: onTap,
        onLongPress: onLongPress,
        child: Opacity(
          opacity: faint ? .35 : 1,
          child: Column(mainAxisSize: MainAxisSize.min, children: [
            Container(
              width: look.size,
              height: look.size,
              alignment: Alignment.center,
              decoration: BoxDecoration(
                color: look.tone.wash,
                borderRadius: BorderRadius.circular(look.corner),
                border: Border.all(color: rim, width: 3),
              ),
              child: Text(node.isYou ? 'You' : Avatar.initials(node.name),
                  style: Txt.strong.copyWith(color: look.tone.ink, fontSize: 15)),
            ),
            if (!node.isYou)
              Text(node.name, maxLines: 1, overflow: TextOverflow.ellipsis,
                  textAlign: TextAlign.center,
                  style: Txt.small.copyWith(fontSize: 12, color: Palette.ink)),
          ]),
        ),
      ),
    );
  }
}

/// Who is picked, and the way to them.
class _Sheet extends StatelessWidget {
  const _Sheet(this.node, {required this.path, required this.looking, required this.onCenter});

  final GraphNode? node;
  final List<GraphStep>? path;
  final bool looking;
  final VoidCallback? onCenter;

  @override
  Widget build(BuildContext context) {
    final n = node, steps = path;
    if (n == null) {
      return const Bubble(
        child: Text('Tap anyone on the map to see how you are connected.', style: Txt.body),
      );
    }
    return Bubble(
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(children: [
          Avatar(n.shown, tone: _look(n).tone),
          const SizedBox(width: 12),
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(n.shown, style: Txt.heading),
              if (n.hint case final hint?) Text(hint, style: Txt.small),
            ]),
          ),
          if (!n.isYou)
            Pill('Open', filled: true, onPressed: () => Navigator.of(context).push(
                MaterialPageRoute<void>(builder: (_) => PersonScreen(n.id, n.name)))),
        ]),
        if (steps != null && steps.isNotEmpty) ...[
          const SizedBox(height: 12),
          Text(steps.length == 1 ? 'DIRECTLY CONNECTED'
              : 'HOW YOU REACH ${n.name.toUpperCase()} · ${steps.length} STEPS',
              style: Txt.label.copyWith(color: Palette.purple.ink)),
          const SizedBox(height: 8),
          Text.rich(TextSpan(style: Txt.strong, children: [
            const TextSpan(text: 'You'),
            for (final s in steps) ...[
              TextSpan(text: ' → ', style: TextStyle(color: Palette.purple.ink)),
              TextSpan(text: s.name),
              TextSpan(text: ' · ${s.relation}', style: Txt.small),
            ],
          ])),
        ] else if (!n.isYou && !looking) ...[
          const SizedBox(height: 10),
          const Text("I don't know how you two are connected yet.", style: Txt.small),
        ],
        if (onCenter != null) ...[
          const SizedBox(height: 12),
          Pill('Put ${n.isYou ? 'yourself' : n.name} in the middle',
              icon: Icons.center_focus_strong_rounded, onPressed: onCenter),
        ],
      ]),
    );
  }
}
