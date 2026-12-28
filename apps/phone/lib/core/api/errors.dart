/// What a call to the server can end in, as the app needs to act on it.
///
/// Every screen and the outbox decide by this one closed set — never by an
/// HTTP status code — so "try again later" and "this will never work" mean
/// the same thing everywhere.
library;

sealed class ApiException implements Exception {
  const ApiException(this.message);

  /// A sentence a person can read: the server's own `detail` where it gave
  /// one, never a stack trace.
  final String message;

  /// True when sending the same request again later can succeed. Every write
  /// carries an Idempotency-Key, so a retry is saved once.
  bool get transient;

  @override
  String toString() => '$runtimeType: $message';
}

/// The server could not be reached (no network, DNS, timeout, a dropped
/// connection). Nothing is known to be written; the request is safe to resend.
final class Offline extends ApiException {
  const Offline([super.message = 'You are offline.']);

  @override
  bool get transient => true;
}

/// The server, or the language model behind it, is busy (503/504).
/// Nothing was written (the server answers before any write). [retryAfter] is
/// the server's own wait, when it named one.
class ServerBusy extends ApiException {
  const ServerBusy(super.message, {this.retryAfter});

  final Duration? retryAfter;

  @override
  bool get transient => true;
}

/// You used up what the server gives you for today (429): its message says
/// when that starts again, and so does [retryAfter]. As with a busy server
/// nothing was written, and the same request will do later.
final class LimitReached extends ServerBusy {
  const LimitReached(super.message, {super.retryAfter});
}

/// The data changed under the request (409): an erase landed while it was in
/// flight, or two accounts that both hold memories. Nothing was written.
final class Conflict extends ApiException {
  const Conflict(super.message);

  @override
  bool get transient => false;
}

/// The session is over (401 after a refresh failed): sign in again.
final class SignedOut extends ApiException {
  const SignedOut([super.message = 'Please sign in again.']);

  @override
  bool get transient => false;
}

/// The server understood the request and said no (400/404/422, or 502 —
/// its language model refused its configuration). Sending it again will get
/// the same answer.
final class Refused extends ApiException {
  const Refused(this.status, super.message);

  final int status;

  bool get notFound => status == 404;

  @override
  bool get transient => false;
}
