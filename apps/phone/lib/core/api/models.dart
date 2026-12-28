/// Typed views over the server's JSON answers.
///
/// Each is an extension type over the decoded map: no copying, no code
/// generation, and a field the server adds is simply not read. Every label,
/// distance and date phrase a screen shows comes from these getters — the
/// app computes no date (invariant 11): `when`, `ago`, `label`, `phrase` and
/// `repeat` are the server's text, copied.
///
/// The shapes are pinned from both sides: `tests/test_app_contract.py` in the
/// server's suite writes `test/fixtures/*.json` from a live server, and
/// `test/models_test.dart` reads every getter of every fixture here.
library;

import 'api_client.dart';

// ---- readers ---------------------------------------------------------------

String _str(Json j, String k) => j[k] as String;
String? _strOr(Json j, String k) => j[k] as String?;
int _int(Json j, String k) => (j[k] as num).toInt();
int? _intOr(Json j, String k) => (j[k] as num?)?.toInt();

/// SQLite answers booleans as 0/1 in some rows and true/false in others.
bool _bool(Json j, String k) {
  final v = j[k];
  return v == true || v == 1;
}

bool? _boolOr(Json j, String k) => j[k] == null ? null : _bool(j, k);

List<Json> _list(Json j, String k) =>
    [for (final e in (j[k] as List<Object?>?) ?? const []) e as Json];

Json? _obj(Json j, String k) => j[k] as Json?;

/// `works_at` as it is read aloud.
String _words(String relation) => relation.replaceAll('_', ' ');

// ---- people and things -----------------------------------------------------

/// `{date, channel, ago}`: the last time the user talked to someone.
extension type const LastTouch(Json raw) {
  String get date => _str(raw, 'date');
  String get channel => _str(raw, 'channel');
  String get ago => _str(raw, 'ago');
}

/// What a kind is called on screen ("organisation"), in the server's words;
/// null for a person, whose name says it. An older server names only the kind.
String? _kindWord(Json raw) {
  if (raw.containsKey('kind_word')) return _strOr(raw, 'kind_word');
  final kind = _strOr(raw, 'kind');
  return kind == 'person' || kind == 'self' ? null : kind;
}

/// A row of `GET /entities`.
extension type const EntityRow(Json raw) {
  int get id => _int(raw, 'id');
  String get name => _str(raw, 'canonical_name');
  String get kind => _str(raw, 'kind');
  String? get kindWord => _kindWord(raw);
  int get facts => _intOr(raw, 'facts') ?? 0;
  int get openLoops => _intOr(raw, 'open_loops') ?? 0;
  LastTouch? get lastTouch => switch (_obj(raw, 'last_touch')) {
        final Json t => LastTouch(t),
        null => null,
      };

  /// What tells them apart ("your friend", "works at Zoho").
  String? get hint => _strOr(raw, 'hint');

  /// Put away: only on the archived shelf, or found by typing its name.
  bool get archived => _bool(raw, 'archived');

  /// You, among a circle's members; no other list has you in it.
  bool get isYou => kind == 'self';
  String get shown => isYou ? 'You' : name;

  /// Only among a circle's members: the tie that puts them in it.
  int? get edgeId => _intOr(raw, 'edge_id');

  /// Only in the `overdue` view: days past the rhythm.
  int? get overdueDays => _intOr(raw, 'overdue_days');
}

extension type const EntityPage(Json raw) {
  List<EntityRow> get entities => [for (final e in _list(raw, 'entities')) EntityRow(e)];
  int get total => _int(raw, 'total');
}

/// A candidate in a "which X did you mean?" ask: `describe_entity`'s answer.
extension type const Candidate(Json raw) {
  int get id => _int(raw, 'id');
  String get name => _str(raw, 'name');
  String get kind => _str(raw, 'kind');
  String? get kindWord => _kindWord(raw);
  String? get hint => _strOr(raw, 'hint');
}

/// A parked question: a note the server will not save until the user says
/// who a name means (invariant 3).
extension type const Reference(Json raw) {
  int get id => _int(raw, 'id');
  String get reference => _str(raw, 'reference');
  String get kind => _str(raw, 'kind');
  List<Candidate> get candidates =>
      [for (final c in _list(raw, 'candidates')) Candidate(c)];

