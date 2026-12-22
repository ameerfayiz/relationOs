import 'dart:async';
import 'dart:convert';

import '../api/api_client.dart';
import '../api/credential.dart';
import '../api/errors.dart';
import 'secret_store.dart';

/// A session the server issued (`POST /auth/sign-in` or `/auth/refresh`).
final class SessionTokens {
  const SessionTokens({
    required this.sessionId,
    required this.accessToken,
    required this.refreshToken,
    required this.accessExpiresAt,
  });

  /// The server's answer, with its relative expiry fixed against [now].
  factory SessionTokens.fromAnswer(Json j, DateTime now) => SessionTokens(
        sessionId: (j['session_id'] as num).toInt(),
        accessToken: j['access_token'] as String,
        refreshToken: j['refresh_token'] as String,
        accessExpiresAt:
            now.add(Duration(seconds: (j['expires_in'] as num).toInt())),
      );

  factory SessionTokens.decode(String stored) {
    final j = jsonDecode(stored) as Json;
    return SessionTokens(
      sessionId: (j['session_id'] as num).toInt(),
      accessToken: j['access_token'] as String,
      refreshToken: j['refresh_token'] as String,
      accessExpiresAt: DateTime.fromMillisecondsSinceEpoch(
          (j['access_expires_at'] as num).toInt(), isUtc: true),
    );
  }

  final int sessionId;
  final String accessToken;
  final String refreshToken;
  final DateTime accessExpiresAt;

  String encode() => jsonEncode({
        'session_id': sessionId,
        'access_token': accessToken,
        'refresh_token': refreshToken,
        'access_expires_at': accessExpiresAt.millisecondsSinceEpoch,
      });
}

/// The app's credential: `Authorization: Bearer <access token>` of a
/// session, renewed by rotating the refresh token.
///
/// One refresh at a time (single flight): the server ends a session whose
/// spent refresh token comes back — two concurrent refreshes would sign the
/// user out. A rotated pair is persisted before it is used. A refused
/// refresh means the session is over: the tokens are dropped and
/// [onSignedOut] tells the app to show sign-in.
final class SessionCredential implements Credential {
  SessionCredential({
    required this._store,
    required this._anonymous,
    DateTime Function()? clock,
    this.skew = const Duration(seconds: 30),
  })  : _clock = clock ?? DateTime.now;

  static const storeKey = 'relationos.session';

  final SecretStore _store;
  final ApiClient _anonymous;
  final DateTime Function() _clock;

  /// Renew this long before the access token lapses, so a request does not
  /// spend a round trip on a 401.
  final Duration skew;

  void Function()? onSignedOut;

  SessionTokens? _tokens;
  Future<bool>? _renewing;

  bool get signedIn => _tokens != null;
  int? get sessionId => _tokens?.sessionId;

  /// Read a stored session at launch. True when there is one.
  Future<bool> restore() async {
    final stored = await _store.read(storeKey);
    if (stored == null) return false;
    try {
      _tokens = SessionTokens.decode(stored);
    } on Object {
      await _store.delete(storeKey);           // unreadable: sign in again
      return false;
    }
    return true;
  }

  /// A fresh session from sign-in.
  Future<void> adopt(Json answer) => _save(SessionTokens.fromAnswer(answer, _clock()));

  Future<void> forget() async {
    _tokens = null;
    await _store.delete(storeKey);
  }

  @override
  Future<Map<String, String>> headers() async {
    var tokens = _tokens;
    if (tokens != null && !_clock().isBefore(tokens.accessExpiresAt.subtract(skew))) {
      if (!await renew()) throw const SignedOut();
      tokens = _tokens;
    }
    if (tokens == null) throw const SignedOut();
    return {'Authorization': 'Bearer ${tokens.accessToken}'};
  }

  @override
  Future<bool> renew() => _renewing ??= _refresh().whenComplete(() => _renewing = null);

  Future<bool> _refresh() async {
    final tokens = _tokens;
    if (tokens == null) return false;
    final Json answer;
    try {
      answer = await _anonymous.post('/auth/refresh',
          body: {'refresh_token': tokens.refreshToken});
    } on SignedOut {
      await forget();
      onSignedOut?.call();
      return false;
    }
    // Offline and busy propagate: the session is fine, the network is not.
    await _save(SessionTokens.fromAnswer(answer, _clock()));
    return true;
  }

  Future<void> _save(SessionTokens tokens) async {
    await _store.write(storeKey, tokens.encode());
    _tokens = tokens;
  }
}
