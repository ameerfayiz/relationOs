import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/auth/id_token.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// "Hi, I'm Pip!": who Pip is, the three promises, and sign-in.
class SignInScreen extends StatefulWidget {
  const SignInScreen({super.key});

  @override
  State<SignInScreen> createState() => _SignInScreenState();
}

class _SignInScreenState extends State<SignInScreen> {
  bool _busy = false;

  Future<void> _signIn() async {
    setState(() => _busy = true);
    try {
      await Services.of(context).account.signIn();
    } on SignInCancelled {
      // the user closed the picker: nothing to say
    } on Object catch (e) {
      if (mounted) showError(context, e);
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        body: SafeArea(
          child: ListView(
            padding: const EdgeInsets.fromLTRB(28, 48, 28, 28),
            children: [
              Center(child: Pip(mood: _busy ? Mood.think : Mood.happy, size: 140)),
              const SizedBox(height: 20),
              const Text("Hi, I'm Pip!", style: Txt.title, textAlign: TextAlign.center),
              const SizedBox(height: 10),
              const Text(
                  "Tell me about the people in your life, like you'd tell a friend. "
                  "I'll remember, remind you, and ask whenever I'm not sure.",
                  style: Txt.body, textAlign: TextAlign.center),
              const SizedBox(height: 24),
              for (final (icon, text) in const [
                (Icons.help_outline_rounded, 'I never guess who you mean'),
                (Icons.history_rounded, 'I never erase your history'),
                (Icons.lock_outline_rounded, 'Your memories stay on your own server'),
              ])
                Padding(
                  padding: const EdgeInsets.only(bottom: 10),
                  child: Bubble(
                    padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                    child: Row(children: [
                      Icon(icon, color: Palette.purple.ink),
                      const SizedBox(width: 12),
                      Expanded(child: Text(text, style: Txt.strong)),
                    ]),
                  ),
                ),
              const SizedBox(height: 18),
              Center(
                child: Pill(_busy ? 'Signing in…' : 'Sign in with Google',
                    icon: Icons.login_rounded, filled: true,
                    onPressed: _busy ? null : _signIn),
              ),
            ],
          ),
        ),
      );
}
