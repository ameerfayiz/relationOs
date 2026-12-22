import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';

import '../api/api_client.dart';
import '../api/errors.dart';

/// One thing the user said, waiting to reach the server. Its [key] is made
/// when it is captured and never changes: a retry of a capture the server
/// already saved replays that answer instead of saving it twice.
final class Capture {
  Capture.text(this.text, {required this.key, this.revises, DateTime? at})
      : audioPath = null,
        at = at ?? DateTime.now();

  Capture.audio(String path, {required this.key, DateTime? at})
      : audioPath = path,
        text = null,
        revises = null,
        at = at ?? DateTime.now();

  Capture._(this.key, this.text, this.audioPath, this.revises, this.at, this.failure);

  factory Capture.fromJson(Json j) => Capture._(
        j['key'] as String,
        j['text'] as String?,
        j['audio'] as String?,
        j['revises'] as String?,
        DateTime.fromMillisecondsSinceEpoch((j['at'] as num).toInt()),
        j['failure'] as String?,
      );

  final String key;
  final String? text;
  final String? audioPath;

  /// The key of the capture this one edits (an edited note replaces it).
  final String? revises;
  final DateTime at;

  /// Set when the server refused it for good: kept so the user sees it and
  /// decides (edit and resend, or let it go) — never silently dropped.
  String? failure;

  bool get isAudio => audioPath != null;

  Json toJson() => {
        'key': key,
        'text': text,
        'audio': audioPath,
        'revises': revises,
        'at': at.millisecondsSinceEpoch,
        'failure': failure,
      };
}

/// How a capture ended up.
sealed class Delivery {
  const Delivery();
}

/// The server answered; [answer] is its JSON.
final class Delivered extends Delivery {
  const Delivered(this.answer);
  final Json answer;
}

/// Kept on the phone; it goes out by itself when the server can be reached.
final class Waiting extends Delivery {
  const Waiting(this.reason);
  final ApiException reason;
}

/// The server refused it; it stays in the outbox with the reason.
final class Undeliverable extends Delivery {
  const Undeliverable(this.message);
  final String message;
}

abstract interface class OutboxStore {
  Future<List<Capture>> load();
  Future<void> save(List<Capture> captures);
}

/// The queue as one JSON file, replaced atomically (write, then rename), so
/// a crash mid-write leaves the previous queue, never half of one.
final class FileOutboxStore implements OutboxStore {
  FileOutboxStore(this.file);

  final File file;

  @override
  Future<List<Capture>> load() async {
    if (!await file.exists()) return [];
    try {
      final list = jsonDecode(await file.readAsString()) as List<Object?>;
      return [for (final j in list) Capture.fromJson(j as Json)];
    } on FormatException {
      return [];
    }
  }

  @override
  Future<void> save(List<Capture> captures) async {
    await file.parent.create(recursive: true);
    final tmp = File('${file.path}.tmp');
    await tmp.writeAsString(jsonEncode([for (final c in captures) c.toJson()]),
        flush: true);
    await tmp.rename(file.path);
  }
}

final class MemoryOutboxStore implements OutboxStore {
  List<Capture> saved = [];

  @override
  Future<List<Capture>> load() async => [...saved];

  @override
  Future<void> save(List<Capture> captures) async => saved = [...captures];
}

typedef Sender = Future<Json> Function(Capture capture);

/// Offline capture: everything the user says goes through here, in order.
///
/// A capture is stored before it is sent, so nothing said is lost to a
/// dead network or a killed app. [drain] sends the queue oldest first and
/// stops at the first transient failure (offline, a busy server) — order
/// matters: a correction must not overtake the note it corrects — and tries
/// again later by itself (backoff, or the server's own Retry-After). A
/// refusal is final for that capture only; it stays, marked, for the user.
class Outbox extends ChangeNotifier {
  Outbox({
    required this._store,
    required this._send,
    this.onDelivered,
    this.backoff = _backoff,
  });

  final OutboxStore _store;
  final Sender _send;

