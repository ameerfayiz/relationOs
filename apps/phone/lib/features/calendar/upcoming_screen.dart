import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../people/person_screen.dart';
import 'week_screen.dart';

/// The month ahead (`GET /agenda`, its longest span): a strip of its first
/// seven days with what is on them (a day tapped shows that day alone), the
/// birthdays and yearly days of the month with what you gave last, and what
/// else is happening in people's lives after that week.
class UpcomingScreen extends StatefulWidget {
  const UpcomingScreen({super.key});

  @override
  State<UpcomingScreen> createState() => _UpcomingScreenState();
}

class _UpcomingScreenState extends State<UpcomingScreen> {
  /// A start the server named, or null = its today.
  String? _start;

  /// The day tapped on the strip, or null = the whole week.
  String? _day;

  void _go(String start) => setState(() {
        _start = start;
        _day = null;
      });

  /// The week's things: all of them on a tapped day; on the whole week a
  /// routine is named once, not once a day.
  List<AgendaItem> _shown(Agenda agenda) {
    final week = {for (final d in agenda.strip) d.date};
    final seen = <int>{};
    return [
      for (final i in agenda.items)
        if (_day == null ? week.contains(i.date) && seen.add(i.factId) : i.date == _day) i,
    ];
  }

  String _title(Agenda agenda, int things) {
    if (_day case final day?) {
      if (day == agenda.today) return 'Today';
      final d = agenda.strip.firstWhere((d) => d.date == day);
      return '${d.dow} ${d.num}';
    }
    final StripDay(dow: from, num: first) = agenda.strip.first;
    final StripDay(dow: to, num: last) = agenda.strip.last;
    final week = agenda.start == agenda.today ? 'This week' : '$from $first – $to $last';
    return '$week · $things ${things == 1 ? 'thing' : 'things'}';
  }

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Scaffold(
      appBar: AppBar(title: const Text('Coming up'), actions: [
        Padding(
          padding: const EdgeInsets.only(right: 16),
          child: Pill('Week', onPressed: () => Navigator.of(context)
              .push(MaterialPageRoute<void>(builder: (_) => const WeekScreen()))),
        ),
      ]),
      body: Loader<Agenda>(
        key: ValueKey(_start),
        load: () => api.agenda(start: _start, days: 31),
        builder: (context, agenda, _) {
          final strip = agenda.strip;
          final shown = _shown(agenda);
          final week = {for (final d in strip) d.date};
          final life = agenda.items.where((i) => !i.isLoop);
          final yearly = life.where((i) => i.recurrence == 'yearly').toList();
          final later = life.where((i) =>
              i.recurrence != 'yearly' && !week.contains(i.date)).toList();
          return ListView(
            physics: const AlwaysScrollableScrollPhysics(),
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
            children: [
              if (strip.isEmpty) Text(agenda.label, style: Txt.strong)
              else ...[
                _Strip(strip, today: agenda.today, picked: _day,
                    busy: {for (final i in agenda.items) i.date},
                    onPick: (day) => setState(() => _day = day == _day ? null : day)),
                SectionLabel(_title(agenda, shown.length)),
                if (shown.isEmpty)
                  Text(_day == null ? 'Nothing this week.' : 'Nothing on this day.',
                      style: Txt.small)
                else
                  RowCard([for (final i in shown) _Thing(i, day: _day == null)]),
              ],
              if (agenda.items.isEmpty)
                const EmptyState(title: 'Nothing coming up',
                    body: 'Tell me a birthday, a trip, a surgery date…'),
              if (yearly.isNotEmpty) ...[
                const SectionLabel('Birthdays & yearly days'),
                RowCard([for (final i in yearly) _Yearly(i)]),
              ],
              if (later.isNotEmpty) ...[
                const SectionLabel('In their lives'),
                RowCard([for (final i in later) _Thing(i, day: true)]),
              ],
              const SizedBox(height: 16),
              Wrap(alignment: WrapAlignment.spaceBetween, children: [
                Pill('Earlier', icon: Icons.chevron_left_rounded,
                    onPressed: () => _go(agenda.prev)),
                Pill('Later', icon: Icons.chevron_right_rounded,
                    onPressed: () => _go(agenda.next)),
              ]),
            ],
          );
        },
      ),
    );
  }
}

