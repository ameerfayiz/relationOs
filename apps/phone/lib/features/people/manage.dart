import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/keys.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'circle_screen.dart';
import 'rename.dart';

/// Where a page about an entity goes when that entity is no more: [into] is
/// who took its place (joined with another), null when it was deleted.
typedef Gone = ({int? into, String name});

enum _Action { rename, circles, archive, bringBack, delete }

/// A long press on anyone or anything, wherever it is shown, and the ⋮ of its
/// page: rename it, put it away (or bring it back), or delete it — and, for a
/// person ([kind]), the circles they are in. One menu for every kind. Never
/// for yourself. Null while the entity is still there.
Future<Gone?> manage(BuildContext context, int id, String name,
    {required String kind, bool archived = false}) async {
  // The row that was pressed is gone once its list reloads; the navigator is
  // what the dialogs, the message and its Undo can still stand on.
  final host = Navigator.of(context).context;
  final action = await showModalBottomSheet<_Action>(
    context: host,
    showDragHandle: true,
    builder: (context) => _Menu(name, person: kind == 'person', archived: archived),
  );
  if (action == null || !host.mounted) return null;
  switch (action) {
    case _Action.rename:
      return rename(host, id, name);
    case _Action.circles:
      await Navigator.of(host).push(MaterialPageRoute<void>(
          builder: (_) => CirclesOfScreen((id: id, name: name))));
    case _Action.archive:
      await setArchived(host, id, archived: true);
    case _Action.bringBack:
      await setArchived(host, id, archived: false);
    case _Action.delete:
      return _delete(host, id, name);
  }
  return null;
}

/// Put away: in no list and never brought up, still known when asked about.
/// It takes nothing from memory, so it is not asked about first — it can be
/// undone.
Future<void> setArchived(BuildContext context, int id, {required bool archived}) async {
  final host = Navigator.of(context).context;
  final api = Services.of(host).api;
  final result = await act(host, () => api.archive(id, archived: archived));
  if (result == null || !host.mounted) return;
  showDone(host, result.archived ? '${result.name} is archived' : '✓ ${result.name} is back',
      undo: result.archived ? () => setArchived(host, id, archived: false) : null);
}

Future<Gone?> _delete(BuildContext context, int id, String name) async {
  final sure = await confirm(context,
      title: 'Delete $name?',
      body: 'I forget everything you told me about $name: facts, reminders, dates and '
          'connections. This cannot be undone. The messages you typed stay in your own '
          'search. To just put $name out of sight, archive instead.',
      yes: 'Delete');
  if (!sure || !context.mounted) return null;
  final api = Services.of(context).api;
  final key = newActionKey();
  final result = await act(context, () => api.forgetEntity(id, key: key));
  if (result == null) return null;
  if (context.mounted) showDone(context, '✓ ${result.name} is deleted');
  return (into: null, name: name);
}

class _Menu extends StatelessWidget {
  const _Menu(this.name, {required this.person, required this.archived});

  final String name;
  final bool person;
  final bool archived;

  @override
  Widget build(BuildContext context) {
    Widget row(_Action action, IconData icon, Tone tone, String title, String detail) => CardRow(
          leading: RoundIcon(icon, tone),
          title: title,
          detail: detail,
          trailing: const [SizedBox.shrink()],
          onTap: () => Navigator.pop(context, action),
        );
    return SafeArea(
      child: SingleChildScrollView(
        padding: const EdgeInsets.fromLTRB(8, 0, 8, 12),
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(14, 0, 14, 8),
            child: Row(children: [
              Avatar(name),
              const SizedBox(width: 12),
              Expanded(child: Text(name, style: Txt.heading)),
            ]),
          ),
          row(_Action.rename, Icons.edit_rounded, Palette.purple, 'Rename',
              'Fix the spelling, or use another name'),
          if (person)
            row(_Action.circles, Icons.groups_rounded, Palette.mint, 'Circles',
                'Add $name to a circle, or take them out'),
          if (archived)
            row(_Action.bringBack, Icons.unarchive_rounded, Palette.mint, 'Bring back',
                'Back in your lists and reminders')
          else
            row(_Action.archive, Icons.archive_rounded, Palette.yellow, 'Archive',
                'Out of sight, with no reminders. I still remember.'),
          row(_Action.delete, Icons.delete_outline_rounded, Palette.coral, 'Delete',
              'Forget everything about $name'),
        ]),
      ),
    );
  }
}
