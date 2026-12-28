// The app's half of the contract pinned by the server's
// tests/test_app_contract.py: every fixture there is a real server answer,
// and every getter the app reads is read here. A renamed field or a changed
// type fails this test (a cast error), not a user's screen.
import 'package:flutter_test/flutter_test.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/models.dart';

import 'support.dart';

Object? _note(NoteResult n) => [
      n.noteId, n.replayed, n.revisesNoteId, n.transcript, n.everyDays, n.parked,
      n.wroteNothing,
      for (final f in n.facts)
        [f.id, f.name, f.text, f.category, f.eventDate, f.eventTime, f.isLoop, f.interaction],
      for (final g in n.gifts) [g.name, g.direction, g.item, g.occasion],
      for (final e in n.edges) [e.a, e.relation, e.b],
      for (final c in n.contacts) [c.name, c.channel, c.value],
      for (final a in n.aliases) [a.name, a.alias],
      for (final p in [...n.named, ...n.known]) [p.name, p.hint],
      for (final o in n.loopOffers) [o.factId, o.text, o.name],
      for (final r in n.pendingReferences) _ref(r),
    ];

Object? _ref(Reference r) => [
      r.id, r.reference, r.kind, r.allowNew, r.suspectedNew, r.pronoun, r.conflict,
      r.transcript,
      for (final c in r.candidates) [c.id, c.name, c.kind, c.kindWord, c.hint],
    ];

Object? _graph(Graph g) => [
      g.more,
      for (final n in g.nodes) [n.id, n.name, n.kind, n.isYou, n.shown, n.hint],
      for (final e in g.edges) [e.edgeId, e.a, e.b, e.aName, e.bName, e.relation, e.relationWords,
        e.aIs, e.bIs],
      g.morePaths,
      for (final way in g.paths) [for (final s in way) [s.id, s.name, s.relation]],
    ];

Object? _agenda(Agenda a) => [
      a.start, a.end, a.days, a.today, a.prev, a.next, a.label,
      for (final d in a.strip) [d.date, d.dow, d.num],
      for (final i in a.items)
        [i.date, i.label, i.when, i.time, i.text, i.entity, i.entityId, i.factId, i.isLoop,
          i.done, i.recurrence, i.repeat, i.title, i.turns, i.gift, i.hint],
    ];

Object? _fact(CardFact f) => [f.factId, f.entityId, f.text, f.entity, f.category, f.isLoop,
      f.eventDate, f.eventTime, f.label, f.title, f.said];

Object? _renamed(RenameResult r) => [
      r.renamed, r.entity.name, r.entity.hint,
      for (final c in r.candidates) [c.id, c.name, c.kind, c.kindWord, c.hint],
    ];

Object? _card(PersonCard c) => [
      c.entityId, c.name, c.kind, c.kindWord, c.hint, c.also, c.archived, c.touchable, c.rhythmic, c.briefing, c.nextBefore, c.everyDays,
      c.ambiguous, c.briefingFacts.length,
      c.rhythm?.everyDays, c.rhythm?.phrase, c.rhythm?.circle,
      c.lastTouch?.date, c.lastTouch?.channel, c.lastTouch?.ago,
      for (final f in c.facts)
        [f.factId, f.text, f.entity, f.category, f.isLoop, f.eventDate, f.eventTime],
      for (final x in c.circles) [x.entityId, x.name, x.edgeId],
      for (final x in c.contacts) [x.channel, x.value],
      for (final g in c.gifts) [g.direction, g.item, g.occasion],
      if (c.profile case final p?) [
        for (final f in p.about) [f.factId, f.category, f.text],
        for (final r in p.relationships) [r.relation, r.entityId, r.name, r.kind, r.direction, r.hint],
        p.pattern.days, p.pattern.people, p.pattern.touches, p.pattern.channels,
        for (final t in p.pattern.top) [t.entityId, t.name, t.days],
        for (final s in p.slipping) [s.entityId, s.name, s.days, s.phrase],
      ],
      c.summary?.sentences,
    ];

Object? _entities(EntityPage p) => [
      p.total,
      for (final e in p.entities)
        [e.id, e.name, e.kind, e.kindWord, e.facts, e.openLoops, e.overdueDays, e.hint, e.archived, e.edgeId, e.isYou, e.shown,
          e.lastTouch?.date, e.lastTouch?.channel, e.lastTouch?.ago],
    ];