/// Seven days side by side: a dot where something is, today washed, the
/// tapped one dark.
class _Strip extends StatelessWidget {
  const _Strip(this.days, {required this.today, required this.picked, required this.busy,
      required this.onPick});

  final List<StripDay> days;
  final String today;
  final String? picked;
  final Set<String> busy;
  final void Function(String date) onPick;

  @override
  Widget build(BuildContext context) => Row(children: [
        for (final (i, d) in days.indexed) ...[
          if (i > 0) const SizedBox(width: 5),
          Expanded(child: _cell(d)),
        ],
      ]);

  Widget _cell(StripDay d) {
    final on = d.date == picked;
    final Tone(:ink, :wash) = on ? const Tone(Colors.white, Palette.ink)
        : d.date == today ? Palette.coral : const Tone(Palette.ink, Palette.surface);
    final has = busy.contains(d.date);
    return Semantics(
      button: true,
      selected: on,
      label: '${d.dow} ${d.num}${d.date == today ? ', today' : ''}'
          '${has ? '' : ', nothing on'}',
      excludeSemantics: true,
      child: Material(
        color: wash,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(16),
          side: wash == Palette.surface ? const BorderSide(color: Palette.ring)
              : BorderSide.none,
        ),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: () => onPick(d.date),
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 8),
            child: Column(children: [
              FittedBox(child: Text(d.dow,
                  style: Txt.row.copyWith(fontSize: 11, color: ink.withValues(alpha: .8)))),
              FittedBox(child: Text(d.num, style: Txt.row.copyWith(fontSize: 17, color: ink))),
              const SizedBox(height: 2),
              CircleAvatar(radius: 3, backgroundColor: !has ? Colors.transparent
                  : on ? Colors.white : Palette.purple.ink),
            ]),
          ),
        ),
      ),
    );
  }
}

void _open(BuildContext context, AgendaItem i) => Navigator.of(context)
    .push(MaterialPageRoute<void>(builder: (_) => PersonScreen(i.entityId, i.entity)));

/// One thing on a day: whose it is, what, and when.
class _Thing extends StatelessWidget {
  const _Thing(this.item, {required this.day});

  final AgendaItem item;

  /// Name the day too, where the rows are not all of one.
  final bool day;

  @override
  Widget build(BuildContext context) {
    final i = item;
    final mine = i.entity == 'me';
    return CardRow(
      leading: mine
          ? RoundIcon(i.isLoop ? Icons.check_rounded : Icons.event_rounded,
              i.isLoop ? Palette.purple : Palette.blue, size: 38)
          : Avatar(i.entity, size: 38),
      title: i.title,
      detail: [if (!mine) i.entity, if (i.recurrence != 'yearly') ?i.repeat, ?i.turns, ?i.gift, ?i.hint].join(' · '),
      onTap: mine ? null : () => _open(context, i),
      trailing: [
        // Narrow enough to leave the words their room at any text size.
        ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 92),
          child: Text([if (day) i.label, ?i.time].join('\n'), textAlign: TextAlign.end,
              style: Txt.sub.copyWith(color: Palette.purple.ink, fontWeight: FontWeight.w900)),
        ),
      ],
    );
  }
}

/// A birthday or another yearly day: when it is, what you gave last, and
/// how far off.
class _Yearly extends StatelessWidget {
  const _Yearly(this.item);

  final AgendaItem item;

  @override
  Widget build(BuildContext context) {
    final i = item;
    final mine = i.entity == 'me';
    return CardRow(
      leading: mine ? const RoundIcon(Icons.cake_outlined, Palette.yellow, size: 40)
          : Avatar(i.entity, size: 40),
      title: mine ? i.title : i.entity,
      detail: [if (!mine) i.text, i.label, ?i.turns, ?i.gift, ?i.hint].join(' · '),
      onTap: mine ? null : () => _open(context, i),
      trailing: [Tag(i.when, Palette.coral)],
    );
  }
}
