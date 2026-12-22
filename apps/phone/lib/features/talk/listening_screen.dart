import 'dart:async';
import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'dictation.dart';

/// What came of listening: the [words] heard, and whether the user would
/// rather go on [typing] — or has to, because of [trouble].
typedef Spoken = ({String? words, bool typing, DictationTrouble? trouble});

/// Pip, all ears: the words show up as they are heard. It closes by itself
/// when the user falls silent; leaving it any other way than by its buttons
/// forgets this take. Nothing is sent from here.
class ListeningScreen extends StatefulWidget {
  const ListeningScreen(this.dictation, {super.key});

  final Dictation dictation;

  static Route<Spoken> route(Dictation dictation) => MaterialPageRoute(
      fullscreenDialog: true, builder: (_) => ListeningScreen(dictation));

  @override
  State<ListeningScreen> createState() => _ListeningScreenState();
}

class _ListeningScreenState extends State<ListeningScreen> {
  /// Null until the microphone is open (Android may still be asking for it).
  String? _words;
  bool _stopping = false;
  bool _over = false;

  @override
  void initState() {
    super.initState();
    unawaited(_listen());
  }

  @override
  void dispose() {
    _leave();
    super.dispose();
  }

  Future<void> _listen() async {
    try {
      final heard = await widget.dictation.listen((words) {
        if (!_over) setState(() => _words = words);
      });
      _close((words: heard, typing: false, trouble: null));
    } on DictationTrouble catch (trouble) {
      _close((words: null, typing: true, trouble: trouble));
    }
  }

  void _close(Spoken how) {
    if (!_over) Navigator.of(context).pop(how);
  }

  /// However the screen goes, the microphone goes with it.
  void _leave() {
    if (_over) return;
    _over = true;
    widget.dictation.cancel().ignore();
  }

  void _stop() {
    setState(() => _stopping = true);
    widget.dictation.stop().ignore();
  }

  void _type() => _close((words: _words, typing: true, trouble: null));

  @override
  Widget build(BuildContext context) {
    final words = _words;
    final open = words != null && !_stopping;
    return PopScope(
      onPopInvokedWithResult: (didPop, _) {
        if (didPop) _leave();
      },
      child: Scaffold(
        body: SafeArea(
          child: Padding(
            padding: const EdgeInsets.fromLTRB(24, 8, 24, 24),
            child: LayoutBuilder(builder: (context, box) {
              final size = math.min(200.0, box.maxHeight * .3);
              return Column(children: [
                Row(children: [
                  IconButton.filled(
                    tooltip: 'Close',
                    onPressed: () => Navigator.of(context).pop(),
                    style: IconButton.styleFrom(
                        backgroundColor: Palette.chip, foregroundColor: Palette.ink),
                    icon: const Icon(Icons.close_rounded),
                  ),
                  const Expanded(
                    child: Text('Talk to Pip', style: Txt.small, textAlign: TextAlign.center),
                  ),
                  const SizedBox(width: 48),
                ]),
                SizedBox(height: size * .12),
                SizedBox.square(
                  dimension: size,
                  child: _Loop(
                    period: const Duration(milliseconds: 1800),
                    builder: (context, t) => CustomPaint(
                      painter: open ? _RingPainter(t) : null,
                      child: Center(
                          child: Pip(mood: open ? Mood.listen : Mood.think, size: size * .75)),
                    ),
                  ),
                ),
                SizedBox(height: size * .08),
                Semantics(
                  liveRegion: true,
                  child: Text(open ? 'LISTENING' : 'ONE MOMENT',
                      style: Txt.label.copyWith(color: Palette.coral.ink)),
                ),
                const SizedBox(height: 16),
                Expanded(
                  child: Align(alignment: Alignment.topCenter, child: _Words(words ?? '')),
                ),
                const SizedBox(height: 16),
                IconButton.filled(
                  tooltip: 'Stop',
                  onPressed: open ? _stop : null,
                  style: IconButton.styleFrom(
                    backgroundColor: Palette.ink,
                    foregroundColor: Palette.surface,
                    fixedSize: const Size(78, 78),
                  ),
                  icon: const Icon(Icons.stop_rounded, size: 40),
                ),
                const SizedBox(height: 16),
                _TypeInstead(onTap: _type),
              ]);
            }),
          ),
        ),
      ),
    );
  }
}

/// What was heard so far, with the design's blinking caret while there is more
/// to come. A long story scrolls, its latest words in view.
class _Words extends StatelessWidget {
  const _Words(this.words);

  final String words;

  @override
  Widget build(BuildContext context) {
    final style = Txt.body.copyWith(fontSize: 19, height: 1.4);
    return SizedBox(
      width: double.infinity,
      child: Bubble(
        padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 18),
        child: SingleChildScrollView(
          reverse: true,
          child: words.isEmpty
              ? Text('Tell me something, or ask…', style: style.copyWith(color: Palette.muted))
              : _Loop(
                  period: const Duration(seconds: 1),
                  builder: (context, t) => Text.rich(
                    TextSpan(style: style, children: [
                      TextSpan(text: '“$words'),
                      TextSpan(text: '|', style: TextStyle(
                          color: Palette.coral.ink.withValues(alpha: (t ?? 0) < .5 ? 1 : 0))),
                      const TextSpan(text: '”'),
                    ]),
                    semanticsLabel: words,
                  ),
                ),
        ),
      ),
    );
  }
}

/// Looks like the box it leads to: the words so far, and the keyboard.
class _TypeInstead extends StatelessWidget {
  const _TypeInstead({required this.onTap});

  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) => Semantics(
        button: true,
        child: Bubble(
          onTap: onTap,
          padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 14),
          child: Row(children: [
            Expanded(
              child: Text('Or type it here…', style: Txt.body.copyWith(color: Palette.muted)),
            ),
            const Icon(Icons.keyboard_rounded, color: Palette.muted),
          ]),
        ),
      );
}

/// Draws again and again over [period]: `t` runs 0 to 1, or is null (hold
/// still) when the system asks for no animations.
class _Loop extends StatefulWidget {
  const _Loop({required this.period, required this.builder});

  final Duration period;
  final Widget Function(BuildContext context, double? t) builder;

  @override
  State<_Loop> createState() => _LoopState();
}

class _LoopState extends State<_Loop> with SingleTickerProviderStateMixin {
  late final AnimationController _clock =
      AnimationController(vsync: this, duration: widget.period);

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    MediaQuery.disableAnimationsOf(context) ? _clock.stop() : _clock.repeat();
  }

  @override
  void dispose() {
    _clock.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => AnimatedBuilder(
        animation: _clock,
        builder: (context, _) =>
            widget.builder(context, _clock.isAnimating ? _clock.value : null),
      );
}

/// Two rings going out from Pip, half a beat apart (the design's 1.8 s
/// ripple); one still ring when nothing may move.
class _RingPainter extends CustomPainter {
  const _RingPainter(this.t);

  final double? t;

  @override
  void paint(Canvas canvas, Size size) {
    void ring(double scale, double opacity) => canvas.drawCircle(
        size.center(Offset.zero),
        size.width / 2 * scale,
        Paint()
          ..color = Palette.accent.withValues(alpha: opacity)
          ..style = PaintingStyle.stroke
          ..strokeWidth = 4 * scale);
    final now = t;
    if (now == null) return ring(.95, .45);
    for (final offset in const [0.0, .5]) {
      final out = Curves.easeOut.transform((now + offset) % 1);
      ring(.7 + .75 * out, .7 * (1 - out));
    }
  }

  @override
  bool shouldRepaint(_RingPainter old) => old.t != t;
}