  /// Told about every delivery, including the ones that went out in the
  /// background (the screens refresh).
  final void Function(Capture capture, Json answer)? onDelivered;
  final Duration Function(int attempt) backoff;

  final List<Capture> _queue = [];
  final Map<String, Completer<Delivery>> _awaiting = {};
  final Map<String, ApiException> _lastError = {};
  Future<void>? _draining;
  Timer? _retry;
  int _attempt = 0;
  bool _signedOut = false;

  List<Capture> get waiting => [for (final c in _queue) if (c.failure == null) c];
  List<Capture> get failed => [for (final c in _queue) if (c.failure != null) c];

  Future<void> load() async {
    _queue
      ..clear()
      ..addAll(await _store.load());
    notifyListeners();
  }

  /// Keep [capture] and try to send it now. Resolves when this capture's
  /// fate is known for the moment: delivered, waiting, or refused.
  Future<Delivery> submit(Capture capture) async {
    _queue.add(capture);
    await _store.save(_queue);
    notifyListeners();
    final outcome = Completer<Delivery>();
    _awaiting[capture.key] = outcome;
    await drain();
    if (!outcome.isCompleted) {
      outcome.complete(Waiting(_lastError[capture.key] ?? const Offline()));
    }
    _awaiting.remove(capture.key);
    return outcome.future;
  }

  /// Send what is waiting, oldest first. One drain at a time.
  Future<void> drain() => _draining ??= _drain().whenComplete(() => _draining = null);

  /// After sign-in: a drain stopped by a lapsed session may go on.
  void resume() {
    _signedOut = false;
    unawaited(drain());
  }

  Future<void> discard(Capture capture) async {
    _queue.remove(capture);
    await _store.save(_queue);
    await _deleteAudio(capture);
    notifyListeners();
  }

  /// Try a refused capture again (after the user fixed what was wrong
  /// elsewhere — say, signed in to the right account).
  Future<void> retry(Capture capture) async {
    capture.failure = null;
    await _store.save(_queue);
    notifyListeners();
    await drain();
  }

  Future<void> _drain() async {
    if (_signedOut) return;
    _retry?.cancel();
    for (final capture in waiting) {
      final Json answer;
      try {
        answer = await _send(capture);
      } on SignedOut catch (e) {
        _signedOut = true;
        _stop(capture, e);
        return;
      } on ApiException catch (e) {
        if (e.transient || e is Conflict) {
          // Conflict = erased while in flight: nothing was written, resend.
          _stop(capture, e);
          _schedule(e is ServerBusy ? e.retryAfter : null);
          return;
        }
        capture.failure = e.message;
        await _store.save(_queue);
        _finish(capture, Undeliverable(e.message));
        notifyListeners();
        continue;
      }
      _attempt = 0;
      _queue.remove(capture);
      await _store.save(_queue);
      await _deleteAudio(capture);
      _lastError.remove(capture.key);
      onDelivered?.call(capture, answer);
      _finish(capture, Delivered(answer));
      notifyListeners();
    }
  }

  void _stop(Capture capture, ApiException e) {
    _lastError[capture.key] = e;
    for (final c in waiting) {
      _finish(c, Waiting(e));
    }
  }

  void _finish(Capture capture, Delivery outcome) {
    final waiter = _awaiting[capture.key];
    if (waiter != null && !waiter.isCompleted) waiter.complete(outcome);
  }

  void _schedule(Duration? hint) {
    final wait = backoff(_attempt++);
    _retry = Timer(hint != null && hint > wait ? hint : wait, () => unawaited(drain()));
  }

  Future<void> _deleteAudio(Capture capture) async {
    final path = capture.audioPath;
    if (path == null) return;
    try {
      await File(path).delete();
    } on FileSystemException {
      // already gone
    }
  }

  static Duration _backoff(int attempt) =>
      Duration(seconds: [5, 15, 30, 60, 120, 300][attempt.clamp(0, 5)]);

  @override
  void dispose() {
    _retry?.cancel();
    super.dispose();
  }
}
