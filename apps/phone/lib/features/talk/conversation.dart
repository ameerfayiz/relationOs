import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/keys.dart';
import '../../core/outbox/outbox.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'dictation.dart';
import 'results.dart';

/// One thing said and what came of it.
class _Exchange {
  _Exchange(this.said);

  final String said;
  Delivery? outcome;
}

/// Talking to Pip, typed or spoken. Everything said goes through the
/// outbox — one path, whether the network is there or not — and the server
/// decides what it was (note, correction, question, small talk), so telling
/// and asking are one conversation. [ConversationState.talk] is the shell's
/// mic: what it hears lands in the box, to be read before it is sent.
class Conversation extends StatefulWidget {
  const Conversation({super.key, this.suggestions = const [],
      this.hint = 'Tell me something, or ask…'});

  final List<String> suggestions;
  final String hint;

  @override
  State<Conversation> createState() => ConversationState();
}

class ConversationState extends State<Conversation> {
  final _text = TextEditingController();
  final _focus = FocusNode();
  final _scroll = ScrollController();
  final List<_Exchange> _log = [];
  bool _listening = false;
  bool _sending = false;

  @override
  void dispose() {
    _text.dispose();
    _focus.dispose();
    _scroll.dispose();
    super.dispose();
  }

  Future<void> _sendText([String? preset]) async {
    final text = (preset ?? _text.text).trim();
    if (text.isEmpty || _sending) return;
    _text.clear();
    await _submit(_Exchange(text), Capture(text, key: newActionKey()));
  }

  /// Hear the user out with the phone's own speech recognizer. The words
  /// join whatever is in the box already, so a long thought can be said in
  /// several takes and a misheard name fixed before anything is saved.
  Future<void> talk() async {
    if (_listening) return;
    setState(() => _listening = true);
    try {
      final heard = await Services.of(context).dictation.listen();
      if (mounted && heard != null) _fill('${_text.text.trimRight()} $heard'.trimLeft());
    } on DictationUnavailable {
      if (!mounted) return;
      showDone(context, 'This phone has no speech recognizer. Type it instead.');
      // The tab may only now be coming on screen, and until it is drawn its
      // box cannot take the focus.
      WidgetsBinding.instance.addPostFrameCallback((_) => _focus.requestFocus());
    } finally {
      if (mounted) setState(() => _listening = false);
    }
  }

  Future<void> _submit(_Exchange exchange, Capture capture) async {
    setState(() {
      _sending = true;
      _log.add(exchange);
    });
    _toEnd();
    final outcome = await Services.of(context).outbox.submit(capture);
    if (!mounted) return;
    setState(() {
      exchange.outcome = outcome;
      _sending = false;
    });
    _toEnd();
  }

  void _toEnd() => WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_scroll.hasClients) {
          unawaited(_scroll.animateTo(_scroll.position.maxScrollExtent,
              duration: const Duration(milliseconds: 250), curve: Curves.easeOut));
        }
      });

  void _fill(String text) => _text.value = TextEditingValue(
      text: text, selection: TextSelection.collapsed(offset: text.length));

  /// Start a sentence for the user to finish. What they were already typing
  /// is theirs: it stays, and only an empty box is written in.
  void compose(String words) {
    if (_text.text.trim().isEmpty) _fill(words);
    // The tab may only now be coming on screen (see [talk]).
    WidgetsBinding.instance.addPostFrameCallback((_) => _focus.requestFocus());
  }

  void _fix() => compose('Actually ');

  @override
  Widget build(BuildContext context) {
    return Column(children: [
      Expanded(
        child: ListView(
          controller: _scroll,
          padding: const EdgeInsets.fromLTRB(16, 8, 16, 16),
          children: [
            if (_log.isEmpty) _Intro(
                listening: _listening, suggestions: widget.suggestions, onPick: _sendText),
            for (final e in _log) ...[
              _Said(e),
              const SizedBox(height: 10),
              _Answer(e, onFix: _fix),
              const SizedBox(height: 18),
            ],
          ],
        ),
      ),
      _Composer(
        controller: _text,
        focus: _focus,
        hint: widget.hint,
        busy: _sending,
        onSend: _sendText,
      ),
    ]);
  }
}

class _Intro extends StatelessWidget {
  const _Intro({required this.listening, required this.suggestions, required this.onPick});

  final bool listening;
  final List<String> suggestions;
  final void Function(String) onPick;

  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.only(top: 24),
        child: Column(children: [
          Pip(mood: listening ? Mood.listen : Mood.idle, size: 112),
          const SizedBox(height: 12),
          Text(listening ? 'LISTENING' : 'Say anything at all.',
              style: listening ? Txt.label.copyWith(color: Palette.coral.ink) : Txt.heading),
          if (!listening && suggestions.isNotEmpty) ...[
            const SizedBox(height: 16),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              alignment: WrapAlignment.center,
              children: [for (final s in suggestions) Pill(s, onPressed: () => onPick(s))],
            ),
          ],
        ]),
      );
}

class _Said extends StatelessWidget {
  const _Said(this.exchange);

  final _Exchange exchange;

  @override
  Widget build(BuildContext context) => Align(
        alignment: Alignment.centerRight,
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 320),
          child: Bubble(
            tone: Palette.purple,
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
            child: Text(exchange.said, style: Txt.body.copyWith(color: Palette.purple.ink)),
          ),
        ),
      );
}

class _Answer extends StatelessWidget {
  const _Answer(this.exchange, {required this.onFix});

  final _Exchange exchange;
  final VoidCallback onFix;

  @override
  Widget build(BuildContext context) => switch (exchange.outcome) {
        null => const PipSays('Sorting that out…', mood: Mood.think),
        Delivered(:final answer) => MessageResultView(MessageResult(answer), onFix: onFix),
        Waiting(:final reason) => PipSays(
            '${explain(reason)} I kept this and will send it by myself. '
            '(A question needs a connection — ask again then.)',
            mood: Mood.think,
            tone: Palette.yellow),
        Undeliverable(:final message) =>
          PipSays(message, mood: Mood.alert, tone: Palette.coral),
      };
}

class _Composer extends StatelessWidget {
  const _Composer({
    required this.controller,
    required this.focus,
    required this.hint,
    required this.busy,
    required this.onSend,
  });

  final TextEditingController controller;
  final FocusNode focus;
  final String hint;
  final bool busy;
  final Future<void> Function([String?]) onSend;

  @override
  Widget build(BuildContext context) => SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(12, 6, 12, 10),
          child: Row(children: [
            Expanded(
              child: TextField(
                controller: controller,
                focusNode: focus,
                minLines: 1,
                maxLines: 5,
                textCapitalization: TextCapitalization.sentences,
                textInputAction: TextInputAction.send,
                onSubmitted: (_) => onSend(),
                decoration: InputDecoration(hintText: hint),
              ),
            ),
            const SizedBox(width: 8),
            ValueListenableBuilder(
              valueListenable: controller,
              builder: (context, value, _) => IconButton.filled(
                tooltip: 'Send',
                onPressed: busy || value.text.trim().isEmpty ? null : onSend,
                style: IconButton.styleFrom(
                  backgroundColor: Palette.accent,
                  foregroundColor: Palette.ink,
                  fixedSize: const Size(56, 56),
                ),
                icon: const Icon(Icons.arrow_upward_rounded),
              ),
            ),
          ]),
        ),
      );
}
