import 'package:material_ui/material_ui.dart';

import '../../ui/theme.dart';
import '../talk/conversation.dart';
import 'search_screen.dart';

/// Chat: the one place to tell Pip something or ask it, typed or spoken.
/// The server tells a question from a note (invariant 9) — "what's Arjun's
/// number?" is answered, "Arjun's number changed" is saved — so the user
/// never picks which it is.
class ChatScreen extends StatelessWidget {
  const ChatScreen({super.key, this.conversation});

  /// How the shell's mic reaches the conversation.
  final GlobalKey<ConversationState>? conversation;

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
            const Expanded(child: Text('Chat', style: Txt.title)),
            TextButton.icon(
              icon: const Icon(Icons.format_quote_rounded),
              label: const Text('Your words'),
              onPressed: () => Navigator.of(context).push(
                  MaterialPageRoute<void>(builder: (_) => const SearchScreen())),
            ),
          ]),
        ),
        Expanded(
          child: Conversation(
            key: conversation,
            suggestions: suggestions,
          ),
        ),
      ]);
}
