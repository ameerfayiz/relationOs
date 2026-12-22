import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'manage.dart';
import 'map_canvas.dart';
import 'person_screen.dart';

/// The people map (`GET /graph`): you, whoever you are tied to, their people
/// and so on, up to what the server gives one map. Tapping someone lights up
/// how you reach them — the chain is the server's, never walked here — and any
/// of them can be put in the middle to see further.
class MapView extends StatefulWidget {
  const MapView({super.key, this.center});

  /// Who is in the middle at first; null = you.
  final int? center;

  /// How far a map reaches, and how many ties it asks for: the server's most.
  static const _hops = 6, _ties = 3000;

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
      load: () => api.graph(_center, depth: MapView._hops, limit: MapView._ties),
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

  /// What the server says of the picked one; a large map comes without hints.
  String? _hint;

  @override
  void didUpdateWidget(_Map old) {
    super.didUpdateWidget(old);
    if (identical(old.graph.raw, widget.graph.raw)) return;
    // The graph changed under the map: what was picked may be gone.
    _picked = widget.center;
    _path = widget.graph.path;
    _hint = null;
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
      _hint = n.hint;
      _looking = !n.isYou;
    });
    if (n.isYou) return;
    Graph? about;
    try {
      about = await Services.of(context).api.graph(n.id);
    } on Object catch (e) {
      if (mounted) showError(context, e);
    }
    // Another tap since: this answer is about someone no longer picked.
    if (!mounted || _picked != n.id) return;
    setState(() {
      _path = about?.path;
      _hint ??= about?.nodes.where((m) => m.id == n.id).firstOrNull?.hint;
      _looking = false;
    });
  }

  @override
  Widget build(BuildContext context) {
    final nodes = widget.graph.nodes;
    final you = nodes.where((n) => n.isYou).firstOrNull;
    final middle = widget.center ?? you?.id ?? nodes.first.id;
    final picked = nodes.where((n) => n.id == _picked).firstOrNull;
    final sheet = Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
      if (nodes.length == 1)
        const EmptyState(title: 'Nobody on the map yet',
            body: 'Tell me how you know someone: “Arjun is my friend, he works at Zoho”.')
      else
        _Sheet(
          picked,
          hint: _hint ?? picked?.hint,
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
    ]);
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 4, 16, 0),
      child: LayoutBuilder(
        builder: (context, box) => Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          if (widget.center != null)
            Pill('Back to you', icon: Icons.my_location_rounded,
                onPressed: () => widget.onCenter(null)),
          const SizedBox(height: 8),
          Expanded(
            child: Bubble(
              padding: EdgeInsets.zero,
              child: ClipRRect(
                borderRadius: BorderRadius.circular(Radii.card),
                child: MapCanvas(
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
          // The map has the room; what is said about it scrolls in the rest.
          ConstrainedBox(
            constraints: BoxConstraints(maxHeight: box.maxHeight * .5),
            child: SingleChildScrollView(
              padding: const EdgeInsets.only(top: 12, bottom: 24),
              child: sheet,
            ),
          ),
        ]),
      ),
    );
  }
}

/// Who is picked, and the way to them.
class _Sheet extends StatelessWidget {
  const _Sheet(this.node, {required this.hint, required this.path, required this.looking, required this.onCenter});

  final GraphNode? node;
  final String? hint;
  final List<GraphStep>? path;
  final bool looking;
  final VoidCallback? onCenter;

  @override
  Widget build(BuildContext context) {
    final n = node, steps = path;
    if (n == null) {
      return const Bubble(
        child: Text('Tap anyone on the map to see how you are connected, or drag them about.', style: Txt.body),
      );
    }
    return Bubble(
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(children: [
          Avatar(n.shown, tone: lookOf(n).tone),
          const SizedBox(width: 12),
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(n.shown, style: Txt.heading),
              if (hint case final hint?) Text(hint, style: Txt.small),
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
