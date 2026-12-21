import 'package:flutter/foundation.dart';

/// Build-time settings (`--dart-define`), read once. Nothing secret goes
/// here — anything in an app package is public: the server URL, the OAuth
/// *Web* client id (public by design), the bot's username.
final class AppConfig {
  const AppConfig({
    required this.server,
    this.googleClientId,
    this.telegramBot,
    this.devUser,
  });

  factory AppConfig.fromEnvironment() {
    const server = String.fromEnvironment('RELATION_SERVER');
    const google = String.fromEnvironment('GOOGLE_SERVER_CLIENT_ID');
    const bot = String.fromEnvironment('TELEGRAM_BOT');
    const dev = String.fromEnvironment('RELATION_DEV_USER');
    if (server.isEmpty) {
      throw StateError('build with --dart-define=RELATION_SERVER=https://<your server>');
    }
    final uri = Uri.parse(server);
    // A release build talks to a real server over TLS, signed in; the
    // development user exists only in a debug build (the Mini App's ?user=).
    if (kReleaseMode && uri.scheme != 'https') {
      throw StateError('RELATION_SERVER must be https in a release build');
    }
    return AppConfig(
      server: uri,
      googleClientId: google.isEmpty ? null : google,
      telegramBot: bot.isEmpty ? null : bot,
      devUser: kDebugMode && dev.isNotEmpty ? dev : null,
    );
  }

  final Uri server;
  final String? googleClientId;
  final String? telegramBot;

  /// `provider:subject` sent as X-User-Id against a development server
  /// (`allow_unauthenticated` on loopback). Debug builds only.
  final String? devUser;
}