  /// False for a role phrase ("Disha's father"): it can only be someone
  /// already known, so there is no "someone new" choice.
  bool get allowNew => _bool(raw, 'allow_new');
  bool get suspectedNew => _bool(raw, 'suspected_new');
  bool get pronoun => _bool(raw, 'pronoun');

  /// Why it asks, when a one-value fact disagrees ("works at Zoho on
  /// record — this note says Infosys").
  Json? get conflict => _obj(raw, 'conflict');

  /// The note's own words (only in `GET /references`).
  String? get transcript => _strOr(raw, 'transcript');
}

extension type const ReferencePage(Json raw) {
  List<Reference> get references =>
      [for (final r in _list(raw, 'references')) Reference(r)];
}

// ---- what a saved note wrote -------------------------------------------------

extension type const SavedFact(Json raw) {
  int get id => _int(raw, 'id');
  String get name => _str(raw, 'canonical_name');
  String get text => _str(raw, 'text');
  String? get category => _strOr(raw, 'category');
  String? get eventDate => _strOr(raw, 'event_date');
  String? get eventTime => _strOr(raw, 'event_time');
  bool get isLoop => _bool(raw, 'is_loop');
  String? get interaction => _strOr(raw, 'interaction');
}

extension type const SavedGift(Json raw) {
  String get name => _str(raw, 'canonical_name');
  String get direction => _str(raw, 'direction');
  String get item => _str(raw, 'item');
  String? get occasion => _strOr(raw, 'occasion');
}

extension type const SavedEdge(Json raw) {
  String get a => _str(raw, 'a_name');
  String get relation => _str(raw, 'relation');
  String get b => _str(raw, 'b_name');
  String get words => '${_words(relation)} $b';
}

/// Who a note was about, as the server describes them ("Disha", "your spouse").
extension type const Someone(Json raw) {
  String get name => _str(raw, 'name');
  String? get hint => _strOr(raw, 'hint');
}

extension type const SavedContact(Json raw) {
  String get name => _str(raw, 'canonical_name');
  String get channel => _str(raw, 'channel');
  String get value => _str(raw, 'value');
}

extension type const SavedAlias(Json raw) {
  String get name => _str(raw, 'canonical_name');
  String get alias => _str(raw, 'alias');
}

/// An open loop a completion in the note may have finished — offered,
/// never closed (the tap is `POST /loops/{id}/resolve`).
extension type const LoopOffer(Json raw) {
  int get factId => _int(raw, 'fact_id');
  String get text => _str(raw, 'text');
  String get name => _str(raw, 'canonical_name');
}

/// A note's answer — `POST /message` (intent note), `/notes/audio`,
/// `/references/{id}/select`, `/entities/{id}/touch`: either a receipt of
/// what was written, or a question parked before anything was.
extension type const NoteResult(Json raw) {
  int? get noteId => _intOr(raw, 'note_id');
  List<SavedFact> get facts => [for (final f in _list(raw, 'facts')) SavedFact(f)];
  List<SavedGift> get gifts => [for (final g in _list(raw, 'gifts')) SavedGift(g)];
  List<SavedEdge> get edges => [for (final e in _list(raw, 'edges')) SavedEdge(e)];
  List<SavedContact> get contacts =>
      [for (final c in _list(raw, 'contacts')) SavedContact(c)];
  List<SavedAlias> get aliases =>
      [for (final a in _list(raw, 'aliases')) SavedAlias(a)];

  /// People known only by a role until this note named them: "Disha is my wife".
  List<Someone> get named => [for (final p in _list(raw, 'named')) Someone(p)];

  /// A note that wrote nothing because all of it was on record: who it was about.
  List<Someone> get known => [for (final p in _list(raw, 'known')) Someone(p)];
  List<LoopOffer> get loopOffers =>
      [for (final o in _list(raw, 'loop_offers')) LoopOffer(o)];
  List<Reference> get pendingReferences =>
      [for (final r in _list(raw, 'pending_references')) Reference(r)];

