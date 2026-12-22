import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../you/settings_screen.dart';

/// Today for someone who has told Pip nothing yet: say something, or bring
/// people in. Shown while the graph is empty — the server's count decides,
/// so it goes away by itself and needs no "seen it" flag.
class Welcome extends StatelessWidget {
  const Welcome({super.key});

  static const _tries = [
    'Met Arjun today, his daughter got into med school',
    "Meera's birthday is 12 August",
    'Remind me to call the plumber tomorrow at 9',
  ];

  @override
  Widget build(BuildContext context) => Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Center(child: Pip(mood: Mood.happy, size: 112)),
          const SizedBox(height: 12),
          const Center(child: Text("Hi, I'm Pip.", style: Txt.title)),
          const Text('Tell me about the people in your life, in any words. I keep it tidy and '
              'bring it up when it matters.', style: Txt.body, textAlign: TextAlign.center),
          const SectionLabel('Try saying'),
          for (final t in _tries)
            Padding(
              padding: const EdgeInsets.only(bottom: 8),
              child: Pill(t, onPressed: () => Services.of(context).composer.start(t)),
            ),
          const SectionLabel('Or bring people in'),
          const ImportOptions(),
        ],
      );
}
