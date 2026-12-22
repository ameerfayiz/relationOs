import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// Ask for notifications, saying what became of it. Shared by settings and
/// the offer on Today.
Future<void> turnPushesOn(BuildContext context) async {
  final pushes = Services.of(context).pushes;
  try {
    final on = await pushes.turnOn();
    if (context.mounted) {
      showDone(context, on ? "I'll tap you on the shoulder"
          : 'Android is not letting me — allow notifications for relationOs');
    }
  } on Object catch (e) {
    if (context.mounted) showError(context, e);
  }
}

/// What this phone does for its owner: speak up, and keep others out.
class PhoneSettings extends StatelessWidget {
  const PhoneSettings({super.key});

  Future<void> _pushes(BuildContext context, bool on) async {
    if (on) return turnPushesOn(context);
    try {
      await Services.of(context).pushes.turnOff();
    } on Object catch (e) {
      if (context.mounted) showError(context, e);
    }
  }

  Future<void> _lock(BuildContext context, bool on) async {
    final lock = Services.of(context).lock;
    if (on && !await lock.auth.available()) {
      if (context.mounted) {
        showDone(context, 'Set a screen lock on your phone first — I use the same one');
      }
      return;
    }
    await lock.set(on);
  }

  @override
  Widget build(BuildContext context) {
    final Services(:pushes, :lock) = Services.of(context);
    return ListenableBuilder(
      listenable: Listenable.merge([pushes, lock]),
      builder: (context, _) => Bubble(
        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 6),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          SwitchListTile(
            secondary: Icon(Icons.notifications_rounded, color: Palette.purple.ink),
            title: const Text('Notifications', style: Txt.strong),
            subtitle: const Text('Reminders, meetings and nudges. They come here first; '
                'the bot steps in when this phone is off.', style: Txt.small),
            value: pushes.on,
            onChanged: (on) => _pushes(context, on),
          ),
          if (pushes.late)
            Padding(
              padding: const EdgeInsets.fromLTRB(16, 0, 16, 10),
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                const Text('Android may hold a reminder back for some minutes to save power.',
                    style: Txt.small),
                const SizedBox(height: 8),
                Pill('Be on time', icon: Icons.alarm_on_rounded, tone: Palette.yellow,
                    onPressed: pushes.tray.askExact),
              ]),
            ),
          SwitchListTile(
            secondary: Icon(Icons.fingerprint_rounded, color: Palette.purple.ink),
            title: const Text('App lock', style: Txt.strong),
            subtitle: const Text("Your phone's own fingerprint or PIN opens relationOs.",
                style: Txt.small),
            value: lock.enabled,
            onChanged: (on) => _lock(context, on),
          ),
        ]),
      ),
    );
  }
}