  /// True when this answer is the first one, replayed for a retried key.
  bool get replayed => _bool(raw, 'replayed');
  int? get revisesNoteId => _intOr(raw, 'revises_note_id');

  /// What the server heard (a voice note).
  String? get transcript => _strOr(raw, 'transcript');

  /// The rhythm already set for the person a touch was logged for.
  int? get everyDays => _intOr(raw, 'every_days');

  bool get parked => pendingReferences.isNotEmpty;
  bool get wroteNothing =>
      facts.isEmpty && gifts.isEmpty && edges.isEmpty && contacts.isEmpty &&
      aliases.isEmpty && named.isEmpty;
}

/// A correction's answer: what it retracted, what it asks about.
extension type const CorrectionResult(Json raw) {
  List<SavedFact> get facts => [for (final f in _list(raw, 'facts')) SavedFact(f)];
  List<Json> get retractedFacts => _list(raw, 'retracted_facts');

  /// Names this correction took back; none from a server before v17's names.
  List<String> get removedNames =>
      [for (final n in _list(raw, 'retired_names')) _str(n, 'name')];
  List<Json> get pendingRetractions => _list(raw, 'pending_retractions');
  Json? get reattributed => _obj(raw, 'reattributed');
  String? get hint => _strOr(raw, 'hint');
  bool get replayed => _bool(raw, 'replayed');
}

extension type const QueryScope(Json raw) {
  bool get inherited => _bool(raw, 'inherited');
}

/// `POST /message`: the server classified the text (invariant 9) and this
/// is what it did. The app renders by [intent] and never re-guesses.
extension type const MessageResult(Json raw) {
  String get intent => _str(raw, 'intent');

  bool get isQuestion => intent == 'question';
  bool get isChitchat => intent == 'chitchat';
  bool get isCorrection => intent == 'correction';
  bool get isNote => intent == 'note';

  /// "Show me a picture of Arjun": whose, as it was typed.
  bool get isPhoto => intent == 'photo';
  String? get person => _strOr(raw, 'person');

  /// A question's grounded answer.
  String? get answer => _strOr(raw, 'answer');
  List<String> get people =>
      [for (final p in (raw['people'] as List<Object?>?) ?? const []) p as String];
  QueryScope? get scope => switch (_obj(raw, 'scope')) {
        final Json s => QueryScope(s),
        null => null,
      };

  /// Small talk's reply: a greeting that teaches one feature.
  String? get reply => _strOr(raw, 'reply');

  NoteResult get note => NoteResult(raw);
  CorrectionResult get correction => CorrectionResult(raw);
}

// ---- today -----------------------------------------------------------------

extension type const DueFact(Json raw) {
  int get factId => _int(raw, 'fact_id');
  String get text => _str(raw, 'text');
  String? get eventDate => _strOr(raw, 'event_date');
  String? get eventTime => _strOr(raw, 'event_time');
  bool get isLoop => _bool(raw, 'is_loop');
  int? get daysUntil => _intOr(raw, 'days_until');
  String? get recurrence => _strOr(raw, 'recurrence');
}

/// One thing worth the user's attention now — the same items the bot is
/// pushed, peeked without consuming them (`GET /due-briefings`).
extension type const DueItem(Json raw) {
  /// reminder | date | overdue | followup | suggest | meeting
  String get reason => _str(raw, 'reason');
  int get entityId => _int(raw, 'entity_id');
  String get entity => _str(raw, 'entity');

  /// The server's own headline ("60 days since you called Meera …").
  String get lead => _str(raw, 'lead');

  /// The same on a card: what or who, and the line under it. An older server
  /// words only the [lead].
  String get title => _strOr(raw, 'title') ?? entity;
  String get detail => _strOr(raw, 'detail') ?? lead;
  List<DueFact> get briefing => [for (final f in _list(raw, 'briefing')) DueFact(f)];

  /// The rhythm a suggestion offers.
  int? get everyDays => _intOr(raw, 'every_days');

  /// A suggested first message, when the server phrases one.
  String? get opener => _strOr(raw, 'opener');

  /// Only on a claimed item: what to acknowledge once it was shown.
  List<int> get ledgerIds =>
      [for (final i in (raw['ledger_ids'] as List<Object?>?) ?? const []) (i as num).toInt()];
}

