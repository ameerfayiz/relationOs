import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../core/lock/app_lock.dart';
import '../ui/pip.dart';
import '../ui/theme.dart';
import '../ui/widgets.dart';
import 'services.dart';

/// In front of every screen while the app is locked. The screens stay as
/// they were underneath, unseen and untouchable, so opening the lock is
/// coming back to them.
class LockGate extends StatefulWidget {
  const LockGate({super.key, required this.child});

  final Widget child;

  @override
  State<LockGate> createState() => _LockGateState();
}

class _LockGateState extends State<LockGate> with WidgetsBindingObserver {
  AppLock? _lock;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    _lock = Services.of(context).lock;
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    switch (state) {
      case AppLifecycleState.hidden || AppLifecycleState.paused:
        _lock?.left();
      case AppLifecycleState.resumed:
        _lock?.returned();
      case AppLifecycleState.inactive || AppLifecycleState.detached:
        break;
    }
  }

  @override
  Widget build(BuildContext context) => ListenableBuilder(
        listenable: _lock!,
        builder: (context, _) {
          final locked = _lock!.locked;
          return Stack(fit: StackFit.expand, children: [
            ExcludeFocus(
              excluding: locked,
              child: ExcludeSemantics(
                excluding: locked,
                child: Offstage(offstage: locked, child: widget.child),
              ),
            ),
            if (locked) const _Locked(),
          ]);
        },
      );
}

class _Locked extends StatefulWidget {
  const _Locked();

  @override
  State<_Locked> createState() => _LockedState();
}

class _LockedState extends State<_Locked> {
  @override
  void initState() {
    super.initState();
    // Asked at once: a finger is usually already there.
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted && WidgetsBinding.instance.lifecycleState != AppLifecycleState.paused) {
        unawaited(Services.of(context).lock.unlock());
      }
    });
  }

  @override
  Widget build(BuildContext context) {
    final Services(:lock, :account) = Services.of(context);
    return Scaffold(
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(children: [
            const Spacer(),
            const Pip(mood: Mood.happy, size: 112),
            const SizedBox(height: 16),
            const Text('Welcome back', style: Txt.title),
            const SizedBox(height: 6),
            const Text('I kept everything safe while you were away.',
                style: Txt.small, textAlign: TextAlign.center),
            const SizedBox(height: 24),
            Pill('Open', icon: Icons.fingerprint_rounded, filled: true, onPressed: lock.unlock),
            const Spacer(),
            // The way out when the phone's own lock was removed.
            TextButton(
              onPressed: () async {
                await account.signOut();
                await lock.forget();
              },
              child: const Text('Sign out instead', style: Txt.small),
            ),
          ]),
        ),
      ),
    );
  }
}