/// Every fixture, read through the view the app reads it with.
final Map<String, Object? Function(Json)> readers = {
  'sign_in': (j) => [j['session_id'], j['access_token'], j['refresh_token'], j['expires_in']],
  'message_note': (j) => [MessageResult(j).intent, _note(MessageResult(j).note)],
  'message_parked': (j) => _note(MessageResult(j).note),
  'message_named': (j) => _note(MessageResult(j).note),
  'message_known': (j) => _note(MessageResult(j).note),
  'message_done': (j) => _note(MessageResult(j).note),
  'select_reference': (j) => _note(NoteResult(j)),
  'touch': (j) => _note(NoteResult(j)),
  'references': (j) => [for (final r in ReferencePage(j).references) _ref(r)],
  'message_question': (j) {
    final m = MessageResult(j);
    return [m.isQuestion, m.answer, m.people, m.scope?.inherited];
  },
  'message_chitchat': (j) => [MessageResult(j).isChitchat, MessageResult(j).reply],
  'due_briefings': (j) => [
        DuePage(j).label,
        for (final d in DuePage(j).due)
          [d.reason, d.entityId, d.entity, d.lead, d.title, d.detail, d.everyDays, d.opener,
            for (final f in d.briefing)
              [f.factId, f.text, f.eventDate, f.eventTime, f.isLoop, f.daysUntil, f.recurrence]],
      ],
  'claim': (j) => [DuePage(j).nextIn, for (final d in DuePage(j).due) d.ledgerIds],
  'ack': (j) => j,
  'push_app': (j) => j['on'],
  'same_person': (j) => [
        SamePersonPage(j).total,
        for (final q in SamePersonPage(j).questions) [
          q.id, q.shareContact,
          for (final s in [q.a, q.b]) [s.id, s.name, s.hint, s.contacts],
        ],
      ],
  'same_person_answer': (j) => [j['same'], j['entity_id'], j['name']],
  'import_contacts': (j) => [ImportResult(j).people, ImportResult(j).known, ImportResult(j).unsure],
  'recap': (j) {
    final r = Recap(j);
    return [
      r.label, r.people, r.facts, r.newFacts, r.newPeopleCount, r.asked, r.askedBefore,
      r.done, r.missed, r.catchUps, r.caughtUpWith,
      for (final p in [...r.newPeople, ...r.names]) [p.entityId, p.name, p.alias],
    ];
  },
  'entities': (j) => _entities(EntityPage(j)),
  'entities_overdue': (j) => _entities(EntityPage(j)),
  'entities_archived': (j) => _entities(EntityPage(j)),
  'archive': (j) => [ArchiveResult(j).name, ArchiveResult(j).archived],
  'forget_entity': (j) => ForgetResult(j).name,
  'card': (j) => _card(PersonCard(j)),
  'card_org': (j) => _card(PersonCard(j)),
  'card_me': (j) => _card(PersonCard(j)),
  'rename': (j) => _renamed(RenameResult(j)),
  'rename_taken': (j) => _renamed(RenameResult(j)),
  'photos': (j) => _photos(PhotoPage(j)),
  'photo_added': (j) => (j['media_id']! as int, j['entity_id']! as int),
  'photo_forgotten': (j) => j['forgotten']! as int,
  'message_photo': (j) => [MessageResult(j).isPhoto, MessageResult(j).person!],
  'graph': (j) => _graph(Graph(j)),
  'graph_me': (j) => _graph(Graph(j)),
  'graph_far': (j) => _graph(Graph(j)),
  'circle_joined': (j) => _note(NoteResult(j)),
  'circle_members': (j) => _entities(EntityPage(j)),
  'circle_left': (j) => j['forgotten'],
  'card_in_circle': (j) => _card(PersonCard(j)),
  'circles': (j) => _entities(EntityPage(j)),
  'todos': (j) => [
        TodoPage(j).total, TodoPage(j).nextBefore,
        for (final f in TodoPage(j).facts) _fact(f),
      ],
  'fact_history': (j) {
    final h = FactHistory(j);
    return [
      h.factId, h.entityId, h.entity, h.text, h.label, h.active,
      for (final s in h.sources) [s.text, s.label, s.words, s.said, s.ago],
    ];
  },
  'message_correction': (j) {
    final c = MessageResult(j).correction;
    return [MessageResult(j).isCorrection, c.removedNames, c.hint, c.replayed,
      c.retractedFacts, c.pendingRetractions, c.reattributed];
  },
  'agenda_month': (j) => _agenda(Agenda(j)),
  'agenda': (j) => _agenda(Agenda(j)),
  'routines': (j) => [
        for (final r in RoutinePage(j).routines)
          [r.factId, r.text, r.title, r.last?.label, r.last?.done, r.time, r.repeat, r.done, r.due, r.openToday,
            r.next?.date, r.next?.label, r.next?.when,
            for (final d in r.days) [d.date, d.label, d.state]],
      ],
  'notes_search': (j) => [
        NotesPage(j).more,
        for (final n in NotesPage(j).notes) [n.id, n.snippet, n.ago],
      ],
  'cadence': (j) => [CadenceResult(j).everyDays, CadenceResult(j).phrase],
  'quiet': (j) => [j['entity_id'], j['until']],
  'snooze': (j) => [j['fact_id'], j['event_date'], j['event_time']],
  'resolve': (j) => [ResolveResult(j).resolved, ResolveResult(j).repeats],
  'auth_sessions': (j) => [
        SessionPage(j).providers,
        for (final s in SessionPage(j).sessions) [s.id, s.device, s.provider, s.active, s.current],
      ],
  'auth_link': (j) => [LinkCode(j).code, LinkCode(j).match, LinkCode(j).expiresIn],
};

Object _photos(PhotoPage p) => [
      p.person, p.entityId, p.candidates.length,
      for (final x in p.photos) (x.id, x.caption, x.said),
    ];

void main() {
  test('every fixture has a reader, and every reader a fixture', () {
    expect(readers.keys.toList()..sort(), fixtureNames());
  });

  for (final name in fixtureNames()) {
    test('the app reads $name as the server writes it', () {
      expect(() => readers[name]!(fixture(name)), returnsNormally);
    });
  }

  test('a fixture reaches the states the screens draw', () {
    final parked = MessageResult(fixture('message_parked')).note;
    expect(parked.parked, isTrue);
    expect(parked.pendingReferences.single.candidates, isNotEmpty);
    expect(MessageResult(fixture('message_done')).note.loopOffers, isNotEmpty);
    final card = PersonCard(fixture('card'));
    expect(card.briefingFacts.map((f) => f.factId), card.briefing);
    expect(PersonCard(fixture('card_me')).profile, isNotNull);
    expect(RoutinePage(fixture('routines')).routines.any((r) => r.openToday), isTrue);
  });

  test('a 0/1 flag and a true/false flag read the same', () {
    expect(SavedFact(const {'is_loop': 1}).isLoop, isTrue);
    expect(SavedFact(const {'is_loop': 0}).isLoop, isFalse);
    expect(CardFact(const {'is_loop': true}).isLoop, isTrue);
  });
}
