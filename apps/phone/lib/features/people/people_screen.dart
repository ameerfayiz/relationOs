import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/errors.dart';
import '../../core/api/models.dart';
import '../../core/api/relation_api.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'circle_screen.dart';
import 'map_view.dart';
import 'person_screen.dart';
import 'same_person_screen.dart';

/// Everyone, a page at a time (`GET /entities`): by name, the ones you
/// talked to lately, or the ones past their rhythm; typing narrows by name.
class PeopleScreen extends StatefulWidget {
  const PeopleScreen({super.key});

  @override
  State<PeopleScreen> createState() => _PeopleScreenState();
}

class _PeopleScreenState extends State<PeopleScreen> {
  static const _views = [('name', 'A–Z'), ('recent', 'Recent'), ('overdue', 'Overdue')];
  static const _page = 50;

  static const _kinds = [(null, 'All'), ('person', 'People'), ('group', 'Circles'),
    ('thing', 'Things')];

  bool _map = false;
  String? _kind;
  String _view = 'name';
  String _query = '';
  Timer? _debounce;

  @override
  void dispose() {
    _debounce?.cancel();
    super.dispose();
  }

  void _search(String q) {
    _debounce?.cancel();
    _debounce = Timer(const Duration(milliseconds: 250),
        () => setState(() => _query = q.trim()));
  }

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    final header = Row(children: [
      const Expanded(child: Text('People', style: Txt.title)),
      SegmentedButton<bool>(
        segments: const [ButtonSegment(value: false, label: Text('List')),
          ButtonSegment(value: true, label: Text('Map'))],
        selected: {_map},
        showSelectedIcon: false,
        onSelectionChanged: (s) => setState(() => _map = s.first),
      ),
    ]);
    if (_map) {
      return Column(children: [
        Padding(padding: const EdgeInsets.fromLTRB(16, 12, 16, 4), child: header),
        const Expanded(child: MapView()),
      ]);
    }
    final circles = _kind == 'group';
    return Column(children: [
      Padding(
        padding: const EdgeInsets.fromLTRB(16, 12, 16, 8),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          header,
          const SizedBox(height: 12),
          TextField(
            onChanged: _search,
            textInputAction: TextInputAction.search,
            decoration: const InputDecoration(
                hintText: 'Find someone or something',
                prefixIcon: Icon(Icons.search_rounded)),
          ),
          const SizedBox(height: 10),
          Wrap(spacing: 8, children: [
            for (final (kind, label) in _kinds)
              Pill(label, filled: _kind == kind, onPressed: () => setState(() {
                    _kind = kind;
                    _view = 'name';
                  })),
          ]),
          const SizedBox(height: 10),
          if (circles)
            Row(children: [
              const Expanded(child: Text('A rhythm on a circle reaches everyone in it.',
                  style: Txt.small)),
              Pill('New circle', icon: Icons.add_rounded, filled: true,
                  onPressed: () => Navigator.of(context).push(MaterialPageRoute<void>(
                      builder: (_) => const NewCircleScreen()))),
            ])
          // Only people are called, met or overdue.
          else if (_kind != 'thing') SegmentedButton<String>(
            segments: [for (final (v, l) in _views) ButtonSegment(value: v, label: Text(l))],
            selected: {_view},
            showSelectedIcon: false,
            onSelectionChanged: (s) => setState(() => _view = s.first),
          ),
        ]),
      ),
      Expanded(
        child: _PagedPeople(
          key: ValueKey('$_kind|$_view|$_query'),
          // Only on the plain list: a search or a view is about something else.
          asks: _query.isEmpty && _kind == null && _view == 'name',
          load: (offset) => api.entities(
              q: _query.isEmpty ? null : _query, kind: _kind, view: _view, limit: _page, offset: offset),
          emptyTitle: _query.isNotEmpty ? 'Nobody called “$_query” yet'
              : circles ? 'No circles yet' : _kind == 'thing' ? 'No things yet'
              : _view == 'overdue' ? 'Nobody is overdue' : 'No one here yet',
        ),
      ),
    ]);
  }
}

/// A list that fetches the next page when the user reaches the end.
class _PagedPeople extends StatefulWidget {
  const _PagedPeople({super.key, required this.load, required this.emptyTitle,
      required this.asks});

  /// Also say when pairs wait to be told apart.
  final bool asks;

  final Future<EntityPage> Function(int offset) load;
  final String emptyTitle;

  @override
  State<_PagedPeople> createState() => _PagedPeopleState();
}

class _PagedPeopleState extends State<_PagedPeople> {
  final List<EntityRow> _rows = [];
  int _total = 0;
  int _pairs = 0;
  bool _loadingMore = false;

  /// The banner is an extra: without its answer (a server older than this
  /// app, a dropped connection) the list still shows.
  static Future<int> _waitingPairs(RelationApi api) async {
    try {
      return (await api.samePerson(limit: 1)).total;
    } on ApiException {
      return 0;
    }
  }

  Future<EntityPage> _first() async {
    final pairs = widget.asks ? _waitingPairs(Services.of(context).api) : null;
    final page = await widget.load(0);
    _pairs = await pairs ?? 0;
    _rows
      ..clear()
      ..addAll(page.entities);
    _total = page.total;
    return page;
  }

  Future<void> _more() async {
    if (_loadingMore || _rows.length >= _total) return;
    setState(() => _loadingMore = true);
    try {
      final page = await widget.load(_rows.length);
      setState(() {
        _rows.addAll(page.entities);
        _total = page.total;
      });
    } on Object catch (e) {
      if (mounted) showError(context, e);
    } finally {
      if (mounted) setState(() => _loadingMore = false);
    }
  }

  @override
  Widget build(BuildContext context) => Loader<EntityPage>(
        load: _first,
        builder: (context, _, _) {
          if (_rows.isEmpty) {
            return ListView(children: [EmptyState(title: widget.emptyTitle,
                body: 'Tell me about someone and they will appear here.')]);
          }
          return ListView.builder(
            physics: const AlwaysScrollableScrollPhysics(),
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 120),
            itemCount: _rows.length + (_rows.length < _total ? 1 : 0) + (_pairs > 0 ? 1 : 0),
            itemBuilder: (context, at) {
              if (at == 0 && _pairs > 0) {
                return Padding(padding: const EdgeInsets.symmetric(vertical: 8),
                    child: SamePersonBanner(_pairs));
              }
              final i = at - (_pairs > 0 ? 1 : 0);
              if (i == _rows.length) {
                unawaited(_more());
                return const Padding(
                  padding: EdgeInsets.all(16),
                  child: Center(child: Pip(mood: Mood.think, size: 40)),
                );
              }
              return _PersonRow(_rows[i]);
            },
          );
        },
      );
}

class _PersonRow extends StatelessWidget {
  const _PersonRow(this.row);

  final EntityRow row;

  @override
  Widget build(BuildContext context) {
    final touch = row.lastTouch;
    final sub = [
      if (row.kind != 'person') row.kind,
      if (row.overdueDays case final d?) '$d days past your rhythm',
      if (touch != null) '${touch.channel} ${touch.ago}',
      if (row.openLoops > 0) '${row.openLoops} open',
    ].join(' · ');
    return ListTile(
      contentPadding: const EdgeInsets.symmetric(horizontal: 4, vertical: 2),
      leading: Avatar(row.name),
      title: Text(row.name, style: Txt.strong),
      subtitle: sub.isEmpty ? null : Text(sub, style: Txt.small),
      trailing: const Icon(Icons.chevron_right_rounded, color: Palette.muted),
      onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(
          builder: (_) => PersonScreen(row.id, row.name))),
    );
  }
}
