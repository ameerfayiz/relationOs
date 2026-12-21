import 'package:google_sign_in/google_sign_in.dart';

/// The user chose not to sign in (closed the account picker).
final class SignInCancelled implements Exception {
  const SignInCancelled();
}

/// Where an OIDC ID token comes from. The server verifies it
/// (`auth.OIDCVerifier`); the app only fetches and forwards it. A new
/// provider (passkeys, another OIDC issuer) is a new implementation.
abstract interface class IdTokenSource {
  /// The provider name the server knows (`auth.OIDC_PROVIDERS`).
  String get provider;

  /// Ask the user to pick an account; their ID token, or
  /// [SignInCancelled].
  Future<String> idToken();

  /// Forget the chosen account on this device.
  Future<void> signOut();
}

/// Google through Android's Credential Manager. [serverClientId] is the
/// OAuth *Web* client id the server lists in `auth.oidc_clients.google`:
/// Google mints the ID token for that audience.
final class GoogleIdTokenSource implements IdTokenSource {
  GoogleIdTokenSource(this.serverClientId);

  final String serverClientId;
  Future<void>? _ready;

  @override
  String get provider => 'google';

  Future<void> _init() => _ready ??=
      GoogleSignIn.instance.initialize(serverClientId: serverClientId);

  @override
  Future<String> idToken() async {
    await _init();
    final GoogleSignInAccount account;
    try {
      account = await GoogleSignIn.instance.authenticate();
    } on GoogleSignInException catch (e) {
      if (e.code == GoogleSignInExceptionCode.canceled) {
        throw const SignInCancelled();
      }
      rethrow;
    }
    final token = account.authentication.idToken;
    if (token == null) throw StateError('Google returned no ID token');
    return token;
  }

  @override
  Future<void> signOut() async {
    await _init();
    await GoogleSignIn.instance.signOut();
  }
}
