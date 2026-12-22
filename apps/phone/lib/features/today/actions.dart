import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/keys.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// "Called / Met / Messaged": one tap logs a touch (`POST
/// /entities/{id}/touch`), keyed by the tap so a double tap logs once. The
/// channels are the server's names; the labels are the app's.
class TouchChips extends StatelessWidget {
  const TouchChips(this.entityId, this.name, {super.key});

  final int entityId;
  final String name;

  static const channels = [
    ('call', 'Called', Icons.call_rounded),
    ('met', 'Met', Icons.coffee_rounded),
    ('message', 'Messaged', Icons.chat_bubble_rounded),
  ];

  @override
  Widget build(BuildContext context) => Wrap(spacing: 8, runSpacing: 8, children: [
        for (final (channel, label, icon) in channels)
          Pill(label, icon: icon, tone: Palette.mint, onPressed: () {
            final key = newActionKey();
            act(context,
                () => Services.of(context).api.touch(entityId, channel, key: key),
                done: '✓ logged — ${label.toLowerCase()} $name');
          }),
      ]);
}

/// A reminder's own actions, as on the push: done, an hour later,
/// tomorrow, and for a routine, stop repeating it.
class ReminderActions extends StatelessWidget {
  const ReminderActions(this.factId, {super.key, this.repeating = false});

  final int factId;
  final bool repeating;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Wrap(spacing: 8, runSpacing: 8, children: [
      Pill('Done', icon: Icons.check_rounded, filled: true, tone: Palette.mint,
          onPressed: () => act(context, () => api.resolveLoop(factId),
              done: repeating ? '✓ done for this time' : '✓ done')),
      Pill('In 1 hour', icon: Icons.snooze_rounded,
          onPressed: () => act(context, () => api.snoozeFact(factId, '1h'),
              done: "I'll remind you in an hour")),
      Pill('Tomorrow', onPressed: () => act(context, () => api.snoozeFact(factId, 'tomorrow'),
          done: "I'll remind you tomorrow")),
      if (repeating)
        Pill('Stop repeating', icon: Icons.stop_circle_outlined, tone: Palette.coral,
            onPressed: () => act(context, () => api.resolveLoop(factId, series: true),
                done: 'Stopped — it will not repeat')),
    ]);
  }
}

/// A keep-in-touch rhythm, chosen from the presets the bot offers.
class RhythmChips extends StatelessWidget {
  const RhythmChips(this.entityId, {super.key, this.current, this.allowOff = true});

  final int entityId;
  final int? current;
  final bool allowOff;

  static const presets = [(14, 'Every 2 weeks'), (30, 'Monthly'), (90, 'Every 3 months')];

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Wrap(spacing: 8, runSpacing: 8, children: [
      for (final (days, label) in presets)
        Pill(label,
            filled: current == days,
            onPressed: current == days
                ? null
                : () => act(context, () => api.setCadence(entityId, days),
                    done: "${label.toLowerCase()} it is — I'll nudge you")),
      if (allowOff && current != null)
        Pill('No rhythm', onPressed: () => act(context, () => api.setCadence(entityId, null),
            done: 'No more nudges')),
    ]);
  }
}
