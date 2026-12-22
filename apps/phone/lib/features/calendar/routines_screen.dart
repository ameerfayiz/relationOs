import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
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
          return ListView(
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
            children: [
              for (final r in page.routines)
                Padding(
                  padding: const EdgeInsets.only(bottom: 12),
                  child: _RoutineCard(r),
                ),
            ],
          );
        },
      ),
    );
  }
}

class _RoutineCard extends StatelessWidget {
  const _RoutineCard(this.routine);

  final Routine routine;

  static (IconData, Color, String) _cell(String? state) => switch (state) {
        'done' => (Icons.check_circle_rounded, Palette.mint.ink, 'done'),
        'moved' => (Icons.redo_rounded, Palette.blue.ink, 'moved'),
        'missed' => (Icons.cancel_rounded, Palette.coral.ink, 'missed'),
        'open' => (Icons.radio_button_unchecked_rounded, Palette.purple.ink, 'open today'),
        _ => (Icons.remove_rounded, Palette.line, 'nothing due'),
      };

  @override
  Widget build(BuildContext context) {
    final r = routine;
    final api = Services.of(context).api;
    return Bubble(
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(children: [
          Expanded(child: Text(r.text, style: Txt.heading)),
          if (r.due > 0) Text('${r.done} of ${r.due}', style: Txt.strong),
        ]),
        Text([?r.repeat, ?r.time].join(' · '), style: Txt.small),
        const SizedBox(height: 10),
        Row(mainAxisAlignment: MainAxisAlignment.spaceBetween, children: [
          for (final d in r.days)
            Tooltip(
              message: '${d.label}: ${_cell(d.state).$3}',
              child: Icon(_cell(d.state).$1, color: _cell(d.state).$2, size: 28,
                  semanticLabel: '${d.label}: ${_cell(d.state).$3}'),
            ),
        ]),
        const SizedBox(height: 10),
        Row(children: [
          if (r.next case final next?)
            Expanded(child: Text('next ${next.label} · ${next.when}', style: Txt.small))
          else
            const Spacer(),
          if (r.openToday)
            Pill('Done today', icon: Icons.check_rounded, filled: true, tone: Palette.mint,
                onPressed: () => act(context, () => api.resolveLoop(r.factId),
                    done: '✓ done for today')),
        ]),
      ]),
    );
  }
}

