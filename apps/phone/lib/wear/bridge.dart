import 'dart:async';
import 'dart:convert';

import 'package:flutter/services.dart';

import '../core/api/api_client.dart';
import '../core/api/errors.dart';
import '../core/auth/account.dart';
import '../core/changes.dart';
import 'relay.dart';

/// The platform side of the watch link: Android's Wearable Data Layer lives
/// in Kotlin (`WearLink.kt`), the relay in Dart. This is the one channel
/// between them — the native side hands a watch request in (`handle`); Dart
/// tells it when it is ready to answer (`ready`) and hands it today to
/// publish (`publishToday`) after anything changed.
class WearBridge {
  WearBridge({
    required this.relay,
    required this.account,
    required this.changes,
    MethodChannel? channel,
    this.debounce = const Duration(seconds: 1),
  }) : _channel = channel ?? const MethodChannel(name);

  static const name = 'app.relationos/wear';

  final WearRelay relay;
  final Account account;
  final Changes changes;
  final Duration debounce;
  final MethodChannel _channel;
  Timer? _pending;

  Future<void> attach() async {
    _channel.setMethodCallHandler(_handle);
    changes.addListener(_soon);
    account.addListener(_soon);
    try {
      await _channel.invokeMethod<void>('ready');
    } on MissingPluginException {
      // a platform without the watch link (tests, desktop): nothing to do
    }
    _soon();
  }

  Future<Object?> _handle(MethodCall call) async {
    switch (call.method) {
      case 'handle':
        final reply = await relay.handle(
          jsonDecode(call.arguments as String) as Json,
        );
        _soon(); // whatever it did, the watch's today moved
        return jsonEncode(reply);
    }
    throw MissingPluginException(call.method);
  }

  Future<Json> _today() =>
      relay.today(signedIn: account.state == AccountState.signedIn);

  void _soon() {
    _pending?.cancel();
    _pending = Timer(debounce, () => unawaited(publish()));
  }

  /// Push today to the watch (a DataItem: it arrives whenever they connect).
  /// Unreachable server: the watch keeps the last today it was given.
  Future<void> publish() async {
    if (account.state == AccountState.starting) return;
    final Json today;
    try {
      today = await _today();
    } on ApiException {
      return;
    }
    try {
      await _channel.invokeMethod<void>('publishToday', jsonEncode(today));
    } on MissingPluginException {
      // no watch link on this platform
    }
  }

  void detach() {
    _pending?.cancel();
    changes.removeListener(_soon);
    account.removeListener(_soon);
  }
}
