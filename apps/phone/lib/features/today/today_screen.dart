import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/outbox/outbox.dart';
import '../../core/today.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../calendar/routines_screen.dart';
import '../calendar/upcoming_screen.dart';
import '../calendar/week_screen.dart';
import '../people/person_screen.dart';
import '../review/review_screen.dart';
import '../you/phone_settings.dart';
import 'actions.dart';
import 'todos_screen.dart';
import 'welcome.dart';

/// Today: what needs the user now — the same items the bot is pushed
/// (`GET /due-briefings`, a peek that consumes nothing), grouped the way the
/// design groups them, plus the questions waiting and the outbox.
class TodayScreen extends StatelessWidget {
  const TodayScreen({super.key});

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Loader<(DuePage, ReferencePage, bool)>(
      load: () async {
        final (due, questions) = (await api.due(), await api.references());
        // Nothing due and nothing asked: a quiet day, or a first day?
        final isNew = due.due.isEmpty && questions.references.isEmpty &&
            (await api.entities(limit: 1)).total == 0;
        return (due, questions, isNew);
      },
      builder: (context, data, _) =>
          _Today(due: data.$1.due, questions: data.$2.references, isNew: data.$3),
    );
  }
}

class _Today extends StatefulWidget {
  const _Today({required this.due, required this.questions, required this.isNew});

  final List<DueItem> due;
  final List<Reference> questions;

  /// Nobody told about yet.
  final bool isNew;

  @override
  State<_Today> createState() => _TodayState();
}

class _TodayState extends State<_Today> {
  /// Ideas the user said no to here; the server offers each once anyway.
  final Set<int> _declined = {};

  String get _greeting {
    final hour = TimeOfDay.now().hour;
    return hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
  }

  @override
  Widget build(BuildContext context) {
    if (widget.isNew) {
      return ListView(
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.fromLTRB(16, 24, 16, 120),
        children: const [_OutboxBanner(), Welcome()],
      );
    }
    final today = TodayDigest(widget.due);
    final meetings = today.meetings, reminders = today.reminders, reach = today.reach;
    final ideas = [for (final i in today.ideas) if (!_declined.contains(i.entityId)) i];
    final dated = today.dated;
    final count = today.count;

    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 12, 16, 120),
      children: [
        Row(children: [
          Pip(mood: widget.questions.isNotEmpty ? Mood.alert : Mood.happy, size: 64),
          const SizedBox(width: 12),
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(_greeting, style: Txt.title),
              Text(count == 0 ? 'Nothing needs you right now'
                  : count == 1 ? '1 thing today' : '$count things today',
                  style: Txt.small),
            ]),
          ),
        ]),
        const SizedBox(height: 14),
        const _OutboxBanner(),
        const _PushOffer(),
        if (widget.questions.isNotEmpty) ...[
          const SizedBox(height: 10),
          Bubble(
            tone: Palette.purple,
            onTap: () => _open(context, const ReviewScreen()),
            child: Row(children: [
              const Icon(Icons.help_rounded),
              const SizedBox(width: 10),
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Text(widget.questions.length == 1 ? '1 question waiting'
                      : '${widget.questions.length} questions waiting', style: Txt.strong),
                  Text('Which ${widget.questions.first.reference} did you mean?',
                      style: Txt.small),
                ]),
              ),
              const Icon(Icons.chevron_right_rounded),
            ]),
          ),
        ],
        for (final m in meetings) ...[
          const SizedBox(height: 12),
          _Meeting(m),
        ],
        if (reminders.isNotEmpty) ...[
          const SectionLabel('Reminders'),
          for (final r in reminders) ...[
            for (final f in r.briefing)
              Padding(
                padding: const EdgeInsets.only(bottom: 10),
                child: Bubble(
                  child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                    Text(f.text, style: Txt.heading),
                    if (r.entity != 'me') Text(r.entity, style: Txt.small),
                    const SizedBox(height: 10),
                    ReminderActions(f.factId, repeating: f.recurrence != null),
                  ]),
                ),
              ),
          ],
        ],
        if (reach.isNotEmpty) ...[
          const SectionLabel('Reach out'),
          for (final p in reach)
            Padding(
              padding: const EdgeInsets.only(bottom: 10),
              child: _ReachOut(p),
            ),
        ],
        for (final idea in ideas) ...[
          const SectionLabel('An idea'),
          Bubble(
            tone: Palette.yellow,
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(idea.lead, style: Txt.strong),
              const SizedBox(height: 10),
              Wrap(spacing: 8, children: [
                if (idea.everyDays case final days?)
                  Pill('Yes, please', filled: true, tone: Palette.yellow,
                      onPressed: () => act(context,
                          () => Services.of(context).api.setCadence(idea.entityId, days),
                          done: "I'll nudge you")),
                Pill('No thanks', onPressed: () => setState(() => _declined.add(idea.entityId))),
              ]),
            ]),
          ),
        ],
        if (dated.isNotEmpty) ...[
          const SectionLabel('Coming up'),
          for (final d in dated)
            Padding(
              padding: const EdgeInsets.only(bottom: 10),
              child: Bubble(
                onTap: d.entity == 'me'
                    ? null
                    : () => _open(context, PersonScreen(d.entityId, d.entity)),
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Text(d.entity == 'me' ? 'You' : d.entity, style: Txt.strong),
                  for (final f in d.briefing) Text(f.text, style: Txt.body),
                ]),
              ),
            ),
        ],
        const SectionLabel('Your calendar'),
        Row(children: [
          Expanded(child: Bubble(
            onTap: () => _open(context, const WeekScreen()),
            child: const _Link(Icons.calendar_month_rounded, 'This week'),
          )),
          const SizedBox(width: 10),
          Expanded(child: Bubble(
            onTap: () => _open(context, const RoutinesScreen()),
            child: const _Link(Icons.repeat_rounded, 'Routines'),
          )),
        ]),
        const SizedBox(height: 10),
        Row(children: [
          Expanded(child: Bubble(
            onTap: () => _open(context, const TodosScreen()),
            child: const _Link(Icons.checklist_rounded, 'To-dos'),
          )),
          const SizedBox(width: 10),
          Expanded(child: Bubble(
            onTap: () => _open(context, const UpcomingScreen()),
            child: const _Link(Icons.cake_rounded, 'Coming up'),
          )),
        ]),
      ],
    );
  }
}

