import 'dart:async';

import '../core/api/api_client.dart';
import '../core/api/errors.dart';
import '../core/api/models.dart';
import '../core/api/relation_api.dart';
import '../core/outbox/outbox.dart';
import '../core/today.dart';

/// Builds one reply (`reply_*.json`) for the request being answered.
typedef Reply = Json Function(
  String status, {
  String? message,
  List<String> lines,
  List<Json> offers,
  Json? question,
  String? answer,
  List<Json> entries,
});

/// The phone's half of the watch protocol (`apps/protocol`): a request from
/// the watch becomes the same call the phone's own screens make — through
/// the same [RelationApi] and the same [Outbox] — and its answer becomes a
/// reply the watch renders as is. The watch decides nothing and holds no
/// credential; this class adds no behaviour of its own beyond translating.
class WearRelay {
  WearRelay({required this.api, required this.outbox});

  final RelationApi api;
  final Outbox outbox;

  static const protocol = 1;

  /// One request in, one reply out (never throws: every failure is a status).
  Future<Json> handle(Json request) async {
    final id = request['id'] as String? ?? '';
    Json reply(
      String status, {
      String? message,
      List<String> lines = const [],
      List<Json> offers = const [],
      Json? question,
      String? answer,
      List<Json> entries = const [],
    }) => {
      'id': id,
      'status': status,
      'message': message,
      'lines': lines,
      'offers': offers,
      'question': question,
      'answer': answer,
      'entries': entries,
    };
    try {
      switch (request['op']) {
        case 'say':
          final text = (request['text'] as String? ?? '').trim();
          if (text.isEmpty) {
            return reply('refused', message: 'I did not catch that.');
          }
          return switch (await outbox.submit(Capture(text, key: id))) {
            Delivered(:final answer) => _result(MessageResult(answer), reply),
            Waiting(reason: LimitReached(:final message)) =>
              reply('kept', message: '$message. Kept on your phone.'),
            Waiting() => reply(
              'kept',
              message:
                  'Kept on your phone — it goes out when you are back online.',
            ),
            Undeliverable(:final message) => reply('refused', message: message),
          };
        case 'select':
          final note = await api.selectReference(
            _int(request, 'reference_id'),
            (request['candidate_id'] as num?)?.toInt(),
          );
          return _note(note, reply);
        case 'touch':
          return _note(
            await api.touch(
              _int(request, 'entity_id'),
              request['channel'] as String,
              key: id,
            ),
            reply,
          );
        case 'done':
          await api.resolveLoop(
            _int(request, 'fact_id'),
            series: request['series'] == true,
          );
          return reply(
            'done',
            message: request['series'] == true ? 'Stopped repeating' : 'Done!',
          );
        case 'snooze':
          await api.snoozeFact(
            _int(request, 'fact_id'),
            request['by'] as String,
          );
          return reply(
            'done',
            message: request['by'] == '1h' ? 'In an hour' : 'Tomorrow',
          );
        case 'quiet':
          await api.quiet(_int(request, 'entity_id'), _int(request, 'days'));
          return reply('done', message: 'Not this week');
        case 'show':
          return await _show(request['what'] as String? ?? '', reply);
        case 'card':
          return await _card(_int(request, 'entity_id'), reply);
        case 'refresh':
          return reply('done');
        default:
          return reply(
            'refused',
            message: 'This phone app is older than the watch app.',
          );
      }
    } on SignedOut {
      return reply(
        'signed_out',
        message: 'Open relationOs on your phone to sign in.',
      );
    } on ApiException catch (e) {
      return e.transient
          ? reply(
              'offline',
              message: "I can't reach your server right now — try again in a moment.",
            )
          : reply('refused', message: e.message);
    }
  }

  /// Today, cut to the wrist (`today.json`).
  Future<Json> today({required bool signedIn}) async {
    if (!signedIn) {
      return {
        'version': protocol,
        'signed_in': false,
        'waiting': outbox.waiting.length,
        'questions': <Json>[],
        'items': <Json>[],
      };
    }
    final DuePage due;
    final ReferencePage refs;
    try {
      (due, refs) = await (api.due(), api.references()).wait;
    } on ParallelWaitError<
      (DuePage?, ReferencePage?),
      (AsyncError?, AsyncError?)
    > catch (e) {
      // both reads ran at once; the caller sees the failure as itself
      final error = e.errors.$1 ?? e.errors.$2!;
      Error.throwWithStackTrace(error.error, error.stackTrace);
    }
    final d = TodayDigest(due.due);
    Json item(String kind, DueItem i, {bool withFact = false}) {
      final first = i.briefing.firstOrNull;
      return {
        'kind': kind,
        'entity_id': i.entity == 'me' ? null : i.entityId,
        'entity': i.entity,
        'lead': i.lead,
        'lines': [for (final f in i.briefing) f.text],
        'fact_id': withFact ? first?.factId : null,
        'repeats': withFact && first?.recurrence != null,
      };
    }

    return {
      'version': protocol,
      'signed_in': true,
      'waiting': outbox.waiting.length,
      'questions': [for (final r in refs.references.take(3)) _question(r)],
      'items': [
        for (final i in d.meetings) item('meeting', i),
        for (final i in d.reminders) item('reminder', i, withFact: true),
        for (final i in d.reach) item('reach', i),
        for (final i in d.dated) item('date', i),
        for (final i in d.ideas) item('suggest', i),
      ],
    };
  }

  /// A wrist's worth of a list the phone has a screen for.
  static const _rows = 12;

