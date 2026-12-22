import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import 'theme.dart';

/// Pip's moods, as the design names them.
enum Mood {
  idle('Pip, smiling'),
  listen('Pip, listening'),
  happy('Pip, happy'),
  think('Pip, thinking'),
  alert('Pip, needs you');

  const Mood(this.label);
  final String label;
}

/// Pip, the buddy: a leaf-topped blob whose face says what the app is doing
/// (listening, thinking, saved, needs you). It bobs and blinks; with the
/// system's "remove animations" setting it holds still.
class Pip extends StatefulWidget {
  const Pip({super.key, this.mood = Mood.idle, this.size = 64, this.color = Palette.accent});

  final Mood mood;
  final double size;
  final Color color;

  @override
  State<Pip> createState() => _PipState();
}

class _PipState extends State<Pip> with SingleTickerProviderStateMixin {
  // One controller drives both: a 2.4 s bob and a blink every 4 s (the
  // design's two CSS animations), over their common 12 s period.
  late final AnimationController _clock =
      AnimationController(vsync: this, duration: const Duration(seconds: 12));

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (MediaQuery.disableAnimationsOf(context)) {
      _clock.stop();
    } else if (!_clock.isAnimating) {
      _clock.repeat();
    }
  }

  @override
  void dispose() {
    _clock.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Semantics(
      label: widget.mood.label,
      image: true,
      child: SizedBox.square(
        dimension: widget.size,
        child: AnimatedBuilder(
          animation: _clock,
          builder: (context, _) {
            final t = _clock.value * 12;              // seconds into the period
            final bob = -1.5 * (1 - math.cos(2 * math.pi * t / 2.4));
            final phase = (t % 4) / 4;                // blink at 92–100 %
            final blink = phase < .92 ? 1.0 : 1 - .9 * math.sin(math.pi * (phase - .92) / .08);
            return CustomPaint(
              painter: PipPainter(
                  mood: widget.mood, color: widget.color, bob: bob, blink: blink),
            );
          },
        ),
      ),
    );
  }
}

/// Paints Pip in the design's 100×100 space, scaled to the canvas.
class PipPainter extends CustomPainter {
  const PipPainter({required this.mood, required this.color, this.bob = 0, this.blink = 1});

  final Mood mood;
  final Color color;

  /// Vertical offset in design units (the bob).
  final double bob;

  /// Eye height factor for the idle blink: 1 open, 0.1 shut.
  final double blink;

  @override
  void paint(Canvas canvas, Size size) {
    canvas
      ..save()
      ..scale(size.width / 100, size.height / 100)
      ..translate(0, bob);
    final body = Paint()..color = color;
    final face = Paint()..color = Palette.pipFace;
    final white = Paint()..color = Colors.white;
    final line = Paint()
      ..color = Palette.pipFace
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round
      ..strokeWidth = 3.5;

    // stem and leaf
    canvas.drawPath(
        Path()
          ..moveTo(50, 18)
          ..cubicTo(52, 10, 58, 7, 64, 8),
        Paint()
          ..color = color
          ..style = PaintingStyle.stroke
          ..strokeWidth = 4
          ..strokeCap = StrokeCap.round);
    canvas
      ..save()
      ..translate(66, 9)
      ..rotate(-20 * math.pi / 180)
      ..drawOval(Rect.fromCenter(center: Offset.zero, width: 14, height: 9), body)
      ..restore();
    // body
    canvas.drawPath(
        Path()
          ..moveTo(50, 18)
          ..cubicTo(74, 18, 90, 34, 90, 56)
          ..cubicTo(90, 78, 72, 92, 50, 92)
          ..cubicTo(28, 92, 10, 78, 10, 56)
          ..cubicTo(10, 34, 26, 18, 50, 18)
          ..close(),
        body);
    // cheeks
    final cheek = Paint()..color = Palette.cheek.withValues(alpha: .45);
    canvas
      ..drawOval(Rect.fromCenter(center: const Offset(28, 64), width: 14, height: 9), cheek)
      ..drawOval(Rect.fromCenter(center: const Offset(72, 64), width: 14, height: 9), cheek);

    Rect eye(double x, double y, double rx, double ry) =>
        Rect.fromCenter(center: Offset(x, y), width: rx * 2, height: ry * 2);
    Path arc(double x0, double y0, double cx, double cy, double x1, double y1) =>
        Path()
          ..moveTo(x0, y0)
          ..quadraticBezierTo(cx, cy, x1, y1);

    switch (mood) {
      case Mood.idle:
        canvas
          ..drawOval(eye(38, 52, 4.5, 6.5 * blink), face)
          ..drawOval(eye(62, 52, 4.5, 6.5 * blink), face)
          ..drawPath(arc(44, 66, 50, 72, 56, 66), line);
      case Mood.listen:
        canvas
          ..drawOval(eye(38, 47, 5, 7), face)
          ..drawOval(eye(62, 47, 5, 7), face)
          ..drawCircle(const Offset(39.5, 44), 1.8, white)
          ..drawCircle(const Offset(63.5, 44), 1.8, white)
          ..drawOval(eye(50, 68, 4.5, 5), face);
      case Mood.happy:
        final thick = Paint()
          ..color = Palette.pipFace
          ..style = PaintingStyle.stroke
          ..strokeCap = StrokeCap.round
          ..strokeWidth = 4;
        canvas
          ..drawPath(arc(31, 53, 38, 44, 45, 53), thick)
          ..drawPath(arc(55, 53, 62, 44, 69, 53), thick)
          ..drawPath(arc(40, 63, 50, 75, 60, 63)..close(), face);
      case Mood.think:
        canvas
          ..drawOval(eye(43, 50, 4.5, 6), face)
          ..drawOval(eye(66, 50, 4.5, 6), face)
          ..drawLine(const Offset(45, 68), const Offset(57, 68), line);
      case Mood.alert:
        canvas
          ..drawCircle(const Offset(38, 50), 6.5, face)
          ..drawCircle(const Offset(62, 50), 6.5, face)
          ..drawCircle(const Offset(40, 47.5), 2, white)
          ..drawCircle(const Offset(64, 47.5), 2, white)
          ..drawPath(arc(44, 66, 50, 62, 56, 66), line);
    }
    canvas.restore();
  }

  @override
  bool shouldRepaint(PipPainter old) =>
      old.mood != mood || old.color != color || old.bob != bob || old.blink != blink;
}
