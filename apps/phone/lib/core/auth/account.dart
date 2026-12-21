import 'package:flutter/foundation.dart';

import '../api/api_client.dart';
import '../api/relation_api.dart';
import 'id_token.dart';
import 'session.dart';

enum AccountState { starting, signedOut, signedIn }

/// Who is using the app: signed in with a session of the server's, or not.
///
/// Sign-in is the server's flow (`POST /auth/sign-in` with a provider's ID
/// token); this class sequences it and remembers the outcome. With no
/// [session] (the development credential) the app is always signed in.
class Account extends ChangeNotifier {
  Account({
    required this.api,
    required this._anonymous,
    this.session,
    this.idTokens,
    this.device = 'Android phone',
    this._deviceTimezone,
  }) {
    session?.onSignedOut = _ended;
  }

  final RelationApi api;
  final SessionCredential? session;
  final IdTokenSource? idTokens;
  final String device;
  final ApiClient _anonymous;
  final Future<String?> Function()? _deviceTimezone;

  AccountState _state = AccountState.starting;
  AccountState get state => _state;

  /// Restore the stored session at launch.
  Future<void> start() async {
    final s = session;
    final signedIn = s == null || await s.restore();
    _set(signedIn ? AccountState.signedIn : AccountState.signedOut);
    if (signedIn) await _syncTimezone();
  }

  /// Pick an account with the provider and open a session with the server.
  /// Throws `SignInCancelled` or an `ApiException`; the state then stays
  /// signed out.
  Future<void> signIn() async {
    final s = session, source = idTokens;
    if (s == null || source == null) return;
    final token = await source.idToken();
    final answer = await _anonymous.post('/auth/sign-in', body: {
      'provider': source.provider,
      'id_token': token,
      'device': device,
    });
    await s.adopt(answer);
    _set(AccountState.signedIn);
    await _syncTimezone();
  }

  /// End this device's session. The server is told when it can be reached;
  /// the tokens are dropped here either way.
  Future<void> signOut() async {
    final s = session;
    if (s == null) return;
    try {
      await api.signOut();
    } on Object {
      // offline: the session lapses on its own; this device forgets it now
    }
    await s.forget();
    await idTokens?.signOut();
    _set(AccountState.signedOut);
  }

  /// The server's "today" must be the user's (invariant 17): the phone's
  /// zone is sent at every start, so a traveller's dates follow them.
  Future<void> _syncTimezone() async {
    final zone = await _deviceTimezone?.call();
    if (zone == null || zone.isEmpty) return;
    try {
      await api.setTimezone(zone);
    } on Object {
      // offline at launch: the next start sends it
    }
  }

  void _ended() => _set(AccountState.signedOut);

  void _set(AccountState s) {
    if (_state == s) return;
    _state = s;
    notifyListeners();
  }
}
