import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../features/chat/chat_screen.dart';
import '../features/people/people_screen.dart';
import '../features/people/person_screen.dart';
import '../features/talk/composer.dart';
import '../features/talk/conversation.dart';
import '../features/today/today_screen.dart';
import '../features/you/you_screen.dart';
import '../push/pushes.dart';
import '../ui/theme.dart';
import 'services.dart';

/// The four tabs and Pip's talk button in the middle: it opens Chat and
/// listens, from any tab. Coming back to the
/// app sends what the outbox holds and refreshes every screen (the bot may
/// have written meanwhile).
class Shell extends StatefulWidget {
  const Shell({super.key});

  @override
  State<Shell> createState() => _ShellState();
}

class _ShellState extends State<Shell> with WidgetsBindingObserver {
  int _tab = 0;
  Composer? _composer;
  Pushes? _pushes;

  static const _chat = 2, _you = 3;
  final _conversation = GlobalKey<ConversationState>();
  late final _tabs = [TodayScreen(onYou: () => setState(() => _tab = _you)),
    const PeopleScreen(),
    ChatScreen(conversation: _conversation), const YouScreen()];

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final Services(:composer, :pushes) = Services.of(context);
    if (!identical(composer, _composer)) {
      _composer?.removeListener(_compose);
      _composer = composer..addListener(_compose);
    }
    if (!identical(pushes, _pushes)) {
      _pushes?.removeListener(_openPush);
      _pushes = pushes..addListener(_openPush);
      // Opened by the notification itself: it is waiting already.
      WidgetsBinding.instance.addPostFrameCallback((_) => _openPush());
    }
  }

  @override
  void dispose() {
    _composer?.removeListener(_compose);
    _pushes?.removeListener(_openPush);
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state != AppLifecycleState.resumed) return;
    final services = Services.of(context);
    unawaited(services.outbox.drain());
    unawaited(services.pushes.refreshRights());
    services.changes.bump();
  }

  /// A screen asked for a sentence to be finished: back to Chat, with it.
  void _compose() {
    final words = _composer?.take();
    if (words == null) return;
    Navigator.of(context).popUntil((route) => route.isFirst);
    setState(() => _tab = _chat);
    _conversation.currentState!.compose(words);
  }

  /// A notification opened the app: the person it was about, or Today.
  void _openPush() {
    if (!mounted) return;
    final note = _pushes?.takeOpened();
    if (note == null) return;
    final navigator = Navigator.of(context)..popUntil((route) => route.isFirst);
    setState(() => _tab = 0);
    if ((note.entityId, note.entity) case (final id?, final name?)) {
      unawaited(navigator.push(MaterialPageRoute<void>(
          builder: (_) => PersonScreen(id, name))));
    }
  }

  void _talk() {
    setState(() => _tab = _chat);
    unawaited(_conversation.currentState!.talk());     // IndexedStack keeps every tab alive
  }

  @override
  Widget build(BuildContext context) {
    Widget item(int index, IconData icon, String label) => Expanded(
          child: InkResponse(
            onTap: () => setState(() => _tab = index),
            child: Semantics(
              selected: _tab == index,
              button: true,
              label: label,
              child: Column(mainAxisSize: MainAxisSize.min, children: [
                Icon(icon, color: _tab == index ? Palette.purple.ink : Palette.muted),
                Text(label, maxLines: 1, softWrap: false, style: Txt.small.copyWith(
                    fontSize: 12,
                    color: _tab == index ? Palette.purple.ink : Palette.muted)),
              ]),
            ),
          ),
        );
    return Scaffold(
      body: SafeArea(bottom: false, child: IndexedStack(index: _tab, children: _tabs)),
      // A bar of a fixed height: like Material's own, its labels stop growing.
      bottomNavigationBar: MediaQuery.withClampedTextScaling(maxScaleFactor: 1.3,
          child: SafeArea(
        child: Container(
          height: 76,
          decoration: const BoxDecoration(
              color: Palette.surface, border: Border(top: BorderSide(color: Palette.ring))),
          child: Row(children: [
            item(0, Icons.wb_sunny_outlined, 'Today'),
            item(1, Icons.people_outline_rounded, 'People'),
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 8),
              // Standing out of the bar, on a ring of the page's own colour.
              child: Transform.translate(offset: const Offset(0, -10), child: Container(
                width: 76,
                height: 76,
                padding: const EdgeInsets.all(6),
                decoration: const BoxDecoration(
                    color: Palette.background, shape: BoxShape.circle),
                child: FloatingActionButton(
                  heroTag: 'talk',
                  tooltip: 'Talk to Pip',
                  elevation: 2,
                  backgroundColor: Palette.accent,
                  foregroundColor: Palette.ink,
                  shape: const CircleBorder(),
                  onPressed: _talk,
                  child: const Icon(Icons.mic_none_rounded, size: 30),
                ),
              )),
            ),
            item(_chat, Icons.chat_bubble_outline_rounded, 'Chat'),
            item(_you, Icons.person_outline_rounded, 'You'),
          ]),
        ),
      )),
    );
  }
}
