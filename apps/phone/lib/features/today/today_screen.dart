import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/errors.dart';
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
import '../you/recap_screen.dart';
import 'actions.dart';
import 'todos_screen.dart';
import 'welcome.dart';

/// Today: what needs the user now — the same items the bot is pushed
/// (`GET /due-briefings`, a peek that consumes nothing), grouped the way the
/// design groups them: questions, Pip's week, what is next, reminders, who
/// to reach, and what else is on. Every date, distance and rule on it is the
/// server's wording.
class TodayScreen extends StatelessWidget {
  const TodayScreen({super.key, this.onYou});

  /// Opens the You tab, which the shell owns.
  final VoidCallback? onYou;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Loader<_TodayData>(
      load: () => (api.due(), api.references(), api.recap(), api.todos(limit: 1)).wait,
      builder: (context, data, _) {
        final (due, questions, week, _) = data;
        // Nothing due, asked or known: a first day, not a quiet one.
        if (due.due.isEmpty && questions.references.isEmpty &&
            week.people == 0 && week.facts == 0) {
          return ListView(
            physics: const AlwaysScrollableScrollPhysics(),
            padding: const EdgeInsets.fromLTRB(16, 24, 16, 120),
            children: const [_OutboxBanner(), Welcome()],
          );
        }
        return _Today(data, onYou: onYou);
      },
    );
  }
}

typedef _TodayData = (DuePage, ReferencePage, Recap, TodoPage);

class _Today extends StatelessWidget {
  const _Today(this.data, {this.onYou});

  final _TodayData data;
  final VoidCallback? onYou;

  static String get _greeting {
    final hour = TimeOfDay.now().hour;
    return hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
  }

  @override
  Widget build(BuildContext context) {
    final (due, questions, week, todos) = data;
    final asked = questions.references;
    final today = TodayDigest(due.due);
    final count = today.count;
    const gap = SizedBox(height: 12);

    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(20, 12, 20, 120),
      children: [
        Row(children: [
          Pip(mood: asked.isNotEmpty ? Mood.alert : Mood.idle, size: 52),
          const SizedBox(width: 12),
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(_greeting, style: Txt.title.copyWith(fontSize: 24)),
              Text([
                ?due.label,
                count == 0 ? 'nothing needs you' : count == 1 ? '1 thing today'
                    : '$count things today',
              ].join(' · '), style: Txt.small),
            ]),
          ),
          if (onYou != null)
            Tooltip(
              message: 'You',
              child: InkWell(
                customBorder: const CircleBorder(),
                onTap: onYou,
                child: Container(
                  width: 44,
                  height: 44,
                  alignment: Alignment.center,
                  decoration: BoxDecoration(color: Palette.purple.wash, shape: BoxShape.circle),
                  child: Text('Me', style: Txt.small.copyWith(color: Palette.purple.ink)),
                ),
              ),
            ),
        ]),
        gap,
        const _OutboxBanner(),
        const _PushOffer(),
        if (asked.isNotEmpty) ...[
          Notice(
            tone: Palette.purple,
            leading: CircleAvatar(
              radius: 17,
              backgroundColor: Palette.surface,
              child: Text('?', style: Txt.row.copyWith(color: Palette.purple.ink)),
            ),
            title: asked.length == 1 ? '1 question waiting'
                : '${asked.length} questions waiting',
            detail: 'Which ${asked.first.reference} did you mean?',
            onTap: () => _open(context, const ReviewScreen()),
          ),
          gap,
        ],
        Notice(
          tone: Palette.yellow,
          leading: const Pip(mood: Mood.happy, size: 34, color: Palette.sun),
          title: "Pip's week is ready",
          detail: _weekLine(week, today.ideas.length),
          onTap: () => _open(context, const RecapScreen()),
        ),
        for (final m in today.meetings) ...[gap, _Meeting(m)],
        if (today.reminders.isNotEmpty) ...[
          const SectionLabel('Reminders'),
          RowCard([
            for (final r in today.reminders) _Reminder(r),
            InkWell(
              onTap: () => _open(context, const RoutinesScreen()),
              child: Padding(
                padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
                child: Row(children: [
                  Flexible(child: Text('Your routines this week',
                      style: Txt.row.copyWith(fontSize: 14, color: Palette.purple.ink))),
                  Icon(Icons.chevron_right_rounded, size: 20, color: Palette.purple.ink),
                ]),
              ),
            ),
          ]),
        ],
        if (today.reach.isNotEmpty) ...[
          const SectionLabel('Reach out'),
          RowCard([for (final p in today.reach) _ReachOut(p)]),
        ],
        const SectionLabel('Also'),
        RowCard([
          CardRow(
            leading: const RoundIcon(Icons.check_rounded, Palette.purple),
            title: todos.total == 0 ? 'No open to-dos'
                : todos.total == 1 ? '1 open to-do' : '${todos.total} open to-dos',
            detail: todos.facts.isEmpty ? null : 'newest: ${todos.facts.first.text}',
            onTap: () => _open(context, const TodosScreen()),
          ),
          if (today.reminders.isEmpty)
            CardRow(
              leading: const RoundIcon(Icons.repeat_rounded, Palette.mint),
              title: 'Your routines',
              detail: 'what repeats, day by day',
              onTap: () => _open(context, const RoutinesScreen()),
            ),
          for (final d in today.dated)
            CardRow(
              leading: const RoundIcon(Icons.cake_outlined, Palette.yellow),
              title: d.title,
              detail: d.detail,
              onTap: () => _open(context, d.entity == 'me' ? const WeekScreen()
                  : PersonScreen(d.entityId, d.entity)),
            ),
          CardRow(
            leading: const RoundIcon(Icons.calendar_today_outlined, Palette.blue),
            title: 'Coming up',
            detail: 'your week, birthdays and the month ahead',
            onTap: () => _open(context, const UpcomingScreen()),
          ),
        ]),
      ],
    );
  }

  static String _weekLine(Recap week, int ideas) {
    final news = [
      if (week.newFacts > 0)
        '${week.newFacts} new ${week.newFacts == 1 ? 'thing' : 'things'}',
      if (ideas > 0) '$ideas rhythm ${ideas == 1 ? 'idea' : 'ideas'}',
    ];
    return news.isEmpty ? 'a quiet one' : news.join(', ');
  }
}

