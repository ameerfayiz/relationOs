import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../app/services.dart';
import '../core/api/errors.dart';
import 'pip.dart';
import 'theme.dart';

/// The design's card: white, 24 px corners, a hairline ring and a soft
/// purple shadow; or a tone's wash for a highlighted one.
class Bubble extends StatelessWidget {
  const Bubble({super.key, required this.child, this.tone, this.onTap,
      this.padding = const EdgeInsets.all(18)});

  final Widget child;
  final Tone? tone;
  final VoidCallback? onTap;
  final EdgeInsets padding;

  /// The card itself: wash, corners, the soft shadow.
  static BoxDecoration decoration([Tone? tone]) => BoxDecoration(
        color: tone?.wash ?? Palette.surface,
        borderRadius: BorderRadius.circular(Radii.card),
        boxShadow: const [
          BoxShadow(color: Palette.ring, spreadRadius: 1),
          BoxShadow(color: Color(0x0F503278), blurRadius: 18, offset: Offset(0, 6)),
        ],
      );

  @override
  Widget build(BuildContext context) {
    final radius = BorderRadius.circular(Radii.card);
    return DecoratedBox(
      decoration: decoration(tone),
      child: Material(
        type: MaterialType.transparency,
        child: InkWell(
          borderRadius: radius,
          onTap: onTap,
          child: Padding(padding: padding, child: child),
        ),
      ),
    );
  }
}

/// The design's slim banner: something waiting, one tap away.
class Notice extends StatelessWidget {
  const Notice({super.key, required this.leading, required this.title, required this.detail,
      required this.tone, this.onTap});

  final Widget leading;
  final String title;
  final String detail;
  final Tone tone;
  final VoidCallback? onTap;

  @override
  Widget build(BuildContext context) => Material(
        color: tone.wash,
        borderRadius: BorderRadius.circular(20),
        clipBehavior: Clip.antiAlias,
        child: InkWell(
          onTap: onTap,
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
            child: Row(children: [
              leading,
              const SizedBox(width: 12),
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Text(title, style: Txt.row.copyWith(fontSize: 15)),
                  Text(detail, style: Txt.sub.copyWith(color: tone.ink)),
                ]),
              ),
              if (onTap != null) Icon(Icons.chevron_right_rounded, color: tone.ink),
            ]),
          ),
        ),
      );
}

/// One card holding [rows], a hairline between them.
class RowCard extends StatelessWidget {
  const RowCard(this.rows, {super.key});

  final List<Widget> rows;

  @override
  Widget build(BuildContext context) => Bubble(
        padding: const EdgeInsets.symmetric(vertical: 6),
        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          for (final (i, row) in rows.indexed) ...[
            if (i > 0) line,
            row,
          ],
        ]),
      );

  static const line = Divider(height: 1, thickness: 1, indent: 14, endIndent: 14,
      color: Palette.line);
}

/// A [RowCard] for a list of any length: only the rows in view are built.
class SliverRowCard extends StatelessWidget {
  const SliverRowCard({super.key, required this.count, required this.row});

  final int count;
  final Widget Function(BuildContext context, int index) row;

  @override
  Widget build(BuildContext context) => DecoratedSliver(
        decoration: Bubble.decoration(),
        sliver: SliverPadding(
          padding: const EdgeInsets.symmetric(vertical: 6),
          sliver: SliverList.separated(
            itemCount: count,
            separatorBuilder: (_, _) => RowCard.line,
            itemBuilder: (context, i) =>
                Material(type: MaterialType.transparency, child: row(context, i)),
          ),
        ),
      );
}

/// The design's switch: a soft track, the chosen side white on it.
class Segments<T> extends StatelessWidget {
  const Segments({super.key, required this.options, required this.selected,
      required this.onChanged});

  final List<(T, String)> options;
  final T selected;
  final void Function(T value) onChanged;

  @override
  Widget build(BuildContext context) => Container(
        padding: const EdgeInsets.all(4),
        decoration: BoxDecoration(
            color: Palette.line, borderRadius: BorderRadius.circular(Radii.pill)),
        child: Row(children: [
          for (final (value, label) in options)
            Expanded(
              child: Semantics(
                button: true,
                selected: value == selected,
                child: Material(
                  color: value == selected ? Palette.surface : Colors.transparent,
                  borderRadius: BorderRadius.circular(Radii.pill),
                  clipBehavior: Clip.antiAlias,
                  child: InkWell(
                    onTap: value == selected ? null : () => onChanged(value),
                    child: ConstrainedBox(
                      constraints: const BoxConstraints(minHeight: 40),
                      child: Center(
                        child: Text(label, maxLines: 1, overflow: TextOverflow.ellipsis,
                            style: Txt.row.copyWith(fontSize: 14,
                                color: value == selected ? Palette.ink : Palette.muted)),
                      ),
                    ),
                  ),
                ),
              ),
            ),
        ]),
      );
}

