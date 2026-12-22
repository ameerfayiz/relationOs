import 'package:material_ui/material_ui.dart';

import '../core/auth/account.dart';
import '../features/dev/server_screen.dart';
import '../features/sign_in/sign_in_screen.dart';
import '../ui/pip.dart';
import '../ui/theme.dart';
import 'lock_gate.dart';
import 'services.dart';
import 'shell.dart';

/// The app: the theme, and the shell or sign-in by the account's state.
/// It sits under [Services], which every route finds.
class RelationApp extends StatelessWidget {
  const RelationApp({super.key});

  @override
  Widget build(BuildContext context) => MaterialApp(
        title: 'relationOs',
        debugShowCheckedModeBanner: false,
        theme: buildTheme(),
        builder: (context, child) => LockGate(child: child!),
        home: const _Gate(),
      );
}

class _Gate extends StatelessWidget {
  const _Gate();

  @override
  Widget build(BuildContext context) {
    final services = Services.of(context);
    return ListenableBuilder(
      listenable: services.account,
      builder: (context, _) => switch (services.account.state) {
        AccountState.starting => const Scaffold(body: Center(child: Pip(size: 96))),
        AccountState.signedOut => switch (services.account.dev) {
            null => const SignInScreen(),
            final dev => ServerScreen(dev: dev),
          },
        AccountState.signedIn => const Shell(),
      },
    );
  }
}
