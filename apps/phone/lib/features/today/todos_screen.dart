import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../people/why_screen.dart';

/// Everything still open (`GET /facts?open=true`), newest first: tick it
/// off, or say what you finished and let the server find it.
class TodosScreen extends StatefulWidget {
  const TodosScreen({super.key});

  @override
  State<TodosScreen> createState() => _TodosScreenState();
}

class _TodosScreenState extends State<TodosScreen> {
  static const _page = 50;

  /// The list grows by whole pages and is reloaded as one read, so a tick
  /// never leaves a stale page behind.
  int _pages = 1;

  Future<(List<CardFact>, bool)> _load() async {
    final api = Services.of(context).api;
    final facts = <CardFact>[];
    int? before;
    var total = 0;
    for (var i = 0; i < _pages; i++) {
      final page = await api.todos(limit: _page, before: before);
      facts.addAll(page.facts);
      total = page.total;
      before = page.nextBefore;
      if (before == null) break;
    }
    if (mounted) setState(() => _total = total);
    return (facts, before != null);
  }

  /// How many, for the bar; null until the first answer.
  int? _total;

  @override
  Widget build(BuildContext context) {
    final Services(:api, :composer) = Services.of(context);
    return Scaffold(
      appBar: AppBar(title: const Text('To-dos'), actions: [
        if (_total case final total? when total > 0)
          Padding(
            padding: const EdgeInsets.only(right: 16),
            child: Tag('$total open', Palette.purple),
          ),
      ]),
      body: Loader<(List<CardFact>, bool)>(
        key: ValueKey(_pages),
        load: _load,
        builder: (context, data, _) {
          final (facts, more) = data;
          if (facts.isEmpty) {
            return ListView(children: const [
              EmptyState(title: 'Nothing open',
                  body: 'Say “remind me to return Arjun\'s book” and it lands here.'),
            ]);
          }
          return CustomScrollView(
            physics: const AlwaysScrollableScrollPhysics(),
            slivers: [
              SliverPadding(
                padding: const EdgeInsets.fromLTRB(16, 4, 16, 12),
                sliver: SliverToBoxAdapter(
                  child: Notice(
                    tone: Palette.purple,
                    leading: const RoundIcon(Icons.mic_none_rounded, Palette.met,
                        size: 44),
                    title: 'I finished something',
                    detail: 'Say it, and Pip offers to tick it off',
                    onTap: () => composer.start('I finished '),
                  ),
                ),
              ),
              SliverPadding(
                padding: const EdgeInsets.symmetric(horizontal: 16),
                sliver: SliverRowCard(
                  count: facts.length,
                  row: (context, i) {
                    final f = facts[i];
                    return CardRow(
                      leading: TickRing(onPressed: () => act(context,
                          () => api.resolveLoop(f.factId), done: '✓ done')),
                      title: f.title,
                      detail: [
                        if (f.entity != 'me') f.entity,
                        if (f.label case final label?) label
                        else if (f.said case final said?) 'since $said',
                      ].join(' · '),
                      onTap: () => WhyScreen.open(context, f.factId),
                    );
                  },
                ),
              ),
              SliverPadding(
                padding: const EdgeInsets.fromLTRB(16, 16, 16, 48),
                sliver: SliverToBoxAdapter(
                  child: !more ? null : Center(child: Pill('Show more',
                      onPressed: () => setState(() => _pages++))),
                ),
              ),
            ],
          );
        },
      ),
    );
  }
}
