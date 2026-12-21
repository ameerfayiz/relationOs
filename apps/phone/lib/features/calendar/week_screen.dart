import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// The week (`GET /agenda`): a header per day with the server's label and
/// distance, each occurrence under it. ◀ / ▶ follow the answer's own
/// `prev`/`next` — the app never adds days (invariant 11).
class WeekScreen extends StatefulWidget {
  const WeekScreen({super.key});

  @override
  State<WeekScreen> createState() => _WeekScreenState();
}

class _WeekScreenState extends State<WeekScreen> {
  /// A start the server named, or null = the server's today.
  String? _start;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Scaffold(
      appBar: AppBar(title: const Text('Your week')),
      body: Loader<Agenda>(
        key: ValueKey(_start),
        load: () => api.agenda(start: _start),
        builder: (context, agenda, _) => _Week(
          agenda,
          onGo: (start) => setState(() => _start = start),
        ),
      ),
    );
  }
}

class _Week extends StatelessWidget {
  const _Week(this.agenda, {required this.onGo});

  final Agenda agenda;
  final void Function(String? start) onGo;

  /// Done applies to a one-shot to-do, or to a routine on the server's
  /// today — the route settles the occurrence nearest today.
  bool _canTick(AgendaItem i) =>
      i.isLoop && i.done == false && (i.recurrence == null || i.date == agenda.today);

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    final days = <String, List<AgendaItem>>{};
    for (final i in agenda.items) {
      days.putIfAbsent(i.date, () => []).add(i);
    }
    final onToday = agenda.start == agenda.today;
    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
      children: [
        Text(agenda.label, style: Txt.heading),
        const SizedBox(height: 8),
        Wrap(spacing: 8, children: [
          Pill('Earlier', icon: Icons.chevron_left_rounded, onPressed: () => onGo(agenda.prev)),
          if (!onToday) Pill('Today', onPressed: () => onGo(null)),
          Pill('Later', icon: Icons.chevron_right_rounded, onPressed: () => onGo(agenda.next)),
        ]),
        if (days.isEmpty)
          const EmptyState(mood: Mood.happy, title: 'A clear week',
              body: 'Plans, birthdays and routines you tell me show up here.'),
        for (final MapEntry(key: _, value: items) in days.entries) ...[
          SectionLabel('${items.first.label} · ${items.first.when}'),
          for (final i in items)
            Padding(
              padding: const EdgeInsets.only(bottom: 8),
              child: Bubble(
                padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                child: Row(children: [
                  SizedBox(
                    width: 52,
                    child: Text(i.time ?? '', style: Txt.small),
                  ),
                  Expanded(
                    child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                      Text(i.text, style: Txt.strong.copyWith(
                          decoration: i.done == true ? TextDecoration.lineThrough : null)),
                      Text([if (i.entity != 'me') i.entity, ?i.repeat].join(' · '),
                          style: Txt.small),
                    ]),
                  ),
                  if (i.done == true)
                    Icon(Icons.check_circle_rounded, color: Palette.mint.ink)
                  else if (_canTick(i))
                    IconButton(
                      tooltip: 'Done',
                      icon: Icon(Icons.check_circle_outline_rounded, color: Palette.mint.ink),
                      onPressed: () => act(context, () => api.resolveLoop(i.factId),
                          done: '✓ done'),
                    )
                  else if (i.isLoop && i.recurrence != null && i.date.compareTo(agenda.today) < 0)
                    Icon(Icons.close_rounded, color: Palette.coral.ink, semanticLabel: 'missed'),
                ]),
              ),
            ),
        ],
      ],
    );
  }
}