/// A few words in a soft pill that is not a button: "4 open", "in 3d".
class Tag extends StatelessWidget {
  const Tag(this.text, this.tone, {super.key});

  final String text;
  final Tone tone;

  @override
  Widget build(BuildContext context) => Container(
        padding: const EdgeInsets.symmetric(horizontal: 11, vertical: 5),
        decoration: BoxDecoration(
            color: tone.wash, borderRadius: BorderRadius.circular(Radii.pill)),
        child: Text(text, style: Txt.sub.copyWith(
            color: tone.ink, fontWeight: FontWeight.w900)),
      );
}

/// Someone tied to whoever the page is about, and what they are to them
/// ("Nisha · daughter"); a tap opens their page.
class TieChip extends StatelessWidget {
  const TieChip(this.name, {super.key, this.relation, required this.onTap, this.onLongPress,
      this.onRemove});

  final String name;
  final String? relation;
  final VoidCallback onTap;
  final VoidCallback? onLongPress;

  /// Takes it off this list, by an × on the chip.
  final VoidCallback? onRemove;

  @override
  Widget build(BuildContext context) {
    final tone = Avatar.toneOf(name);
    return GestureDetector(
      onLongPress: onLongPress,
      child: InputChip(
        onPressed: onTap,
        onDeleted: onRemove,
        deleteIconColor: tone.ink,
        deleteButtonTooltipMessage: 'Take $name out',
        backgroundColor: tone.wash,
        side: BorderSide.none,
        shape: const StadiumBorder(),
        label: Text([name, ?relation].join(' · '),
            style: Txt.row.copyWith(fontSize: 14, color: tone.ink)),
      ),
    );
  }
}

/// A row of a [RowCard]: who or what, a line about it, and its own buttons;
/// [below] is what does not fit on the line.
class CardRow extends StatelessWidget {
  const CardRow({super.key, required this.leading, required this.title, this.detail,
      this.onTap, this.onLongPress, this.trailing = const [], this.below, this.struck = false});

  final Widget leading;
  final String title;
  final String? detail;
  final VoidCallback? onTap;
  final VoidCallback? onLongPress;
  final List<Widget> trailing;
  final Widget? below;

  /// Crossed out: it is done.
  final bool struck;

  @override
  Widget build(BuildContext context) => InkWell(
        onTap: onTap,
        onLongPress: onLongPress,
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Row(children: [
              leading,
              const SizedBox(width: 12),
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Text(title, style: !struck ? Txt.row : Txt.row.copyWith(
                      color: Palette.muted, decoration: TextDecoration.lineThrough)),
                  if (detail case final detail? when detail.isNotEmpty)
                    Text(detail, style: Txt.sub),
                ]),
              ),
              if (trailing.isEmpty && onTap != null)
                const Icon(Icons.chevron_right_rounded, color: Palette.muted),
              for (final t in trailing) Padding(
                padding: const EdgeInsets.only(left: 8),
                child: t,
              ),
            ]),
            ?below,
          ]),
        ),
      );
}

/// The empty ring of an open to-do: a tap ticks it off.
class TickRing extends StatelessWidget {
  const TickRing({super.key, required this.onPressed});

  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) => IconButton(
        tooltip: 'Done',
        onPressed: onPressed,
        style: IconButton.styleFrom(padding: EdgeInsets.zero,
            minimumSize: const Size.square(44), fixedSize: const Size.square(44)),
        icon: Container(
          width: 28,
          height: 28,
          decoration: BoxDecoration(shape: BoxShape.circle,
              border: Border.all(color: Palette.tick, width: 2.5)),
        ),
      );
}

/// An icon in a soft circle, where a person would have their initials.
class RoundIcon extends StatelessWidget {
  const RoundIcon(this.icon, this.tone, {super.key, this.size = 42, this.fill});

  final IconData icon;
  final Tone tone;
  final double size;
  final Color? fill;

  @override
  Widget build(BuildContext context) => Container(
        width: size,
        height: size,
        decoration: BoxDecoration(color: fill ?? tone.wash, shape: BoxShape.circle),
        child: Icon(icon, size: size * .5, color: tone.ink),
      );
}

/// An icon button in a circle; [tooltip] is what it does, in words.
class RoundButton extends StatelessWidget {
  const RoundButton(this.icon, {super.key, required this.tooltip, required this.onPressed,
      this.tone = Palette.plain});

