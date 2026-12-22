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

  static const channels = {
    'call': ('Called', Icons.phone_outlined),
    'met': ('Met', Icons.coffee_outlined),
    'message': ('Messaged', Icons.chat_bubble_outline_rounded),
  };

  /// Log it, under a key made by this tap.
  static void log(BuildContext context, int entityId, String name, String channel) {
    final key = newActionKey();
    act(context, () => Services.of(context).api.touch(entityId, channel, key: key),
        done: '✓ logged — ${channels[channel]!.$1.toLowerCase()} $name');
  }

  @override
  Widget build(BuildContext context) => Wrap(spacing: 8, runSpacing: 8, children: [
        for (final MapEntry(key: channel, value: (label, icon)) in channels.entries)
          Pill(label, icon: icon, tone: Palette.mint,
              onPressed: () => log(context, entityId, name, channel)),
      ]);
}

/// The three on someone's own page, side by side, meeting them first of all.
class TouchTiles extends StatelessWidget {
  const TouchTiles(this.entityId, this.name, {super.key});

  final int entityId;
  final String name;

  static const _ink = {'call': Palette.mint, 'message': Palette.purple};

  @override
  Widget build(BuildContext context) => Row(children: [
        for (final (i, MapEntry(key: channel, value: (label, icon)))
            in TouchChips.channels.entries.indexed) ...[
          if (i > 0) const SizedBox(width: 8),
          Expanded(
            child: Bubble(
              tone: channel == 'met' ? Palette.met : null,
              padding: const EdgeInsets.symmetric(vertical: 12),
              onTap: () => TouchChips.log(context, entityId, name, channel),
              child: Column(children: [
                Icon(icon, size: 21, color: (_ink[channel] ?? Palette.met).ink),
                const SizedBox(height: 4),
                Text(label, maxLines: 1, overflow: TextOverflow.ellipsis,
                    style: Txt.row.copyWith(fontSize: 13,
                        color: (_ink[channel] ?? Palette.met).ink)),
              ]),
            ),
          ),
        ],
      ]);
}

/// The same tap where a row has room for an icon only.
class TouchButton extends StatelessWidget {
  const TouchButton(this.entityId, this.name, this.channel, {super.key,
      this.tone = Palette.plain});

  final int entityId;
  final String name;
  final String channel;
  final Tone tone;

  @override
  Widget build(BuildContext context) {
    final (label, icon) = TouchChips.channels[channel]!;
    return RoundButton(icon, tooltip: '$label $name', tone: tone,
        onPressed: () => TouchChips.log(context, entityId, name, channel));
  }
}

/// A reminder's own actions: done, an hour later, and then tomorrow — or for
/// a routine, whose next time comes by itself, stop repeating it.
class ReminderActions extends StatelessWidget {
  const ReminderActions(this.factId, {super.key, this.repeating = false});

  final int factId;
  final bool repeating;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    // One line, the quiet way out at its end; big letters wrap it.
    return SizedBox(
      width: double.infinity,
      child: Wrap(alignment: WrapAlignment.spaceBetween, runSpacing: 8, children: [
        Wrap(spacing: 8, runSpacing: 8, children: [
          Pill('Done', tone: Palette.mint, onPressed: () => act(context,
              () => api.resolveLoop(factId),
              done: repeating ? '✓ done for this time' : '✓ done')),
          Pill('In 1 hour', tone: Palette.plain, onPressed: () => act(context,
              () => api.snoozeFact(factId, '1h'), done: "I'll remind you in an hour")),
        ]),
        if (repeating)
          QuietButton('Stop repeating', onPressed: () => act(context,
              () => api.resolveLoop(factId, series: true),
              done: 'Stopped — it will not repeat'))
        else
          QuietButton('Tomorrow', onPressed: () => act(context,
              () => api.snoozeFact(factId, 'tomorrow'), done: "I'll remind you tomorrow")),
      ]),
    );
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
