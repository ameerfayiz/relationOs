import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/today.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../people/person_screen.dart';
import '../today/actions.dart';

/// Pip's week: what the last seven days left behind (`GET /recap`, counted
/// by the server), and who is worth a word next.
class RecapScreen extends StatefulWidget {
  const RecapScreen({super.key});

  @override
  State<RecapScreen> createState() => _RecapScreenState();
}

class _RecapScreenState extends State<RecapScreen> {
  /// Ideas the user said no to here; the server offers each once anyway.
  final Set<int> _declined = {};

  static String _n(int n, String one, String many) => '$n ${n == 1 ? one : many}';

  void _person(BuildContext context, int id, String name) => Navigator.of(context)
      .push(MaterialPageRoute<void>(builder: (_) => PersonScreen(id, name)));

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Scaffold(
      appBar: AppBar(title: const Text("Pip's week")),
      body: Loader<(Recap, DuePage)>(
        load: () => (api.recap(), api.due()).wait,
        builder: (context, data, _) {
          final (r, due) = data;
          final today = TodayDigest(due.due);
          final ideas = [for (final i in today.ideas) if (!_declined.contains(i.entityId)) i];
          final (asks, slipping) = (
            [for (final i in today.reach) if (i.reason == 'followup') i],
            [for (final i in today.reach) if (i.reason != 'followup') i],
          );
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
              for (final i in ideas) Padding(
                padding: const EdgeInsets.only(top: 12),
                child: _Offer('An idea', i, Palette.yellow, actions: [
                  if (i.everyDays case final days?)
                    Pill('Yes, please', filled: true, tone: Palette.plain,
                        onPressed: () => act(context, () => api.setCadence(i.entityId, days),
                            done: "I'll nudge you")),
                  Pill('No thanks', tone: Palette.plain,
                      onPressed: () => setState(() => _declined.add(i.entityId))),
                ]),
              ),
              for (final i in asks) Padding(
                padding: const EdgeInsets.only(top: 12),
                child: _Offer('Follow up', i, Palette.coral,
                    actions: [TouchChips(i.entityId, i.entity)]),
              ),
              const SectionLabel('You got done'),
              Row(children: [
                _Count(r.done, 'ticked off', Palette.mint),
                const SizedBox(width: 10),
                _Count(r.catchUps, r.catchUps == 1 ? 'catch-up' : 'catch-ups', Palette.blue),
                const SizedBox(width: 10),
                _Count(r.missed, 'slipped by', Palette.yellow),
              ]),
              if (slipping.isNotEmpty) ...[
                const SectionLabel('Worth a word'),
                RowCard([
                  for (final i in slipping)
                    CardRow(
                      leading: Avatar(i.entity, size: 42),
                      title: i.title,
                      detail: i.detail,
                      onTap: () => _person(context, i.entityId, i.entity),
                    ),
                ]),
              ],
            ],
          );
        },
      ),
    );
  }
}

/// Something Pip noticed, and what can be done about it.
class _Offer extends StatelessWidget {
  const _Offer(this.label, this.item, this.tone, {required this.actions});

  final String label;
  final DueItem item;
  final Tone tone;
  final List<Widget> actions;

  @override
  Widget build(BuildContext context) => Bubble(
        tone: tone,
        padding: const EdgeInsets.all(16),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Text(label.toUpperCase(), style: Txt.label.copyWith(fontSize: 12, color: tone.ink)),
          const SizedBox(height: 6),
          Text(item.title, style: Txt.row),
          Text(item.detail, style: Txt.small.copyWith(color: tone.ink)),
          const SizedBox(height: 10),
          Wrap(spacing: 8, runSpacing: 8, children: actions),
        ]),
      );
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
