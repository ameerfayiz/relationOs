import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/keys.dart';
import '../../core/outbox/outbox.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'recorder.dart';
import 'results.dart';

/// One thing said and what came of it.
class _Exchange {
  _Exchange(this.said, {this.voice = false});

  final String said;
  final bool voice;
  Delivery? outcome;
}

/// Talking to Pip, typed or spoken. Everything said goes through the
/// outbox — one path, whether the network is there or not — and the server
/// decides what it was (note, correction, question, small talk). The same
/// widget is the Talk sheet (voice first) and the Ask tab (keyboard first).
class Conversation extends StatefulWidget {
  const Conversation({super.key, this.voiceFirst = false, this.suggestions = const [],
      this.hint = 'Tell me something, or ask…'});

  final bool voiceFirst;
  final List<String> suggestions;
  final String hint;

  @override
  State<Conversation> createState() => _ConversationState();
}

class _ConversationState extends State<Conversation> {
  final _text = TextEditingController();
  final _focus = FocusNode();
  final _scroll = ScrollController();
  final List<_Exchange> _log = [];
  String? _recordingKey;
  bool _sending = false;
  VoiceRecorder? _recorder;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    _recorder = Services.of(context).recorder;
  }

  @override
  void initState() {
    super.initState();
    if (widget.voiceFirst) {
      WidgetsBinding.instance.addPostFrameCallback((_) => unawaited(_toggleVoice()));
    }
  }

  @override
  void dispose() {
    if (_recordingKey != null) unawaited(_recorder?.cancel());
    _text.dispose();
    _focus.dispose();
    _scroll.dispose();
    super.dispose();
  }

  Future<void> _sendText([String? preset]) async {
    final text = (preset ?? _text.text).trim();
    if (text.isEmpty || _sending) return;
    _text.clear();
    await _submit(_Exchange(text), Capture.text(text, key: newActionKey()));
  }

  Future<void> _toggleVoice() async {
    final recorder = Services.of(context).recorder;
    final key = _recordingKey;
    if (key == null) {
      final k = newActionKey();
      if (!await recorder.start(k)) {
        if (mounted) showDone(context, 'Allow the microphone to talk to me — or type instead.');
        return;
      }
      setState(() => _recordingKey = k);
      return;
    }
    final path = await recorder.stop();
    setState(() => _recordingKey = null);
    if (path == null) return;
    await _submit(_Exchange('🎙 voice note', voice: true), Capture.audio(path, key: key));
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

  void _fix() {
    _text.text = 'Actually ';
    _text.selection = TextSelection.collapsed(offset: _text.text.length);
    _focus.requestFocus();
  }

  @override
  Widget build(BuildContext context) {
    final listening = _recordingKey != null;
    return Column(children: [
      Expanded(
        child: ListView(
          controller: _scroll,
          padding: const EdgeInsets.fromLTRB(16, 8, 16, 16),
          children: [
            if (_log.isEmpty) _Intro(
                listening: listening, suggestions: widget.suggestions, onPick: _sendText),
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
        listening: listening,
        busy: _sending,
        onSend: _sendText,
        onVoice: _toggleVoice,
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
          if (listening) const Padding(
            padding: EdgeInsets.only(top: 6),
            child: Text('Tap the button again when you are done.', style: Txt.small),
          ),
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
    required this.listening,
    required this.busy,
    required this.onSend,
    required this.onVoice,
  });

  final TextEditingController controller;
  final FocusNode focus;
  final String hint;
  final bool listening;
  final bool busy;
  final Future<void> Function([String?]) onSend;
  final Future<void> Function() onVoice;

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
                enabled: !listening,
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
              builder: (context, value, _) {
                final typing = value.text.trim().isNotEmpty && !listening;
                return IconButton.filled(
                  tooltip: typing ? 'Send' : listening ? 'Stop and save' : 'Talk',
                  onPressed: busy ? null : (typing ? onSend : onVoice),
                  style: IconButton.styleFrom(
                    backgroundColor: listening ? Palette.coral.ink : Palette.accent,
                    foregroundColor: listening ? Colors.white : Palette.ink,
                    fixedSize: const Size(56, 56),
                  ),
                  icon: Icon(typing
                      ? Icons.arrow_upward_rounded
                      : listening ? Icons.stop_rounded : Icons.mic_rounded),
                );
              },
            ),
          ]),
        ),
      );
}