  final IconData icon;
  final String tooltip;
  final VoidCallback onPressed;
  final Tone tone;

  @override
  Widget build(BuildContext context) => IconButton(
        tooltip: tooltip,
        onPressed: onPressed,
        icon: Icon(icon, size: 19, color: tone.ink),
        style: IconButton.styleFrom(
          backgroundColor: Palette.chip,
          fixedSize: const Size.square(40),
          minimumSize: const Size.square(40),
          padding: EdgeInsets.zero,
        ),
      );
}

class SectionLabel extends StatelessWidget {
  const SectionLabel(this.text, {super.key, this.trailing});

  final String text;
  final Widget? trailing;

  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.fromLTRB(4, 22, 4, 10),
        child: Row(children: [
          Expanded(
            child: Semantics(
                header: true, child: Text(text.toUpperCase(), style: Txt.label)),
          ),
          ?trailing,
        ]),
      );
}

/// A pill button: filled (the main action) or a soft chip.
class Pill extends StatelessWidget {
  const Pill(this.label, {super.key, this.onPressed, this.icon, this.tone, this.filled = false});

  final String label;
  final VoidCallback? onPressed;
  final IconData? icon;
  final Tone? tone;
  final bool filled;

  @override
  Widget build(BuildContext context) {
    final t = tone ?? Palette.purple;
    final bg = filled ? t.ink : t.wash;
    final fg = filled ? Colors.white : t.ink;
    return TextButton.icon(
      onPressed: onPressed,
      icon: icon == null ? null : Icon(icon, size: 18, color: fg),
      label: Text(label, style: Txt.strong.copyWith(color: fg, fontSize: 15)),
      style: TextButton.styleFrom(
        backgroundColor: bg,
        foregroundColor: fg,
        minimumSize: const Size(48, 44),
        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
        shape: const StadiumBorder(),
      ),
    );
  }
}

/// The least of a card's actions: words only, no chip.
class QuietButton extends StatelessWidget {
  const QuietButton(this.label, {super.key, required this.onPressed});

  final String label;
  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) => TextButton(
        onPressed: onPressed,
        style: TextButton.styleFrom(
            minimumSize: const Size(48, 40),
            padding: const EdgeInsets.symmetric(horizontal: 8),
            shape: const StadiumBorder()),
        child: Text(label, style: Txt.sub),
      );
}

/// Initials in a soft circle, or on their own page their newest [photo] once
/// it is here. Lists keep to initials: a photo a row would be a request a row.
class Avatar extends StatelessWidget {
  const Avatar(this.name, {super.key, this.size = 44, this.tone, this.photo});

  final String name;
  final double size;
  final Tone? tone;
  final ImageProvider? photo;

  static const _tones = [Palette.purple, Palette.coral, Palette.mint, Palette.blue, Palette.yellow];

  /// Everyone keeps one colour wherever they are shown.
  static Tone toneOf(String name) => _tones[name.hashCode.abs() % _tones.length];

  static String initials(String name) {
    final words = name.trim().split(RegExp(r'\s+')).where((w) => w.isNotEmpty).toList();
    if (words.isEmpty) return '?';
    final first = words.first.characters.first;
    final last = words.length > 1 ? words.last.characters.first : '';
    return (first + last).toUpperCase();
  }

  @override
  Widget build(BuildContext context) {
    final t = tone ?? toneOf(name);
    return ExcludeSemantics(
      child: Container(
        width: size,
        height: size,
        alignment: Alignment.center,
        decoration: BoxDecoration(color: t.wash, shape: BoxShape.circle),
        foregroundDecoration: photo == null ? null : BoxDecoration(
            shape: BoxShape.circle,
            image: DecorationImage(image: photo!, fit: BoxFit.cover, onError: (_, _) {})),
        child: Text(initials(name),
            style: Txt.strong.copyWith(color: t.ink, fontSize: size * .36)),
      ),
    );
  }
}

class EmptyState extends StatelessWidget {
  const EmptyState({super.key, required this.title, this.body, this.mood = Mood.idle, this.action});

  final String title;
  final String? body;
  final Mood mood;
  final Widget? action;

  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.symmetric(vertical: 32, horizontal: 24),
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          Pip(mood: mood, size: 88),
          const SizedBox(height: 14),
          Text(title, style: Txt.heading, textAlign: TextAlign.center),
          if (body != null) ...[
            const SizedBox(height: 6),
            Text(body!, style: Txt.small, textAlign: TextAlign.center),
          ],
          if (action != null) ...[const SizedBox(height: 16), action!],
        ]),
      );
}