extension type const DuePage(Json raw) {
  List<DueItem> get due => [for (final d in _list(raw, 'due')) DueItem(d)];

  /// Today, as the server names it ("Tue 22 Dec"); not on a claim.
  String? get label => _strOr(raw, 'label');

  /// Only on a claim: seconds until something can next be due.
  int? get nextIn => _intOr(raw, 'next_in');
}

// ---- calendar --------------------------------------------------------------

/// `{date, label, when}`: a day the server named.
extension type const DayRef(Json raw) {
  String get date => _str(raw, 'date');
  String get label => _str(raw, 'label');
  String get when => _str(raw, 'when');
}

extension type const AgendaItem(Json raw) {
  String get date => _str(raw, 'date');
  String get label => _str(raw, 'label');
  String get when => _str(raw, 'when');
  String? get time => _strOr(raw, 'time');
  String get text => _str(raw, 'text');

  /// [text] as a row's title; a server older than this app sends only the text.
  String get title => _strOr(raw, 'title') ?? text;
  String get entity => _str(raw, 'entity');
  int get entityId => _int(raw, 'entity_id');
  int get factId => _int(raw, 'fact_id');
  bool get isLoop => _bool(raw, 'is_loop');

  /// On someone's birthday, in the server's words: "turns 30" (when you said
  /// the year), what you gave them last or that nothing is noted, and what
  /// they like.
  String? get turns => _strOr(raw, 'turns');
  String? get gift => _strOr(raw, 'gift');
  String? get hint => _strOr(raw, 'hint');

  /// For a loop: done on this day. Null for anything that is not a to-do.
  bool? get done => _boolOr(raw, 'done');
  String? get recurrence => _strOr(raw, 'recurrence');

  /// The server's phrasing of the rule ("monthly on the 1st").
  String? get repeat => _strOr(raw, 'repeat');
}

/// A cell of the calendar strip: the weekday and the number, as the server
/// names them.
extension type const StripDay(Json raw) {
  String get date => _str(raw, 'date');
  String get dow => _str(raw, 'dow');
  String get num => _str(raw, 'num');
}

/// `GET /agenda`: a span of days and the links to its neighbours. The app
/// browses by following [prev]/[next] — it never adds days itself.
extension type const Agenda(Json raw) {
  String get start => _str(raw, 'start');
  String get end => _str(raw, 'end');
  int get days => _int(raw, 'days');

  /// The day a routine's done tap settles.
  String get today => _str(raw, 'today');
  String get prev => _str(raw, 'prev');
  String get next => _str(raw, 'next');
  String get label => _str(raw, 'label');
  List<AgendaItem> get items => [for (final i in _list(raw, 'items')) AgendaItem(i)];

  /// The span's first week, a cell a day; empty from an older server.
  List<StripDay> get strip => [for (final d in _list(raw, 'strip')) StripDay(d)];

  /// Done applies to a one-shot to-do, or to a routine on the server's
  /// today — the route settles the occurrence nearest today.
  bool canTick(AgendaItem i) =>
      i.isLoop && i.done == false && (i.recurrence == null || i.date == today);
}

/// A cell of a routine's strip: done | moved | missed | open | null (no
/// occurrence that day).
extension type const RoutineDay(Json raw) {
  String get date => _str(raw, 'date');
  String get label => _str(raw, 'label');
  String? get state => _strOr(raw, 'state');
}

extension type const RoutineLast(Json raw) {
  String get label => _str(raw, 'label');
  bool get done => _bool(raw, 'done');
}

extension type const Routine(Json raw) {
  int get factId => _int(raw, 'fact_id');
  String get text => _str(raw, 'text');
  String get title => _strOr(raw, 'title') ?? text;
  String? get time => _strOr(raw, 'time');
  String? get repeat => _strOr(raw, 'repeat');
  List<RoutineDay> get days => [for (final d in _list(raw, 'days')) RoutineDay(d)];
  int get done => _int(raw, 'done');
  int get due => _int(raw, 'due');
  DayRef? get next => switch (_obj(raw, 'next')) {
        final Json n => DayRef(n),
        null => null,
      };