void _open(BuildContext context, Widget screen) =>
    Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => screen));

class _Link extends StatelessWidget {
  const _Link(this.icon, this.label);

  final IconData icon;
  final String label;

  @override
  Widget build(BuildContext context) => Row(children: [
        Icon(icon, color: Palette.purple.ink),
        const SizedBox(width: 8),
        Expanded(child: Text(label, style: Txt.strong)),
      ]);
}

class _Meeting extends StatelessWidget {
  const _Meeting(this.item);

  final DueItem item;

  @override
  Widget build(BuildContext context) => Bubble(
        tone: Palette.coral,
        onTap: () => _open(context, PersonScreen(item.entityId, item.entity)),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Text('NEXT', style: Txt.label.copyWith(color: Palette.coral.ink)),
          const SizedBox(height: 4),
          Text(item.lead, style: Txt.heading.copyWith(color: Palette.coral.ink)),
          const SizedBox(height: 8),
          for (final f in item.briefing.skip(1).take(3))
            Text('· ${f.text}', style: Txt.body),
          const SizedBox(height: 10),
          Pill('Brief me', icon: Icons.auto_awesome_rounded, filled: true, tone: Palette.coral,
              onPressed: () => _open(context, PersonScreen(item.entityId, item.entity))),
        ]),
      );
}

class _ReachOut extends StatelessWidget {
  const _ReachOut(this.item);

  final DueItem item;

  @override
  Widget build(BuildContext context) => Bubble(
        onTap: () => _open(context, PersonScreen(item.entityId, item.entity)),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Row(children: [
            Avatar(item.entity),
            const SizedBox(width: 12),
            Expanded(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(item.entity, style: Txt.strong),
                Text(item.lead, style: Txt.small),
              ]),
            ),
          ]),
          if (item.opener case final opener?) Padding(
            padding: const EdgeInsets.only(top: 8),
            child: Text('✍️ $opener', style: Txt.body.copyWith(fontStyle: FontStyle.italic)),
          ),
          const SizedBox(height: 10),
          TouchChips(item.entityId, item.entity),
          if (item.reason == 'overdue') Padding(
            padding: const EdgeInsets.only(top: 8),
            child: Pill('Not this week', onPressed: () => act(context,
                () => Services.of(context).api.quiet(item.entityId, 7),
                done: "I won't bring ${item.entity} up this week")),
          ),
        ]),
      );
}

/// Offered once, when there is something to be told about; settings has it
/// from then on.
class _PushOffer extends StatelessWidget {
  const _PushOffer();

  @override
  Widget build(BuildContext context) {
    final pushes = Services.of(context).pushes;
    return ListenableBuilder(
      listenable: pushes,
      builder: (context, _) => !pushes.undecided ? const SizedBox.shrink() : Bubble(
        tone: Palette.yellow,
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          const Text('Shall I tell you when something is due?', style: Txt.strong),
          const Text('On your lock screen, even with the app closed.', style: Txt.small),
          const SizedBox(height: 10),
          Wrap(spacing: 8, children: [
            Pill('Yes, please', filled: true, tone: Palette.yellow,
                onPressed: () => turnPushesOn(context)),
            Pill('Not now', onPressed: pushes.decline),
          ]),
        ]),
      ),
    );
  }
}

/// What is still on the phone: waiting for the network, or refused.
class _OutboxBanner extends StatelessWidget {
  const _OutboxBanner();

  @override
  Widget build(BuildContext context) {
    final outbox = Services.of(context).outbox;
    return ListenableBuilder(
      listenable: outbox,
      builder: (context, _) {
        final waiting = outbox.waiting, failed = outbox.failed;
        if (waiting.isEmpty && failed.isEmpty) return const SizedBox.shrink();
        return Column(children: [
          if (waiting.isNotEmpty) Bubble(
            tone: Palette.yellow,
            onTap: outbox.drain,
            child: Row(children: [
              const Icon(Icons.cloud_upload_rounded),
              const SizedBox(width: 10),
              Expanded(child: Text(
                  '${waiting.length} ${waiting.length == 1 ? 'note' : 'notes'} kept on your '
                  'phone — I\'ll send ${waiting.length == 1 ? 'it' : 'them'} when you\'re online',
                  style: Txt.strong)),
            ]),
          ),
          for (final c in failed) Padding(
            padding: const EdgeInsets.only(top: 8),
            child: _Failed(c),
          ),
        ]);
      },
    );
  }
}

class _Failed extends StatelessWidget {
  const _Failed(this.capture);

  final Capture capture;

  @override
  Widget build(BuildContext context) {
    final outbox = Services.of(context).outbox;
    return Bubble(
      tone: Palette.coral,
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Text(capture.text, style: Txt.strong, maxLines: 2,
            overflow: TextOverflow.ellipsis),
        Text(capture.failure ?? '', style: Txt.small),
        const SizedBox(height: 8),
        Wrap(spacing: 8, children: [
          Pill('Try again', onPressed: () => outbox.retry(capture)),
          Pill('Let it go', tone: Palette.coral, onPressed: () => outbox.discard(capture)),
        ]),
      ]),
    );
  }
}
