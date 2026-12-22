import 'package:material_ui/material_ui.dart';

import '../../ui/theme.dart';
import '../talk/conversation.dart';
import 'search_screen.dart';

/// Ask: the conversation, keyboard first. The server tells a question from
/// a note (invariant 9) — "what's Arjun's number?" is answered, "Arjun's
/// number changed" is saved — so Ask and Talk are one conversation.
class AskScreen extends StatelessWidget {
  const AskScreen({super.key});

  static const suggestions = [
    'My open to-dos',
    'What is coming up next week?',
    'Who did I meet lately?',
  ];

  @override
  Widget build(BuildContext context) => Column(children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(16, 12, 8, 0),
          child: Row(children: [
            const Expanded(child: Text('Ask', style: Txt.title)),
            TextButton.icon(
              icon: const Icon(Icons.format_quote_rounded),
              label: const Text('Your words'),
              onPressed: () => Navigator.of(context).push(
                  MaterialPageRoute<void>(builder: (_) => const SearchScreen())),
            ),
          ]),
        ),
        const Expanded(
          child: Conversation(
            suggestions: suggestions,
            hint: 'Ask me anything about your people…',
          ),
        ),
      ]);
}
