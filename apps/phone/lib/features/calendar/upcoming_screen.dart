import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../people/person_screen.dart';
import 'week_screen.dart';

/// The month ahead (`GET /agenda`, its longest span): birthdays and other
/// yearly days first, then what is happening in people's lives. To-dos and
/// routines have their own screens.
class UpcomingScreen extends StatefulWidget {
  const UpcomingScreen({super.key});

  @override
  State<UpcomingScreen> createState() => _UpcomingScreenState();
}

class _UpcomingScreenState extends State<UpcomingScreen> {
  /// A start the server named, or null = its today.
  String? _start;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Scaffold(
      appBar: AppBar(title: const Text('Coming up'), actions: [
        Padding(
          padding: const EdgeInsets.only(right: 16),
          child: Pill('See the week', onPressed: () => Navigator.of(context)
              .push(MaterialPageRoute<void>(builder: (_) => const WeekScreen()))),
        ),
      ]),
      body: Loader<Agenda>(
        key: ValueKey(_start),
        load: () => api.agenda(start: _start, days: 31),
        builder: (context, agenda, _) {
          final life = agenda.items.where((i) => !i.isLoop).toList();
          final yearly = life.where((i) => i.recurrence == 'yearly').toList();
          final dates = life.where((i) => i.recurrence != 'yearly').toList();
          return ListView(
            physics: const AlwaysScrollableScrollPhysics(),
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
            children: [
              Text(agenda.label, style: Txt.strong),
              if (life.isEmpty)
                const EmptyState(title: 'Nothing coming up',
                    body: 'Tell me a birthday, a trip, a surgery date…'),
              if (yearly.isNotEmpty) ...[
                const SectionLabel('Birthdays & yearly days'),
                for (final i in yearly) _Day(i, Palette.yellow),
              ],
              if (dates.isNotEmpty) ...[
                const SectionLabel('In their lives'),
                for (final i in dates) _Day(i, null),
              ],
              const SizedBox(height: 12),
              Row(mainAxisAlignment: MainAxisAlignment.spaceBetween, children: [
                Pill('Earlier', icon: Icons.chevron_left_rounded,
                    onPressed: () => setState(() => _start = agenda.prev)),
                Pill('Later', icon: Icons.chevron_right_rounded,
                    onPressed: () => setState(() => _start = agenda.next)),
              ]),
            ],
          );
        },
      ),
    );
  }
}

class _Day extends StatelessWidget {
  const _Day(this.item, this.tone);

  final AgendaItem item;
  final Tone? tone;

  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.only(bottom: 8),
        child: Bubble(
          tone: tone,
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
          onTap: item.entity == 'me' ? null : () => Navigator.of(context).push(
              MaterialPageRoute<void>(builder: (_) => PersonScreen(item.entityId, item.entity))),
          child: Row(children: [
            Expanded(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(item.entity == 'me' ? 'You' : item.entity, style: Txt.strong),
                Text(item.text, style: Txt.body),
              ]),
            ),
            Column(crossAxisAlignment: CrossAxisAlignment.end, children: [
              Text([item.label, ?item.time].join(' · '), style: Txt.strong),
              Text(item.when, style: Txt.small),
            ]),
          ]),
        ),
      );
}