  /// The latest time it was due, today or before; null before the first.
  RoutineLast? get last => switch (_obj(raw, 'last')) {
        final Json l => RoutineLast(l),
        null => null,
      };

  /// Today's cell is open: a done tap settles it.
  bool get openToday => days.isNotEmpty && days.last.state == 'open';
}

extension type const RoutinePage(Json raw) {
  List<Routine> get routines => [for (final r in _list(raw, 'routines')) Routine(r)];
}

// ---- a person's card -------------------------------------------------------

/// A row of `GET /facts`: a card's timeline, or the to-do list.
extension type const CardFact(Json raw) {
  int get factId => _int(raw, 'fact_id');
  int get entityId => _int(raw, 'entity_id');
  String get text => _str(raw, 'text');
  String get title => _strOr(raw, 'title') ?? text;
  String get entity => _str(raw, 'entity');
  String? get category => _strOr(raw, 'category');
  bool get isLoop => _bool(raw, 'is_loop');
  String? get eventDate => _strOr(raw, 'event_date');
  String? get eventTime => _strOr(raw, 'event_time');

  /// When, as the server names it ("Mon 28 Dec, 09:00", "monthly on the 1st").
  String? get label => _strOr(raw, 'label');

  /// The day you told it ("12 Jul", "Dec 2025").
  String? get said => _strOr(raw, 'said');
}

/// `GET /facts?open=true`: every open to-do, newest first.
extension type const TodoPage(Json raw) {
  List<CardFact> get facts => [for (final f in _list(raw, 'facts')) CardFact(f)];
  int get total => _int(raw, 'total');
  int? get nextBefore => _intOr(raw, 'next_before');
}

/// One version of a fact and the note it came from, in the user's words.
extension type const FactSource(Json raw) {
  String get text => _str(raw, 'text');
  String? get label => _strOr(raw, 'label');
  String? get words => _strOr(raw, 'words');
  String? get said => _strOr(raw, 'said');
  String? get ago => _strOr(raw, 'ago');
}

/// `GET /facts/{id}`: why the server believes a fact — its versions,
/// newest first.
extension type const FactHistory(Json raw) {
  int get factId => _int(raw, 'fact_id');
  int get entityId => _int(raw, 'entity_id');
  String get entity => _str(raw, 'entity');
  String get text => _str(raw, 'text');
  String? get label => _strOr(raw, 'label');
  bool get active => _str(raw, 'status') == 'active';
  List<FactSource> get sources => [for (final s in _list(raw, 'sources')) FactSource(s)];
}

extension type const Rhythm(Json raw) {
  int get everyDays => _int(raw, 'every_days');
  String get phrase => _str(raw, 'phrase');
  String? get circle => _strOr(raw, 'circle');
}

extension type const Contact(Json raw) {
  String get channel => _str(raw, 'channel');
  String get value => _str(raw, 'value');
}

extension type const Gift(Json raw) {
  String get direction => _str(raw, 'direction');
  String get item => _str(raw, 'item');
  String? get occasion => _strOr(raw, 'occasion');
}

extension type const ProfileFact(Json raw) {
  int get factId => _int(raw, 'fact_id');
  String get category => _str(raw, 'category');
  String get text => _str(raw, 'text');
}

extension type const ProfileTie(Json raw) {
  String get relation => _str(raw, 'relation');
  String get relationWords => _words(relation);
  int get entityId => _int(raw, 'entity_id');
  String get name => _str(raw, 'name');
  String get kind => _str(raw, 'kind');

  /// What they are to you ("your spouse", "where you work").
  String get hint => _strOr(raw, 'hint') ?? relationWords;

  /// `out` = "you (relation) them", `in` = "they (relation) you".
  String get direction => _str(raw, 'direction');
}

extension type const PatternTop(Json raw) {
  int get entityId => _int(raw, 'entity_id');
  String get name => _str(raw, 'name');
  int get days => _int(raw, 'days');
}

extension type const Pattern(Json raw) {
  int get days => _int(raw, 'days');
  int get people => _int(raw, 'people');
  int get touches => _int(raw, 'touches');
  Map<String, int> get channels => {
        for (final e in ((raw['channels'] as Json?) ?? const {}).entries)
          e.key: (e.value as num).toInt(),
      };
  List<PatternTop> get top => [for (final t in _list(raw, 'top')) PatternTop(t)];
}

