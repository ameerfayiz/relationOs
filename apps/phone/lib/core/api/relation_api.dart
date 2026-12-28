import 'dart:typed_data';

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

  /// Take what is due, to show it: each item is this phone's until
  /// [acknowledge]d, or offered again when that never comes.
  Future<DuePage> claim() async => DuePage(await client.post('/due-briefings/claim'));

  Future<Json> acknowledge(List<int> ledgerIds) =>
      client.post('/notifications/ack', body: {'ids': ledgerIds});

  /// Whether this phone takes the pushes first (the bot then only backs it up).
  Future<Json> takePushes(bool on) => client.put('/notifications/app', body: {'on': on});

  /// The last seven days, counted.
  Future<Recap> recap() async => Recap(await client.get('/recap'));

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
  /// [view]: name | recent | overdue | archived.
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

  /// Someone's ties; [depth] adds their people's own, and theirs, up to
  /// [limit] ties in all (the map). Null is you.
  Future<Graph> graph(int? entityId, {int depth = 1, int? limit}) async =>
      Graph(await client.get('/graph', query: {
        'entity_id': entityId, 'person': entityId == null ? 'me' : null, 'depth': depth,
        'limit': limit,
      }));

  Future<TodoPage> todos({int limit = 50, int? before}) async =>
      TodoPage(await client.get('/facts',
          query: {'open': true, 'limit': limit, 'before': before}));

  /// Why a fact is believed: every version, with the words it came from.
  Future<FactHistory> factHistory(int factId) async =>
      FactHistory(await client.get('/facts/$factId'));

  /// Forget someone or something and everything known about it.
  Future<ForgetResult> forgetEntity(int entityId, {required String key}) async =>
      ForgetResult(await client.post('/forget-entity/$entityId', key: key));

  /// Put away — in no list, never brought up, still remembered — or back.
  Future<ArchiveResult> archive(int entityId, {required bool archived}) async =>
      ArchiveResult(await client.put('/entities/$entityId/archived',
          body: {'archived': archived}));

  /// Take a fact back (it stays in history, marked stale).
  Future<Json> forget(int factId) => client.post('/forget/$factId');

  /// "That was a different person of the same name": the note's facts move to
  /// a new namesake.
  Future<Json> split(int factId) => client.post('/split/$factId');

  /// Put people in a circle: a new one by its [name], or [circleId]. They go
  /// by id, so two people of one name stay two; a new name that is like an
  /// old one's may come back as a "which X?".
  Future<NoteResult> tagCircle(List<int> memberIds,
          {String? name, int? circleId, required String key}) async =>
      NoteResult(await client.post('/circles/tag', body: {
        'member_ids': memberIds, 'circle': ?name, 'circle_id': ?circleId}, key: key));

  /// Take a tie back (it stays in history): how someone leaves a circle.
  Future<Json> forgetEdge(int edgeId) => client.post('/forget-edge/$edgeId');

  /// "I called them": one tap, saved once for its [key].
  Future<NoteResult> touch(int entityId, String channel, {required String key}) async =>
      NoteResult(await client.post('/entities/$entityId/touch',
          body: {'channel': channel}, key: key));

  /// What someone or something is called. [distinct]: yes, another one of
  /// that name.
  Future<RenameResult> rename(int entityId, String name,
          {required bool keepOld, bool distinct = false, required String key}) async =>
      RenameResult(await client.put('/entities/$entityId/name',
          body: {'name': name, 'keep_old': keepOld, 'distinct': distinct}, key: key));

  /// Two cards are one: [dupId] is folded into [targetId].
  Future<Json> merge(int dupId, int targetId) =>
      client.post('/confirm', body: {'dup_id': dupId, 'target_id': targetId});

  /// A keep-in-touch rhythm; null = none.
  Future<CadenceResult> setCadence(int entityId, int? everyDays) async =>
      CadenceResult(await client.put('/entities/$entityId/cadence',
          body: {'every_days': everyDays}));

  /// "Not this week": no nudge about them for [days].
  Future<Json> quiet(int entityId, int days) =>
      client.post('/entities/$entityId/snooze', body: {'days': days});

  /// Pairs an import could not decide, oldest first.
  Future<SamePersonPage> samePerson({int limit = 20}) async =>
      SamePersonPage(await client.get('/same-person', query: {'limit': limit}));

  /// The same person (the two cards become one) or two people (never asked again).
  Future<Json> answerSamePerson(int questionId, {required bool same}) =>
      client.post('/same-person/$questionId', body: {'same': same});

  // ---- photos --------------------------------------------------------------
  Future<PhotoPage> photosOf(String name) async =>
      PhotoPage(await client.get('/media/${Uri.encodeComponent(name)}'));

  Future<Uint8List> photo(int photoId) => client.bytes('/media/file/$photoId');

  Future<Json> addPhoto(int entityId, String filename, List<int> bytes) =>
      client.upload('/media', filename, bytes, fields: {'entity_id': '$entityId'});

  Future<Json> forgetPhoto(int photoId) => client.post('/forget-media/$photoId');

  // ---- your data -----------------------------------------------------------
  /// Everything the server holds for you, as one JSON document.
  Future<Json> export() => client.get('/export');

  /// [what]: contacts (.csv/.vcf) | calendar (.ics) | chat (a WhatsApp .txt).
  /// They only add. A chat with a name two people share answers `ambiguous`
  /// and writes nothing; send it again with the [entityId] picked.
  Future<ImportResult> import(String what, String filename, List<int> bytes,
          {int? entityId}) async =>
      ImportResult(await client.upload('/import/$what', filename, bytes,
          fields: {'entity_id': ?entityId?.toString()}));

  /// The server's `CLEAR_CONFIRM` (pinned equal by its own suite).
  static const clearConfirm = 'delete everything';

  /// Erase your memories, or with [account] the account too. Never asks:
  /// the screen must have.
  Future<Json> clear({bool account = false}) => client.post('/clear',
      body: {'confirm': clearConfirm, 'scope': account ? 'account' : 'graph'});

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
