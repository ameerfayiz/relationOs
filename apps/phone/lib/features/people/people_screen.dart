import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'person_screen.dart';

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
    return Column(children: [
      Padding(
        padding: const EdgeInsets.fromLTRB(16, 12, 16, 8),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          const Text('People', style: Txt.title),
          const SizedBox(height: 12),
          TextField(
            onChanged: _search,
            textInputAction: TextInputAction.search,
            decoration: const InputDecoration(
                hintText: 'Find someone or something',
                prefixIcon: Icon(Icons.search_rounded)),
          ),
          const SizedBox(height: 10),
          SegmentedButton<String>(
            segments: [for (final (v, l) in _views) ButtonSegment(value: v, label: Text(l))],
            selected: {_view},
            showSelectedIcon: false,
            onSelectionChanged: (s) => setState(() => _view = s.first),
          ),
        ]),
      ),
      Expanded(
        child: _PagedPeople(
          key: ValueKey('$_view|$_query'),
          load: (offset) => api.entities(
              q: _query.isEmpty ? null : _query, view: _view, limit: _page, offset: offset),
          emptyTitle: _query.isNotEmpty ? 'Nobody called “$_query” yet'
              : _view == 'overdue' ? 'Nobody is overdue' : 'No one here yet',
        ),
      ),
    ]);
  }
}

/// A list that fetches the next page when the user reaches the end.
class _PagedPeople extends StatefulWidget {
  const _PagedPeople({super.key, required this.load, required this.emptyTitle});

  final Future<EntityPage> Function(int offset) load;
  final String emptyTitle;

  @override
  State<_PagedPeople> createState() => _PagedPeopleState();
}

class _PagedPeopleState extends State<_PagedPeople> {
  final List<EntityRow> _rows = [];
  int _total = 0;
  bool _loadingMore = false;

  Future<EntityPage> _first() async {
    final page = await widget.load(0);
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
            itemCount: _rows.length + (_rows.length < _total ? 1 : 0),
            itemBuilder: (context, i) {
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
