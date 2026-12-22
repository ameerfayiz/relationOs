import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/today.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../people/person_screen.dart';

/// Pip's week: what the last seven days left behind (`GET /recap`, counted
/// by the server), and who is worth a word next.
class RecapScreen extends StatelessWidget {
  const RecapScreen({super.key});

  static String _n(int n, String one, String many) => '$n ${n == 1 ? one : many}';

  void _person(BuildContext context, int id, String name) => Navigator.of(context)
      .push(MaterialPageRoute<void>(builder: (_) => PersonScreen(id, name)));

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Scaffold(
      appBar: AppBar(title: const Text("Pip's week")),
      body: Loader<(Recap, DuePage)>(
        load: () async => (await api.recap(), await api.due()),
        builder: (context, data, _) {
          final (r, due) = data;
          final reach = TodayDigest(due.due).reach;
          return ListView(
            physics: const AlwaysScrollableScrollPhysics(),
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
            children: [
              Text(r.label, style: Txt.small),
              const SizedBox(height: 10),
              Bubble(
                tone: Palette.purple,
                child: Row(children: [
                  const Pip(mood: Mood.happy, size: 56),
                  const SizedBox(width: 12),
                  Expanded(
                    child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                      Text('I know ${_n(r.people, 'person', 'people')} now, and '
                          '${_n(r.facts, 'thing', 'things')} about them and you.',
                          style: Txt.strong),
                      Text(r.newFacts == 0 ? 'A quiet week for my memory'
                          : '+${r.newFacts} this week', style: Txt.small),
                    ]),
                  ),
                ]),
              ),
              if (r.newPeople.isNotEmpty) ...[
                const SectionLabel('New faces'),
                Wrap(spacing: 8, runSpacing: 8, children: [
                  for (final p in r.newPeople)
                    Pill(p.name, onPressed: () => _person(context, p.entityId, p.name)),
                  if (r.newPeopleCount > r.newPeople.length)
                    Padding(
                      padding: const EdgeInsets.all(12),
                      child: Text('and ${r.newPeopleCount - r.newPeople.length} more',
                          style: Txt.small),
                    ),
                ]),
              ],
              if (r.names.isNotEmpty || r.asked + r.askedBefore > 0) ...[
                const SectionLabel('What I learned'),
                Bubble(
                  child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                    for (final n in r.names)
                      Text('“${n.alias}” means ${n.name}', style: Txt.body),
                    if (r.asked + r.askedBefore > 0)
                      Text(
                          r.asked == 0 ? 'I did not have to ask who anyone was'
                              : 'I asked who you meant ${_n(r.asked, 'time', 'times')}'
                                  '${r.asked < r.askedBefore ? ' — ${r.askedBefore} the week before' : ''}',
                          style: Txt.body),
                  ]),
                ),
              ],
              const SectionLabel('You got done'),
              Row(children: [
                _Count(r.done, 'ticked off', Palette.mint),
                const SizedBox(width: 10),
                _Count(r.catchUps, r.catchUps == 1 ? 'catch-up' : 'catch-ups', Palette.blue),
                const SizedBox(width: 10),
                _Count(r.missed, 'slipped by', Palette.yellow),
              ]),
              if (reach.isNotEmpty) ...[
                const SectionLabel('Worth a word'),
                for (final i in reach)
                  ListTile(
                    contentPadding: EdgeInsets.zero,
                    leading: Avatar(i.entity),
                    title: Text(i.entity, style: Txt.strong),
                    subtitle: Text(i.lead, style: Txt.small),
                    onTap: () => _person(context, i.entityId, i.entity),
                  ),
              ],
            ],
          );
        },
      ),
    );
  }
}

class _Count extends StatelessWidget {
  const _Count(this.count, this.label, this.tone);

  final int count;
  final String label;
  final Tone tone;

  @override
  Widget build(BuildContext context) => Expanded(
        child: Bubble(
          tone: tone,
          padding: const EdgeInsets.symmetric(vertical: 14, horizontal: 8),
          child: Column(children: [
            Text('$count', style: Txt.title.copyWith(color: tone.ink)),
            Text(label, style: Txt.small, textAlign: TextAlign.center),
          ]),
        ),
      );
}