extension type const Slipping(Json raw) {
  int get entityId => _int(raw, 'entity_id');
  String get name => _str(raw, 'name');
  int get days => _int(raw, 'days');
  String get phrase => _str(raw, 'phrase');
}

/// The note-taker as the graph knows them (only on your own card).
extension type const Profile(Json raw) {
  List<ProfileFact> get about => [for (final f in _list(raw, 'about')) ProfileFact(f)];
  List<ProfileTie> get relationships =>
      [for (final r in _list(raw, 'relationships')) ProfileTie(r)];
  Pattern get pattern => Pattern(raw['pattern'] as Json);
  List<Slipping> get slipping => [for (final s in _list(raw, 'slipping')) Slipping(s)];
}

/// The opt-in model-phrased summary; each sentence cites its sources.
extension type const Summary(Json raw) {
  List<String> get sentences => [
        for (final s in _list(raw, 'sentences')) _str(s, 'text'),
      ];
}

/// `GET /facts?entity_id=` (or `?person=me`): one person's card. A name
/// two people share answers [ambiguous] instead, with no facts.
/// `PUT /entities/{id}/name`. Not [renamed]: nothing was written, and
/// [candidates] already go by that name — the same one, or another?
extension type const RenameResult(Json raw) {
  bool get renamed => _bool(raw, 'renamed');
  Someone get entity => Someone(raw['entity']! as Json);
  List<Candidate> get candidates =>
      [for (final c in _list(raw, 'candidates')) Candidate(c)];
}

/// `PUT /entities/{id}/archived`.
extension type const ArchiveResult(Json raw) {
  String get name => _str(raw, 'name');
  bool get archived => _bool(raw, 'archived');
}

/// `POST /forget-entity/{id}`.
extension type const ForgetResult(Json raw) {
  String get name => _str(raw, 'name');
}

/// A circle someone is in; [edgeId] takes them out of it.
extension type const InCircle(Json raw) {
  int get entityId => _int(raw, 'entity_id');
  String get name => _str(raw, 'name');
  int get edgeId => _int(raw, 'edge_id');
}

/// One photo of someone or something; the picture itself is
/// `RelationApi.photo`.
extension type const Photo(Json raw) {
  int get id => _int(raw, 'media_id');
  String? get caption => _strOr(raw, 'caption');

  /// The day it was kept, as the server writes it ("12 Jul").
  String get said => _str(raw, 'said');
}

/// `GET /media/{name}`: someone's photos, or which one of that name.
extension type const PhotoPage(Json raw) {
  String get person => _str(raw, 'person');
  int? get entityId => _intOr(raw, 'entity_id');
  List<Photo> get photos => [for (final p in _list(raw, 'media')) Photo(p)];
  List<Candidate> get candidates => [
        for (final c in _list(_obj(raw, 'ambiguous') ?? const {}, 'candidates')) Candidate(c),
      ];
}

extension type const PersonCard(Json raw) {
  Json? get ambiguous => _obj(raw, 'ambiguous');
  List<Candidate> get ambiguousCandidates => [
        for (final c in _list(ambiguous ?? const {}, 'candidates')) Candidate(c),
      ];

  int get entityId => _int(raw, 'entity_id');
  String get name => _str(raw, 'name');
  String get kind => _str(raw, 'kind');
  String? get kindWord => _kindWord(raw);
  bool get archived => _bool(raw, 'archived');

  /// Who they are in a few words ("works at Zoho"); null for you.
  String? get hint => _strOr(raw, 'hint');

  /// Their other names: a nickname, an old spelling, "my doctor".
  List<String> get also => [for (final n in raw['also']! as List<Object?>) n! as String];

  /// Someone you call, meet or message: a person, never a company or a place.
  bool get touchable => _bool(raw, 'touchable');

  /// Takes a keep-in-touch rhythm: a person, or a circle of them.
  bool get rhythmic => _bool(raw, 'rhythmic');

