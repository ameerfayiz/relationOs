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

  @override
  Widget build(BuildContext context) {
    final radius = BorderRadius.circular(Radii.card);
    return DecoratedBox(
      decoration: BoxDecoration(
        color: tone?.wash ?? Palette.surface,
        borderRadius: radius,
        boxShadow: const [
          BoxShadow(color: Palette.ring, spreadRadius: 1),
          BoxShadow(color: Color(0x0F503278), blurRadius: 18, offset: Offset(0, 6)),
        ],
      ),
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

/// Initials in a soft circle: people are recognized by name, never by a
/// photo the server does not serve to apps.
class Avatar extends StatelessWidget {
  const Avatar(this.name, {super.key, this.size = 44, this.tone});

  final String name;
  final double size;
  final Tone? tone;

  static const _tones = [Palette.purple, Palette.coral, Palette.mint, Palette.blue, Palette.yellow];

  static String initials(String name) {
    final words = name.trim().split(RegExp(r'\s+')).where((w) => w.isNotEmpty).toList();
    if (words.isEmpty) return '?';
    final first = words.first.characters.first;
    final last = words.length > 1 ? words.last.characters.first : '';
    return (first + last).toUpperCase();
  }

  @override
  Widget build(BuildContext context) {
    final t = tone ?? _tones[name.hashCode.abs() % _tones.length];
    return ExcludeSemantics(
      child: Container(
        width: size,
        height: size,
        alignment: Alignment.center,
        decoration: BoxDecoration(color: t.wash, shape: BoxShape.circle),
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
      ServerBusy() => 'My thinking cap is busy. Nothing was saved — try again in a moment.',
      SignedOut() => 'Please sign in again.',
      ApiException(:final message) => message,
      _ => 'Something went wrong.',
    };

void showError(BuildContext context, Object error) {
  ScaffoldMessenger.maybeOf(context)
    ?..hideCurrentSnackBar()
    ..showSnackBar(SnackBar(content: Text(explain(error))));
}

void showDone(BuildContext context, String text) {
  ScaffoldMessenger.maybeOf(context)
    ?..hideCurrentSnackBar()
    ..showSnackBar(SnackBar(content: Text(text)));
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
      setState(() => _error = e);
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
