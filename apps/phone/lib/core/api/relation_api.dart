import 'api_client.dart';
import 'models.dart';

/// Every `/v1` route the app calls, one method each, returning the typed
/// view. Routes and their meaning are the server's; this class only names
/// them. A write that must happen once takes the [key] it was captured with
/// (one Idempotency-Key per user action, never per attempt).
class RelationApi {
  const RelationApi(this.client);

  final ApiClient client;

  // ---- talk ----------------------------------------------------------------
  /// Free text: the server decides whether it is a note, a correction, a
  /// question or small talk (invariant 9).
  Future<MessageResult> message(String text, {required String key, String? revises}) async =>
      MessageResult(await client.post('/message',
          body: {'text': text, 'revises': ?revises}, key: key));

  /// A voice note: transcribed by the server, always saved as a note.
  Future<NoteResult> audioNote(List<int> bytes, String filename,
          {required String key}) async =>
      NoteResult(await client.upload('/notes/audio',
          field: 'file', bytes: bytes, filename: filename, key: key));

  Future<ReferencePage> references() async =>
      ReferencePage(await client.get('/references'));

  /// Answer a parked "which X?": [candidateId] null = someone new.
  Future<NoteResult> selectReference(int referenceId, int? candidateId) async =>
      NoteResult(await client.post('/references/$referenceId/select',
          body: {'candidate_id': candidateId}));

  Future<NotesPage> searchNotes(String q, {int limit = 10}) async =>
      NotesPage(await client.get('/notes', query: {'q': q, 'limit': limit}));

  // ---- today and the calendar ----------------------------------------------
  /// What is due now — a peek, never consuming a push.
  Future<DuePage> due() async => DuePage(await client.get('/due-briefings'));

  /// [start] is one of the answer's own `prev`/`next` links, or null = today.
  Future<Agenda> agenda({String? start, int days = 7}) async =>
      Agenda(await client.get('/agenda', query: {'start': start, 'days': days}));

  Future<RoutinePage> routines() async => RoutinePage(await client.get('/routines'));

  Future<ResolveResult> resolveLoop(int factId, {bool series = false}) async =>
      ResolveResult(await client.post('/loops/$factId/resolve',
          body: series ? {'series': true} : const <String, Object?>{}));

  /// `by`: "1h" | "tomorrow" — the server computes the time in your clock.
  Future<Json> snoozeFact(int factId, String by) =>
      client.post('/facts/$factId/snooze', body: {'by': by});

  // ---- people --------------------------------------------------------------
  /// [view]: name | recent | overdue.
  Future<EntityPage> entities(
          {String? q, String view = 'name', String? kind, int? circle,
          int limit = 50, int offset = 0}) async =>
      EntityPage(await client.get('/entities', query: {
        'q': q, 'view': view, 'kind': kind, 'circle': circle,
        'limit': limit, 'offset': offset,
      }));

  Future<PersonCard> card(int entityId, {int limit = 20, int? before}) async =>
      PersonCard(await client.get('/facts',
          query: {'entity_id': entityId, 'limit': limit, 'before': before}));

  /// Your own card: the profile, and the summary when the server writes one.
  Future<PersonCard> me() async =>
      PersonCard(await client.get('/facts', query: {'person': 'me', 'limit': 20}));

  Future<Graph> graph(int entityId) async =>
      Graph(await client.get('/graph', query: {'entity_id': entityId}));

  /// "I called them": one tap, saved once for its [key].
  Future<NoteResult> touch(int entityId, String channel, {required String key}) async =>
      NoteResult(await client.post('/entities/$entityId/touch',
          body: {'channel': channel}, key: key));

  /// A keep-in-touch rhythm; null = none.
  Future<CadenceResult> setCadence(int entityId, int? everyDays) async =>
      CadenceResult(await client.put('/entities/$entityId/cadence',
          body: {'every_days': everyDays}));

  /// "Not this week": no nudge about them for [days].
  Future<Json> quiet(int entityId, int days) =>
      client.post('/entities/$entityId/snooze', body: {'days': days});

  // ---- account -------------------------------------------------------------
  Future<SessionPage> sessions() async => SessionPage(await client.get('/auth/sessions'));

  Future<Json> endSession(int id) => client.delete('/auth/sessions/$id');

  Future<Json> signOut() => client.post('/auth/sign-out');

  /// A code for the Telegram bot to confirm (`t.me/<bot>?start=link_<code>`).
  Future<LinkCode> startLink() async => LinkCode(await client.post('/auth/link'));

  Future<Json> unlink(String provider) =>
      client.post('/auth/unlink', body: {'provider': provider});

  /// Your IANA timezone: the server's "today" and "tomorrow" are yours
  /// (invariant 17).
  Future<Json> setTimezone(String tz) => client.post('/tenant/tz', body: {'tz': tz});
}
