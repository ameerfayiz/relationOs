/// How a request proves who it is for. The transport knows only this
/// contract; which credential is in use (an app session, or the development
/// user) is decided once, in the composition root.
abstract interface class Credential {
  /// The headers that authenticate one request.
  Future<Map<String, String>> headers();

  /// Called once after a 401. True = new headers are ready, resend once;
  /// false = the credential is spent and the user must sign in again.
  Future<bool> renew();
}

/// No credential: the sign-in and refresh routes, which take a token in
/// their body instead.
final class NoCredential implements Credential {
  const NoCredential();

  @override
  Future<Map<String, String>> headers() async => const {};

  @override
  Future<bool> renew() async => false;
}

/// Development only: `X-User-Id: <provider>:<subject>`, the Mini App's
/// `?user=` twin. A server accepts it with `allow_unauthenticated` on a
/// loopback bind, or beside the server's own [token], which its owner types
/// into a debug build — it is never compiled in, and a release build never
/// constructs this (see `AppConfig`).
final class DevCredential implements Credential {
  const DevCredential(this.userId, {this.token = ''});

  final String userId;
  final String token;

  @override
  Future<Map<String, String>> headers() async => {
        'X-User-Id': userId,
        if (token.isNotEmpty) 'X-Internal-Token': token,
      };

  @override
  Future<bool> renew() async => false;
}
