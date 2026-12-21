import 'api/models.dart';

/// `GET /due-briefings` grouped the way people read it — one reading, for
/// the phone's Today screen and the watch's alike (the relay publishes it).
final class TodayDigest {
  TodayDigest(List<DueItem> due) {
    for (final item in due) {
      switch (item.reason) {
        case 'meeting':
          meetings.add(item);
        case 'reminder':
          reminders.add(item);
        case 'followup' || 'overdue':
          reach.add(item);
        case 'suggest':
          ideas.add(item);
        case 'date':
          _dated.add(item);
        default:
          // a reason this build does not know yet: shown as dated, never lost
          _dated.add(item);
      }
    }
    reach.sort((a, b) => a.reason == b.reason ? 0 : a.reason == 'followup' ? -1 : 1);
  }

  final List<DueItem> meetings = [];
  final List<DueItem> reminders = [];
  final List<DueItem> reach = [];
  final List<DueItem> ideas = [];
  final List<DueItem> _dated = [];

  /// Dated items, minus a timed to-do already shown as its reminder.
  List<DueItem> get dated {
    final reminded = {for (final r in reminders) for (final f in r.briefing) f.factId};
    return [
      for (final i in _dated)
        if (!i.briefing.every((f) => reminded.contains(f.factId))) i,
    ];
  }

  /// What needs the user today (ideas are offers, not things to do).
  int get count => meetings.length + reminders.length + reach.length + dated.length;
}