  Future<Json> _show(String what, Reply reply) async {
    Json offer(int factId, String text) => {'fact_id': factId, 'text': text};
    switch (what) {
      case 'todos':
        final page = await api.todos(limit: _rows);
        return reply(
          'done',
          message: page.total == 0 ? 'Nothing open' : '${page.total} open',
          offers: [
            for (final f in page.facts)
              offer(f.factId, [f.text, if (f.entity != 'me') f.entity].join(' · ')),
          ],
        );
      case 'week':
        final week = await api.agenda();
        return reply(
          'done',
          message: week.items.isEmpty ? 'A quiet week' : week.label,
          lines: [
            for (final i in week.items.take(_rows))
              [
                i.label, ?i.time, i.text, if (i.entity != 'me') i.entity,
                if (i.done == true) '✓',
              ].join(' · '),
          ],
          offers: [
            for (final i in week.items.take(_rows))
              if (week.canTick(i)) offer(i.factId, i.text),
          ],
        );
      case 'routines':
        final routines = (await api.routines()).routines.take(_rows);
        return reply(
          'done',
          message: routines.isEmpty ? 'No routines yet' : 'Your routines',
          lines: [
            for (final r in routines) '${r.text} · ${r.done} of ${r.due}',
          ],
          offers: [
            for (final r in routines)
              if (r.openToday) offer(r.factId, r.text),
          ],
        );
      case 'people':
        // Whoever you talked to lately is who the wrist is asked about.
        final recent = await api.entities(kind: 'person', view: 'recent', limit: _rows);
        final page = recent.entities.isNotEmpty ? recent
            : await api.entities(kind: 'person', limit: _rows);
        return reply('done', message: page.entities.isEmpty ? 'No one yet' : 'People',
            entries: _entries(page));
      case 'things':
        final page = await api.entities(kind: 'thing', limit: _rows);
        return reply('done', message: page.entities.isEmpty ? 'No things yet' : 'Things',
            entries: _entries(page));
      default:
        return reply('refused', message: 'This phone app is older than the watch app.');
    }
  }

  static List<Json> _entries(EntityPage page) =>
      [for (final e in page.entities) {'entity_id': e.id, 'text': e.name}];

  /// Someone's page, cut to the wrist: what the phone's person screen opens with.
  Future<Json> _card(int entityId, Reply reply) async {
    final card = await api.card(entityId);
    // A thing is its ties: who recommended it, whose it is, where it lies.
    final ties = card.kind == 'thing' ? (await api.graph(entityId)).edges : const <GraphEdge>[];
    final touch = card.lastTouch;
    // The briefing first; a thing has none, so its newest facts stand in.
    final facts = card.briefing.isNotEmpty ? card.briefingFacts : card.facts.take(3);
    String line(CardFact f) => [f.text, ?f.label].join(' · ');
    return reply(
      'done',
      message: card.name,
      lines: [
        for (final e in ties.take(_rows)) '${e.aName} ${e.relationWords} ${e.bName}',
        for (final f in facts) if (!f.isLoop) line(f),
        if (touch != null) 'last ${touch.channel} ${touch.ago}',
        if (card.rhythm case final r?) 'in touch ${r.phrase}',
        for (final c in card.contacts) '${c.channel} ${c.value}',
      ],
      offers: [
        for (final f in card.facts.where((f) => f.isLoop).take(_rows))
          {'fact_id': f.factId, 'text': line(f)},
      ],
    );
  }

  static int _int(Json j, String k) => (j[k] as num).toInt();

  static Json _question(Reference r) => {
    'reference_id': r.id,
    'reference': r.reference,
    'transcript': r.transcript,
    'allow_new': r.allowNew,
    'candidates': [
      for (final c in r.candidates)
        {'id': c.id, 'name': c.name, 'hint': c.hint},
    ],
  };

  Json _result(MessageResult m, Reply reply) {
    if (m.isQuestion) return reply('done', answer: m.answer);
    if (m.isChitchat) return reply('done', answer: m.reply);
    if (m.isCorrection) {
      final c = m.correction;
      return reply(
        'done',
        message: c.hint ?? 'Fixed!',
        lines: [
          if (c.removedNames.isNotEmpty) 'Removed: ${c.removedNames.join(', ')}',
          for (final f in c.facts) '${f.name} · ${f.text}',
        ],
      );
    }
    return _note(m.note, reply);
  }

  Json _note(NoteResult n, Reply reply) {
    if (n.parked) {
      final r = n.pendingReferences.first;
      return reply(
        'ask',
        message: 'Which ${r.reference} did you mean?',
        question: _question(r),
      );
    }
    String who(Someone p) => [p.name, ?p.hint].join(' · ');
    if (n.wroteNothing && n.known.isNotEmpty) {
      return reply('done', message: 'I already have that',
          lines: [for (final p in n.known) who(p)]);
    }
    if (n.wroteNothing) {
      return reply('done', message: 'Nothing worth saving from that.');
    }
    return reply(
      'done',
      message: n.replayed ? 'Already saved' : 'Saved!',
      lines: [
        for (final f in n.facts) '${f.name} · ${f.text}',
        for (final g in n.gifts) '${g.name} · ${g.direction} ${g.item}',
        for (final p in n.named) who(p),
        for (final e in n.edges) '${e.a} ${e.words}',
        for (final c in n.contacts) '${c.name} · ${c.channel} ${c.value}',
      ],
      offers: [
        for (final o in n.loopOffers)
          {'fact_id': o.factId, 'text': '${o.text} · ${o.name}'},
      ],
    );
  }
}
