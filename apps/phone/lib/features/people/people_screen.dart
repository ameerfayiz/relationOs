import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/errors.dart';
import '../../core/api/models.dart';
import '../../core/api/relation_api.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'circle_screen.dart';
import 'manage.dart';
import 'map_view.dart';
import 'paged_entities.dart';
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

  /// Pairs waiting to be told apart. An extra: without its answer (a server
  /// older than this app, a dropped connection) the list still shows.
  static Future<Widget?> _waitingPairs(RelationApi api) async {
    try {
      final pairs = (await api.samePerson(limit: 1)).total;
      return pairs > 0 ? SamePersonBanner(pairs) : null;
    } on ApiException {
      return null;
    }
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
                      builder: (_) => const CircleScreen()))),
            ])
          // Only people are called, met or overdue.
          else if (_kind != 'thing') Segments(options: _views, selected: _view,
              onChanged: (view) => setState(() => _view = view)),
        ]),
      ),
      Expanded(
        child: PagedEntities(
          key: ValueKey('$_kind|$_view|$_query'),
          row: _PersonRow.new,
          // Only on the plain list: a search or a view is about something else.
          banner: _query.isEmpty && _kind == null && _view == 'name'
              ? () => _waitingPairs(api) : null,
          load: (offset) => api.entities(
              q: _query.isEmpty ? null : _query, kind: _kind, view: _view, limit: _page, offset: offset),
          empty: EmptyState(
            title: _query.isNotEmpty ? 'Nobody called “$_query” yet'
                : shelf ? 'Nothing archived' : circles ? 'No circles yet' : _kind == 'thing' ? 'No things yet'
                : _view == 'overdue' ? 'Nobody is overdue' : 'No one here yet',
            body: shelf ? 'Long-press anyone or anything to archive or delete it.'
                : 'Tell me about someone and they will appear here.',
          ),
        ),
      ),
    ]);
  }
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
        ?row.kindWord,
        ?row.hint,
        if (late != null) '$late days past your rhythm',
        if (row.openLoops > 0) '${row.openLoops} open',
      ].join(' · '),
      onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(
          builder: (_) => PersonScreen(row.id, row.name))),
      onLongPress: () => manage(context, row.id, row.name,
          kind: row.kind, archived: row.archived),
      trailing: [
        if (row.archived) QuietButton('Bring back',
            onPressed: () => setArchived(context, row.id, archived: false))
        else if (late != null) Tag(ago ?? 'not yet', Palette.coral)
        else if (ago != null) Text(ago, style: Txt.sub),
      ],
    );
  }
}
