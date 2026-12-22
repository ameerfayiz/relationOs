import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../core/api/models.dart';
import '../../ui/pip.dart';
import '../../ui/widgets.dart';

/// Entities a page at a time (`GET /entities`), each drawn by [row]: the next
/// page is fetched when the user reaches the end. The People list, and the
/// people a circle is made of.
class PagedEntities extends StatefulWidget {
  const PagedEntities({super.key, required this.load, required this.row, required this.empty,
      this.banner});

  final Future<EntityPage> Function(int offset) load;
  final Widget Function(EntityRow row) row;

  /// What stands here when there is nobody.
  final Widget empty;

  /// Something to say above the list, when there is something.
  final Future<Widget?> Function()? banner;

  @override
  State<PagedEntities> createState() => _PagedEntitiesState();
}

class _PagedEntitiesState extends State<PagedEntities> {
  final List<EntityRow> _rows = [];
  int _total = 0;
  Widget? _banner;
  bool _loadingMore = false;

  Future<EntityPage> _first() async {
    final banner = widget.banner?.call();
    final page = await widget.load(0);
    _banner = await banner;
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
          if (_rows.isEmpty) return ListView(children: [widget.empty]);
          final more = _rows.length < _total;
          return CustomScrollView(
            physics: const AlwaysScrollableScrollPhysics(),
            slivers: [
              if (_banner case final banner?)
                SliverPadding(
                  padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
                  sliver: SliverToBoxAdapter(child: banner),
                ),
              SliverPadding(
                padding: const EdgeInsets.fromLTRB(16, 4, 16, 120),
                sliver: SliverRowCard(
                  count: _rows.length + (more ? 1 : 0),
                  row: (context, i) {
                    if (i < _rows.length) return widget.row(_rows[i]);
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
