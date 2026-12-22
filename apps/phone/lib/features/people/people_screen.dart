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
import 'manage.dart';
import 'map_view.dart';
import 'person_screen.dart';
import 'same_person_screen.dart';

/// Everyone, a page at a time (`GET /entities`): by name, the ones you
/// talked to lately, the ones past their rhythm, or what was put away; typing
/// narrows by name.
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
      SizedBox(
        width: 156,
        child: Segments(options: const [(false, 'List'), (true, 'Map')], selected: _map,
            onChanged: (map) => setState(() => _map = map)),
      ),
    ]);
    if (_map) {
      return Column(children: [
        Padding(padding: const EdgeInsets.fromLTRB(16, 12, 16, 4), child: header),
        const Expanded(child: MapView()),
      ]);
    }
    final circles = _kind == 'group';
    final shelf = _view == 'archived';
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
              Pill(label, filled: _kind == kind && !shelf, onPressed: () => setState(() {
                    _kind = kind;
                    _view = 'name';
                  })),
            Pill('Archived', filled: shelf, onPressed: () => setState(() {
                  _kind = null;
                  _view = 'archived';
                })),
          ]),
          const SizedBox(height: 10),
          if (shelf)
            const Text('Out of your lists, and I never bring them up. I still remember.',
                style: Txt.small)
          else if (circles)
            Row(children: [
              const Expanded(child: Text('A rhythm on a circle reaches everyone in it.',
                  style: Txt.small)),
              Pill('New circle', icon: Icons.add_rounded, filled: true,
                  onPressed: () => Navigator.of(context).push(MaterialPageRoute<void>(
                      builder: (_) => const NewCircleScreen()))),
            ])
          // Only people are called, met or overdue.
          else if (_kind != 'thing') Segments(options: _views, selected: _view,
              onChanged: (view) => setState(() => _view = view)),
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
              : shelf ? 'Nothing archived' : circles ? 'No circles yet' : _kind == 'thing' ? 'No things yet'
              : _view == 'overdue' ? 'Nobody is overdue' : 'No one here yet',
          emptyBody: shelf ? 'Long-press anyone or anything to archive or delete it.'
              : 'Tell me about someone and they will appear here.',
        ),
      ),
    ]);
  }
}

/// A list that fetches the next page when the user reaches the end.
class _PagedPeople extends StatefulWidget {
  const _PagedPeople({super.key, required this.load, required this.emptyTitle,
      required this.emptyBody, required this.asks});

  /// Also say when pairs wait to be told apart.
  final bool asks;

  final Future<EntityPage> Function(int offset) load;
  final String emptyTitle;
  final String emptyBody;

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

  /// Asked for by the last row as it comes into view — while the list is being
  /// laid out, so the flag (drawn nowhere) is no setState. A page that fails is
  /// asked for again when that row next comes into view, not at once for ever.
  Future<void> _more() async {
    if (_loadingMore || _rows.length >= _total) return;
    _loadingMore = true;
    try {
      final page = await widget.load(_rows.length);
      if (!mounted) return;
      setState(() {
        _rows.addAll(page.entities);
        _total = page.total;
      });
    } on Object catch (e) {
      if (mounted) showError(context, e);
    } finally {
      _loadingMore = false;
    }
  }

  @override
  Widget build(BuildContext context) => Loader<EntityPage>(
        load: _first,
        builder: (context, _, _) {
          if (_rows.isEmpty) {
            return ListView(children: [EmptyState(title: widget.emptyTitle,
                body: widget.emptyBody)]);
          }
          final more = _rows.length < _total;
          return CustomScrollView(
            physics: const AlwaysScrollableScrollPhysics(),
            slivers: [
              if (_pairs > 0)
                SliverPadding(
                  padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
                  sliver: SliverToBoxAdapter(child: SamePersonBanner(_pairs)),
                ),
              SliverPadding(
                padding: const EdgeInsets.fromLTRB(16, 4, 16, 120),
                sliver: SliverRowCard(
                  count: _rows.length + (more ? 1 : 0),
                  row: (context, i) {
                    if (i < _rows.length) return _PersonRow(_rows[i]);
                    unawaited(_more());
                    return const Padding(
                      padding: EdgeInsets.all(16),
                      child: Center(child: Pip(mood: Mood.think, size: 40)),
                    );
                  },
                ),
              ),
            ],
          );
        },
      );
}

/// Who, what tells them apart, and how long since you talked.
class _PersonRow extends StatelessWidget {
  const _PersonRow(this.row);

  final EntityRow row;

  @override
  Widget build(BuildContext context) {
    final ago = row.lastTouch?.ago;
    final late = row.overdueDays;
    return CardRow(
      leading: Avatar(row.name),
      title: row.name,
      detail: [
        if (row.kind != 'person') row.kind,
        ?row.hint,
        if (late != null) '$late days past your rhythm',
        if (row.openLoops > 0) '${row.openLoops} open',
      ].join(' · '),
      onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(
          builder: (_) => PersonScreen(row.id, row.name))),
      onLongPress: () => manage(context, row.id, row.name, archived: row.archived),
      trailing: [
        if (row.archived) QuietButton('Bring back',
            onPressed: () => setArchived(context, row.id, archived: false))
        else if (late != null) Tag(ago ?? 'not yet', Palette.coral)
        else if (ago != null) Text(ago, style: Txt.sub),
      ],
    );
  }
}