void _open(BuildContext context, Widget screen) =>
    Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => screen));

class _Meeting extends StatelessWidget {
  const _Meeting(this.item);

  final DueItem item;

  @override
  Widget build(BuildContext context) => Bubble(
        tone: Palette.coral,
        onTap: () => _open(context, PersonScreen(item.entityId, item.entity)),
        padding: const EdgeInsets.all(16),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Row(children: [
            const RoundIcon(Icons.coffee_outlined, Palette.coral, size: 46,
                fill: Palette.surface),
            const SizedBox(width: 12),
            Expanded(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text('NEXT · ${item.detail.toUpperCase()}',
                    style: Txt.label.copyWith(fontSize: 12, color: Palette.coral.ink)),
                Text(item.title, style: Txt.heading.copyWith(fontSize: 18)),
              ]),
            ),
          ]),
          const SizedBox(height: 12),
          for (final f in item.briefing.skip(1))
            Padding(
              padding: const EdgeInsets.only(bottom: 6),
              child: Row(children: [
                Container(width: 7, height: 7, decoration: BoxDecoration(
                    color: Palette.coral.ink, shape: BoxShape.circle)),
                const SizedBox(width: 8),
                Expanded(child: Text(f.text, style: Txt.small.copyWith(color: Palette.ink))),
              ]),
            ),
          const SizedBox(height: 6),
          Pill('Brief me', filled: true, tone: Palette.plain,
              onPressed: () => _open(context, PersonScreen(item.entityId, item.entity))),
        ]),
      );
}

class _Reminder extends StatelessWidget {
  const _Reminder(this.item);

  final DueItem item;

  @override
  Widget build(BuildContext context) => CardRow(
        leading: const RoundIcon(Icons.notifications_none_rounded, Palette.yellow),
        title: item.title,
        detail: item.detail,
        below: Column(children: [
          for (final f in item.briefing)
            Padding(
              padding: const EdgeInsets.only(top: 10),
              child: ReminderActions(f.factId, repeating: f.recurrence != null),
            ),
        ]),
      );
}

class _ReachOut extends StatelessWidget {
  const _ReachOut(this.item);

  final DueItem item;

  @override
  Widget build(BuildContext context) => CardRow(
        leading: Avatar(item.entity, size: 42),
        title: item.title,
        detail: item.detail,
        onTap: () => _open(context, PersonScreen(item.entityId, item.entity)),
        trailing: [
          for (final (channel, tone) in const [
            ('call', Palette.mint), ('message', Palette.purple),
          ]) TouchButton(item.entityId, item.entity, channel, tone: tone),
        ],
        below: item.opener == null && item.reason != 'overdue' ? null : Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (item.opener case final opener?) Padding(
              padding: const EdgeInsets.only(top: 8),
              child: Text('✍️ $opener', style: Txt.small.copyWith(
                  color: Palette.ink, fontStyle: FontStyle.italic)),
            ),
            if (item.reason == 'overdue') Padding(
              padding: const EdgeInsets.only(left: 46),
              child: QuietButton('Not this week', onPressed: () => act(context,
                  () => Services.of(context).api.quiet(item.entityId, 7),
                  done: "I won't bring ${item.entity} up this week")),
            ),
          ],
        ),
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
      builder: (context, _) => !pushes.undecided ? const SizedBox.shrink() : Padding(
        padding: const EdgeInsets.only(bottom: 12),
        child: Bubble(
        tone: Palette.purple,
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          const Text('Shall I tell you when something is due?', style: Txt.strong),
          const Text('On your lock screen, even with the app closed.', style: Txt.small),
          const SizedBox(height: 10),
          Wrap(spacing: 8, children: [
            Pill('Yes, please', filled: true, onPressed: () => turnPushesOn(context)),
            Pill('Not now', tone: Palette.plain, onPressed: pushes.decline),
          ]),
        ]),
        ),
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
          if (waiting.isNotEmpty) Padding(
            padding: const EdgeInsets.only(bottom: 12),
            child: Notice(
              tone: Palette.blue,
              leading: const RoundIcon(Icons.cloud_upload_outlined, Palette.blue,
                  size: 34, fill: Palette.surface),
              title: '${waiting.length} ${waiting.length == 1 ? 'note' : 'notes'} '
                  'kept on your phone',
              detail: '${_why(outbox.holdUp)} — tap to try now',
              onTap: outbox.drain,
            ),
          ),
          for (final c in failed) Padding(
            padding: const EdgeInsets.only(bottom: 12),
            child: _Failed(c),
          ),
        ]);
      },
    );
  }
}

/// Where a kept note is, in truth: a busy model is not a lost connection.
String _why(ApiException? held) => switch (held) {
      null => 'On its way',
      LimitReached() => "Today's AI allowance is used up, I send it when it starts again",
      ServerBusy() => 'My thinking cap is busy, I keep trying',
      SignedOut() => 'Sign in again and I send it',
      _ => "I can't get an answer from your server, I keep trying",
    };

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
