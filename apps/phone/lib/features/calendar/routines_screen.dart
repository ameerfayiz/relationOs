import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// Each repeating to-do, day by day (`GET /routines`): done only where the
/// user tapped, missed where they did not, the next one by the server's
/// own label.
class RoutinesScreen extends StatelessWidget {
  const RoutinesScreen({super.key});

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Scaffold(
      appBar: AppBar(title: const Text('Your routines')),
      body: Loader<RoutinePage>(
        load: api.routines,
        builder: (context, page, _) {
          if (page.routines.isEmpty) {
            return ListView(children: const [
              EmptyState(title: 'No routines yet',
                  body: 'Try “remind me to take my meds every day at 9”.'),
            ]);
          }
          final days = page.routines.first.days;
          return ListView(
            padding: const EdgeInsets.fromLTRB(16, 0, 16, 48),
            children: [
              if (days.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.fromLTRB(4, 0, 4, 12),
                  child: Text('The last ${days.length} days · '
                      '${days.first.label} – ${days.last.label}', style: Txt.small),
                ),
              for (final r in page.routines)
                Padding(
                  padding: const EdgeInsets.only(bottom: 12),
                  child: _RoutineCard(r),
                ),
              const Notice(
                tone: Palette.mint,
                leading: Pip(mood: Mood.happy, size: 36, color: Palette.mintPip),
                title: 'Only your taps count here',
                detail: 'I never mark something done for you.',
              ),
            ],
          );
        },
      ),
    );
  }
}

/// A routine and its last days. One that was not due in them (the rent) is
/// one line: when it was last, and next.
class _RoutineCard extends StatelessWidget {
  const _RoutineCard(this.routine);

  final Routine routine;

  @override
  Widget build(BuildContext context) {
    final r = routine;
    final api = Services.of(context).api;
    final around = [
      if (r.last case final last?) '${last.done ? 'done' : 'last due'} ${last.label}',
      if (r.next case final next?) 'next ${next.label}',
    ].join(' · ');
    final quiet = r.days.every((d) => d.state == null);
    return Bubble(
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 14),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(children: [
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(r.title, style: Txt.row),
              Text([?r.repeat, ?r.time].join(' · '), style: Txt.sub),
            ]),
          ),
          if (r.due > 0) Tag('${r.done} of ${r.due}', Palette.mint),
        ]),
        if (!quiet) ...[
          const SizedBox(height: 10),
          Row(children: [for (final d in r.days) Expanded(child: _Cell(d))]),
        ],
        if (quiet && around.isNotEmpty) ...[
          const SizedBox(height: 6),
          Text(around, style: Txt.sub.copyWith(
              color: Palette.mint.ink, fontWeight: FontWeight.w900)),
        ],
        if (r.openToday) ...[
          const SizedBox(height: 10),
          Pill('Done for today', tone: Palette.mint,
              onPressed: () => act(context, () => api.resolveLoop(r.factId),
                  done: '✓ done for today')),
        ] else if (r.next case final next? when !quiet) ...[
          const SizedBox(height: 8),
          Text('next ${next.label} · ${next.when}', style: Txt.sub),
        ],
      ]),
    );
  }
}

/// A day of the strip: its weekday over what happened on it.
class _Cell extends StatelessWidget {
  const _Cell(this.day);

  final RoutineDay day;

  @override
  Widget build(BuildContext context) {
    final (icon, color, fill, said) = switch (day.state) {
      'done' => (Icons.check_rounded, Palette.pipFace, Palette.mintPip, 'done'),
      'moved' => (Icons.redo_rounded, Palette.blue.ink, Palette.blue.wash, 'moved'),
      'missed' => (Icons.close_rounded, Palette.coral.ink, Palette.coral.wash, 'missed'),
      'open' => (Icons.circle, Palette.purple.ink, Palette.surface, 'open today'),
      _ => (null, Palette.muted, Palette.chip, 'nothing due'),
    };
    final open = day.state == 'open';
    return Tooltip(
      message: '${day.label}: $said',
      excludeFromSemantics: true,       // the cell says it itself
      child: Semantics(
        container: true,
        label: '${day.label}: $said',
        excludeSemantics: true,
        child: Column(children: [
          Text(day.label.characters.first,
              style: Txt.sub.copyWith(fontSize: 11, fontWeight: FontWeight.w900)),
          const SizedBox(height: 4),
          Container(
            width: 30,
            height: 30,
            decoration: BoxDecoration(color: fill, shape: BoxShape.circle,
                border: open ? Border.all(color: color, width: 2.5) : null),
            child: icon == null ? null : Icon(icon, size: open ? 7 : 17, color: color),
          ),
        ]),
      ),
    );
  }
}