  /// The top-3 briefing, as fact ids into [facts] (invariant 4).
  List<int> get briefing =>
      [for (final b in (raw['briefing'] as List<Object?>?) ?? const []) (b as num).toInt()];
  List<CardFact> get facts => [for (final f in _list(raw, 'facts')) CardFact(f)];

  /// Keyset paging: pass as `before` for the next page; null at the end.
  int? get nextBefore => _intOr(raw, 'next_before');
  int? get everyDays => _intOr(raw, 'every_days');
  List<InCircle> get circles => [for (final c in _list(raw, 'circles')) InCircle(c)];
  Rhythm? get rhythm => switch (_obj(raw, 'rhythm')) {
        final Json r => Rhythm(r),
        null => null,
      };
  LastTouch? get lastTouch => switch (_obj(raw, 'last_touch')) {
        final Json t => LastTouch(t),
        null => null,
      };
  List<Contact> get contacts => [for (final c in _list(raw, 'contacts')) Contact(c)];
  List<Gift> get gifts => [for (final g in _list(raw, 'gifts')) Gift(g)];

  /// Newest first.
  List<Photo> get photos => [for (final p in _list(raw, 'photos')) Photo(p)];
  Profile? get profile => switch (_obj(raw, 'profile')) {
        final Json p => Profile(p),
        null => null,
      };
  Summary? get summary => switch (_obj(raw, 'summary')) {
        final Json s => Summary(s),
        null => null,
      };

  List<CardFact> get briefingFacts {
    final byId = {for (final f in facts) f.factId: f};
    return [for (final id in briefing) ?byId[id]];
  }
}

extension type const GraphNode(Json raw) {
  int get id => _int(raw, 'id');
  String get name => _str(raw, 'name');
  String get kind => _str(raw, 'kind');
  bool get isYou => kind == 'self';
  String get shown => isYou ? 'You' : name;

  /// What tells them apart ("works at Zoho"); null for you.
  String? get hint => _strOr(raw, 'hint');
}

/// One step of the way from you to someone: who, and what they are to the
/// one before ("friend", "workplace").
extension type const GraphStep(Json raw) {
  int get id => _int(raw, 'id');
  String get name => _str(raw, 'name');
  String get relation => _str(raw, 'relation');
}

extension type const GraphEdge(Json raw) {
  int get edgeId => _int(raw, 'edge_id');
  int get a => _int(raw, 'a');
  int get b => _int(raw, 'b');
  String get aName => _str(raw, 'a_name');
  String get bName => _str(raw, 'b_name');
  String get relation => _str(raw, 'relation');
  String get relationWords => _words(relation);

  /// What each end is to the other ("parent" / "child").
  String get aIs => _strOr(raw, 'a_is') ?? relationWords;
  String get bIs => _strOr(raw, 'b_is') ?? relationWords;
}

extension type const Graph(Json raw) {
  List<GraphNode> get nodes => [for (final n in _list(raw, 'nodes')) GraphNode(n)];
  List<GraphEdge> get edges => [for (final e in _list(raw, 'edges')) GraphEdge(e)];

  /// The ways from you to the one asked about, shortest first; none for
  /// yourself, and when nothing connects you. (A server older than this app
  /// says only the first, as `path`.)
  List<List<GraphStep>> get paths => [
        for (final way in raw['paths'] as List? ?? [?raw['path']])
          [for (final s in way as List) GraphStep(s as Json)],
      ];

  /// There are other ways than these.
  bool get morePaths => raw['more_paths'] == true;

  /// Some ties are left out.
  bool get more => _bool(raw, 'more');
}

// ---- your own words --------------------------------------------------------

extension type const NoteHit(Json raw) {
  int get id => _int(raw, 'id');
  String get snippet => _str(raw, 'snippet');
  String get ago => _str(raw, 'ago');
}

extension type const NotesPage(Json raw) {
  List<NoteHit> get notes => [for (final n in _list(raw, 'notes')) NoteHit(n)];
  bool get more => _bool(raw, 'more');
}

// ---- the week behind -------------------------------------------------------

extension type const RecapPerson(Json raw) {
  int get entityId => _int(raw, 'entity_id');
  String get name => _str(raw, 'name');

