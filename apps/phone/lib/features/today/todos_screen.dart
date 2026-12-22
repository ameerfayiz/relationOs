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

  Future<(List<CardFact>, int, bool)> _load() async {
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
    return (facts, total, before != null);
  }

  @override
  Widget build(BuildContext context) {
    final Services(:api, :composer) = Services.of(context);
    return Scaffold(
      appBar: AppBar(title: const Text('To-dos')),
      body: Loader<(List<CardFact>, int, bool)>(
        key: ValueKey(_pages),
        load: _load,
        builder: (context, data, _) {
          final (facts, total, more) = data;
          return ListView(
            physics: const AlwaysScrollableScrollPhysics(),
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
            children: [
              if (facts.isEmpty)
                const EmptyState(title: 'Nothing open',
                    body: 'Say “remind me to return Arjun\'s book” and it lands here.')
              else ...[
                Row(children: [
                  Expanded(child: Text('$total open', style: Txt.strong)),
                  Pill('I finished something',
                      onPressed: () => composer.start('I finished ')),
                ]),
                const SizedBox(height: 10),
              ],
              for (final f in facts)
                Padding(
                  padding: const EdgeInsets.only(bottom: 8),
                  child: Bubble(
                    padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 6),
                    onTap: () => WhyScreen.open(context, f.factId),
                    child: Row(children: [
                      IconButton(
                        tooltip: 'Done',
                        icon: Icon(Icons.radio_button_unchecked_rounded,
                            color: Palette.mint.ink),
                        onPressed: () => act(context, () => api.resolveLoop(f.factId),
                            done: '✓ done'),
                      ),
                      Expanded(
                        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                          Text(f.text, style: Txt.strong),
                          if ([
                            if (f.entity != 'me') f.entity, ?f.label,
                          ] case final sub when sub.isNotEmpty)
                            Text(sub.join(' · '), style: Txt.small),
                        ]),
                      ),
                    ]),
                  ),
                ),
              if (more)
                Center(child: Pill('Show more', onPressed: () => setState(() => _pages++))),
            ],
          );
        },
      ),
    );
  }
}
