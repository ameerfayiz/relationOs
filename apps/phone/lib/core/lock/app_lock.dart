import 'package:flutter/foundation.dart';

import '../auth/secret_store.dart';
import 'device_auth.dart';

/// Keeps the app shut until the phone's owner opens it: with the phone's own
/// fingerprint, face or PIN — never one of ours to forget or to leak.
///
/// It shuts when the app starts and when it was away longer than [grace] (a
/// glance at another app, the file picker or the recognizer is not "away").
class AppLock extends ChangeNotifier {
  AppLock({required this.store, required this.auth,
      this.grace = const Duration(minutes: 1), this._now = _wallClock});

  final SecretStore store;
  final DeviceAuth auth;
  final Duration grace;
  final int Function() _now;

  static const _key = 'app_lock';
  static int _wallClock() => DateTime.now().millisecondsSinceEpoch;

  bool _enabled = false;
  bool _locked = false;
  bool _asking = false;
  int? _left;

  bool get enabled => _enabled;
  bool get locked => _locked;

  Future<void> start() async {
    _enabled = await store.read(_key) == 'on';
    _locked = _enabled;
    await auth.hide(_enabled);
    notifyListeners();
  }

  /// Turning it on or off both need the owner: a borrowed phone must not
  /// take the lock off. False when they could not be confirmed.
  Future<bool> set(bool on) async {
    if (on == _enabled) return true;
    if (!await _confirm()) return false;
    await _write(on);
    return true;
  }

  Future<bool> _confirm() async {
    if (_asking) return false;
    _asking = true;
    try {
      return await auth.confirm();
    } finally {
      _asking = false;
    }
  }

  Future<void> _write(bool on) async {
    _enabled = on;
    _locked = false;
    on ? await store.write(_key, 'on') : await store.delete(_key);
    await auth.hide(on);
    notifyListeners();
  }

  Future<void> unlock() async {
    if (!_locked || !await _confirm()) return;
    _locked = false;
    _left = null;
    notifyListeners();
  }

  /// Signed out: nothing left to guard, and the next person must get in.
  Future<void> forget() => _write(false);

  void left() => _left ??= _now();

  void returned() {
    final left = _left;
    _left = null;
    // The window is new: say again whether it may be seen.
    auth.hide(_enabled).ignore();
    if (!_enabled || _locked || left == null) return;
    final away = _now() - left;
    // A clock set back is no reason to stay open.
    if (away >= 0 && away < grace.inMilliseconds) return;
    _locked = true;
    notifyListeners();
  }
}
