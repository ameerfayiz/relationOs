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

  @override
  Widget build(BuildContext context) {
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
          RowCard([for (final i in items) _row(context, i)]),
        ],
      ],
    );
  }

  Widget _row(BuildContext context, AgendaItem i) {
    final api = Services.of(context).api;
    final mine = i.entity == 'me';
    final missed = i.isLoop && i.done != true && i.recurrence != null
        && i.date.compareTo(agenda.today) < 0;
    return CardRow(
      leading: mine
          ? RoundIcon(i.isLoop ? Icons.check_rounded : Icons.event_rounded,
              i.isLoop ? Palette.purple : Palette.blue, size: 38)
          : Avatar(i.entity, size: 38),
      title: i.title,
      struck: i.done == true,
      detail: [?i.time, if (!mine) i.entity,
        if (i.recurrence != 'yearly') ?i.repeat].join(' · '),
      trailing: [
        if (i.done == true)
          Icon(Icons.check_circle_rounded, color: Palette.mint.ink, semanticLabel: 'done')
        else if (agenda.canTick(i))
          TickRing(onPressed: () => act(context, () => api.resolveLoop(i.factId),
              done: '✓ done'))
        else if (missed)
          Icon(Icons.close_rounded, color: Palette.coral.ink, semanticLabel: 'missed'),
      ],
    );
  }
}
