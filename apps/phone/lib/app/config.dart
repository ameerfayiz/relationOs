import 'package:flutter/foundation.dart';

/// Build-time settings (`--dart-define`), read once. Nothing secret goes
/// here — anything in an app package is public: the server URL, the OAuth
/// *Web* client id (public by design), the bot's username.
final class AppConfig {
  const AppConfig({
    this.server,
    this.googleClientId,
    this.telegramBot,
    this.devUser,
  });

  factory AppConfig.fromEnvironment() {
    return AppConfig.of(
      server: const String.fromEnvironment('RELATION_SERVER'),
      googleClientId: const String.fromEnvironment('GOOGLE_SERVER_CLIENT_ID'),
      telegramBot: const String.fromEnvironment('TELEGRAM_BOT'),
      devUser: const String.fromEnvironment('RELATION_DEV_USER'),
      debug: kDebugMode,
      release: kReleaseMode,
    );
  }

  /// The settings a build may run with. A release build talks to a real
  /// server over TLS, signed in; choosing the server on the first screen and
  /// the development user exist only in a debug build.
  factory AppConfig.of({
    String server = '',
    String googleClientId = '',
    String telegramBot = '',
    String devUser = '',
    required bool debug,
    required bool release,
  }) {
    if (server.isEmpty && !debug) {
      throw StateError('build with --dart-define=RELATION_SERVER=https://<your server>');
    }
    final uri = server.isEmpty ? null : Uri.parse(server);
    if (release && uri!.scheme != 'https') {
      throw StateError('RELATION_SERVER must be https in a release build');
    }
    return AppConfig(
      server: uri,
      googleClientId: googleClientId.isEmpty ? null : googleClientId,
      telegramBot: telegramBot.isEmpty ? null : telegramBot,
      devUser: debug && devUser.isNotEmpty ? devUser : null,
    );
  }

  /// Null = a debug build with no server compiled in: it asks for one on its
  /// first screen, in place of sign-in (`DevServer`).
  final Uri? server;
  final String? googleClientId;
  final String? telegramBot;

  /// `provider:subject` sent as X-User-Id against a development server
  /// (`allow_unauthenticated` on loopback). Debug builds only.
  final String? devUser;
}
