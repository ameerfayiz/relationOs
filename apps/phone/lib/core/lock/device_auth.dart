import 'package:flutter/services.dart';

/// The phone's own proof that its owner is holding it.
abstract interface class DeviceAuth {
  /// The phone has a PIN, pattern, password or fingerprint at all.
  Future<bool> available();

  /// Ask for it. False when refused, cancelled, or there is none.
  Future<bool> confirm();

  /// Keep the app's screen out of screenshots and the list of recent apps.
  Future<void> hide(bool on);
}

/// Android's (`DeviceLock.kt`).
final class SystemDeviceAuth implements DeviceAuth {
  const SystemDeviceAuth();

  static const channel = MethodChannel('app.relationos/lock');

  Future<bool> _ask(String method, [Object? args]) async {
    try {
      return await channel.invokeMethod<bool>(method, args) ?? false;
    } on MissingPluginException {
      return false;                 // no screen up (woken for the watch)
    } on PlatformException {
      return false;
    }
  }

  @override
  Future<bool> available() => _ask('available');

  @override
  Future<bool> confirm() => _ask('confirm');

  @override
  Future<void> hide(bool on) => _ask('hide', on);
}
