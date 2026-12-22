import 'package:flutter/foundation.dart';

/// "The graph changed": bumped after every write the app makes or the
/// outbox delivers, so every open screen reloads its read. One signal, not
/// a cache — the server's answers are the only state.
class Changes extends ChangeNotifier {
  int _revision = 0;
  int get revision => _revision;

  void bump() {
    _revision++;
    notifyListeners();
  }
}