  /// Only among the names learned: the other name.
  String? get alias => _strOr(raw, 'alias');
}

/// `GET /recap`: the last days as the graph kept them, counted by the server.
extension type const Recap(Json raw) {
  String get label => _str(raw, 'label');
  int get people => _int(raw, 'people');
  int get facts => _int(raw, 'facts');
  int get newFacts => _int(raw, 'new_facts');
  int get newPeopleCount => _int(raw['new_people'] as Json, 'count');
  List<RecapPerson> get newPeople =>
      [for (final p in _list(raw['new_people'] as Json, 'people')) RecapPerson(p)];
  List<RecapPerson> get names => [for (final n in _list(raw, 'names')) RecapPerson(n)];
  int get asked => _int(raw, 'asked');
  int get askedBefore => _int(raw, 'asked_before');
  int get done => _int(raw, 'done');
  int get missed => _int(raw, 'missed');
  int get catchUps => _int(raw['catch_ups'] as Json, 'count');
  int get caughtUpWith => _int(raw['catch_ups'] as Json, 'people');
}

// ---- imports ---------------------------------------------------------------

/// One side of a "same person?" question.
extension type const SameSide(Json raw) {
  int get id => _int(raw, 'id');
  String get name => _str(raw, 'name');
  String? get hint => _strOr(raw, 'hint');
  List<String> get contacts =>
      [for (final c in (raw['contacts'] as List<Object?>?) ?? const []) c as String];
}

/// Two people an import could not tell apart — or could not join.
extension type const SamePerson(Json raw) {
  int get id => _int(raw, 'id');
  SameSide get a => SameSide(raw['a'] as Json);
  SameSide get b => SameSide(raw['b'] as Json);

  /// They share a phone number or an email; otherwise only a name.
  bool get shareContact => _str(raw, 'reason') == 'identifier';
}

extension type const SamePersonPage(Json raw) {
  List<SamePerson> get questions => [for (final q in _list(raw, 'questions')) SamePerson(q)];
  int get total => _int(raw, 'total');
}

/// What an import added. Only the keys its kind has are set.
extension type const ImportResult(Json raw) {
  int get people => _count(raw, 'created');
  int get known => _count(raw, 'merged');

  /// Pairs it could not decide (`GET /same-person` holds them).
  int get unsure => _count(raw, 'needs_review');
  int? get events => _intOr(raw, 'events');

  /// A chat's: the days you talked that were not logged yet.
  int? get days => _intOr(raw, 'days');
  String? get name => _strOr(raw, 'name');
  List<Candidate> get ambiguous => [
        for (final c in _list(_obj(raw, 'ambiguous') ?? const {}, 'candidates')) Candidate(c),
      ];
}

int _count(Json j, String k) => ((j[k] as List<Object?>?) ?? const []).length;

// ---- one-tap writes --------------------------------------------------------

extension type const CadenceResult(Json raw) {
  int? get everyDays => _intOr(raw, 'every_days');
  String? get phrase => _strOr(raw, 'phrase');
}

extension type const ResolveResult(Json raw) {
  int get resolved => _int(raw, 'resolved');

  /// Set for a routine: done this time, it comes back.
  String? get repeats => _strOr(raw, 'repeats');
}

// ---- sessions --------------------------------------------------------------

extension type const DeviceSession(Json raw) {
  int get id => _int(raw, 'id');
  String get device => _str(raw, 'device');
  String get provider => _str(raw, 'provider');

  /// "just now", "3d ago": the server's phrase.
  String get active => _str(raw, 'active');
  bool get current => _bool(raw, 'current');
}

extension type const SessionPage(Json raw) {
  List<DeviceSession> get sessions =>
      [for (final s in _list(raw, 'sessions')) DeviceSession(s)];

  /// Every sign-in that opens this account ("google", "telegram").
  List<String> get providers =>
      [for (final p in (raw['providers'] as List<Object?>?) ?? const []) p as String];
}

extension type const LinkCode(Json raw) {
  String get code => _str(raw, 'code');

  /// Four digits both screens show: the user checks they match.
  String get match => _str(raw, 'match');
  int get expiresIn => _int(raw, 'expires_in');
}
