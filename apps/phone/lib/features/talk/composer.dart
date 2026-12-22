import 'package:flutter/foundation.dart';

/// "Finish this sentence in Chat": how a screen hands the user to the one
/// place things are said, with the first words written. Nothing is sent —
/// the words wait in the box to be finished and read (the shell listens).
class Composer extends ChangeNotifier {
  String? _draft;

  void start(String words) {
    _draft = words;
    notifyListeners();
  }

  /// The words asked for, once.
  String? take() {
    final words = _draft;
    _draft = null;
    return words;
  }
}