/// What Pip says when a call fails, by what the app can do about it.
String explain(Object error) => switch (error) {
      Offline() => "You're offline. Anything you say is kept on your phone.",
      LimitReached(:final message) => '$message.',
      ServerBusy() => 'My thinking cap is busy. Nothing was saved — try again in a moment.',
      SignedOut() => 'Please sign in again.',
      ApiException(:final message) => message,
      _ => 'Something went wrong.',
    };

/// Why several reads at once failed: the first of their own errors, not the
/// wrapper — "you're offline" must not become "something went wrong".
Object rootCause(Object error) {
  if (error is! ParallelWaitError) return error;
  final first = switch (error.errors) {
    (final AsyncError? a, final AsyncError? b) => a ?? b,
    (final AsyncError? a, final AsyncError? b, final AsyncError? c) => a ?? b ?? c,
    (final AsyncError? a, final AsyncError? b, final AsyncError? c, final AsyncError? d) =>
      a ?? b ?? c ?? d,
    _ => null,
  };
  return first?.error ?? error;
}

void showError(BuildContext context, Object error) {
  ScaffoldMessenger.maybeOf(context)
    ?..hideCurrentSnackBar()
    ..showSnackBar(SnackBar(content: Text(explain(error))));
}

void showDone(BuildContext context, String text, {VoidCallback? undo}) {
  ScaffoldMessenger.maybeOf(context)
    ?..hideCurrentSnackBar()
    ..showSnackBar(SnackBar(
      content: Text(text),
      persist: false,
      action: undo == null ? null : SnackBarAction(label: 'Undo', onPressed: undo),
    ));
}

/// Ask before something that cannot be tapped back. False unless they said yes.
Future<bool> confirm(BuildContext context,
        {required String title, required String body, required String yes,
        String no = 'Keep it'}) async =>
    await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(title),
        content: Text(body, style: Txt.body),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, false),
              child: Text(no)),
          FilledButton(
            style: FilledButton.styleFrom(backgroundColor: Palette.coral.ink),
            onPressed: () => Navigator.pop(context, true),
            child: Text(yes),
          ),
        ],
      ),
    ) ??
    false;

/// A one-tap write (done, snooze, a rhythm, a touch): run it, say so, and
/// tell every screen the graph changed. Null when it failed (and the user
/// was told why).
Future<T?> act<T>(BuildContext context, Future<T> Function() write, {String? done}) async {
  final services = Services.of(context);
  try {
    final result = await write();
    services.changes.bump();
    if (done != null && context.mounted) showDone(context, done);
    return result;
  } on Object catch (e) {
    if (context.mounted) showError(context, e);
    return null;
  }
}

/// Loads a read and shows it: Pip thinking while it loads, a retry when it
/// fails, pull-to-refresh, and a reload whenever the graph changes. Every
/// screen's read goes through this one widget.
class Loader<T> extends StatefulWidget {
  const Loader({super.key, required this.load, required this.builder});

  final Future<T> Function() load;
  final Widget Function(BuildContext context, T data, Future<void> Function() reload) builder;

  @override
  State<Loader<T>> createState() => _LoaderState<T>();
}

class _LoaderState<T> extends State<Loader<T>> {
  T? _data;
  Object? _error;
  bool _loading = false;
  int _seen = -1;
  Services? _services;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final services = Services.of(context);
    if (!identical(services, _services)) {
      _services?.changes.removeListener(_onChange);
      _services = services..changes.addListener(_onChange);
    }
    if (_seen < 0) unawaited(_reload());
  }

  @override
  void dispose() {
    _services?.changes.removeListener(_onChange);
    super.dispose();
  }

  void _onChange() {
    if (_services!.changes.revision != _seen) unawaited(_reload());
  }

  Future<void> _reload() async {
    if (_loading) return;
    _loading = true;
    _seen = _services!.changes.revision;
    try {
      final data = await widget.load();
      if (!mounted) return;
      setState(() {
        _data = data;
        _error = null;
      });
    } on Object catch (e) {
      if (!mounted) return;
      setState(() => _error = rootCause(e));
    } finally {
      _loading = false;
    }
  }

  @override
  Widget build(BuildContext context) {
    final data = _data;
    if (data != null) {
      return RefreshIndicator(
        onRefresh: _reload,
        color: Palette.purple.ink,
        child: widget.builder(context, data, _reload),
      );
    }
    if (_error != null) {
      return Center(
        child: SingleChildScrollView(
          child: EmptyState(
            mood: Mood.alert,
            title: _error is Offline ? "You're offline" : "I couldn't load this",
            body: explain(_error!),
            action: Pill('Try again', filled: true, onPressed: _reload),
          ),
        ),
      );
    }
    return const Center(child: Pip(mood: Mood.think, size: 72));
  }
}
