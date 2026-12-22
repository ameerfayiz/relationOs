import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/keys.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import 'person_screen.dart';

/// Rename anyone or anything from its page (`PUT /entities/{id}/name`). The
/// server says when the name is somebody else's already; only the user knows
/// whether they are one, so that is asked before anything is written.
Future<void> rename(BuildContext context, PersonCard card) async {
  final asked = await showDialog<({String name, bool keepOld})>(
      context: context, builder: (_) => _RenameDialog(card.name));
  if (asked == null || !context.mounted) return;
  final api = Services.of(context).api;
  Future<RenameResult?> send({bool distinct = false}) {
    final key = newActionKey();
    return act(context, () => api.rename(card.entityId, asked.name,
        keepOld: asked.keepOld, distinct: distinct, key: key));
  }

  var result = await send();
  if (result == null || !context.mounted) return;
  if (!result.renamed) {
    final same = await _whose(context, asked.name, result.candidates);
    if (same == null || !context.mounted) return;
    if (same.id case final id?) {
      final navigator = Navigator.of(context);
      // This page's card is gone once they are one: show the one that stays.
      final joined = await act(context, () => api.merge(card.entityId, id),
          done: '✓ joined with ${asked.name}');
      if (joined != null) {
        await navigator.pushReplacement(MaterialPageRoute<void>(
            builder: (_) => PersonScreen(id, asked.name)));
      }
      return;
    }
    result = await send(distinct: true);
    if (result == null || !context.mounted) return;
  }
  showDone(context, '✓ ${result.entity.name}');
}

/// The one they mean, `(id: null)` for somebody new, null for never mind.
Future<({int? id})?> _whose(BuildContext context, String name, List<Candidate> already) =>
    showDialog<({int? id})>(
      context: context,
      builder: (context) => SimpleDialog(
        title: Text('You already have a $name. The same one?'),
        children: [
          for (final c in already)
            SimpleDialogOption(
              onPressed: () => Navigator.pop(context, (id: c.id)),
              child: Text(['Yes, join with ${c.name}', ?c.hint].join(' · '), style: Txt.body),
            ),
          SimpleDialogOption(
            onPressed: () => Navigator.pop(context, (id: null)),
            child: const Text('No, a different one', style: Txt.body),
          ),
        ],
      ),
    );

class _RenameDialog extends StatefulWidget {
  const _RenameDialog(this.name);

  final String name;

  @override
  State<_RenameDialog> createState() => _RenameDialogState();
}

class _RenameDialogState extends State<_RenameDialog> {
  late final _text = TextEditingController(text: widget.name)
    ..selection = TextSelection(baseOffset: 0, extentOffset: widget.name.length);
  bool _keepOld = true;

  @override
  void dispose() {
    _text.dispose();
    super.dispose();
  }

  void _save() {
    final name = _text.text.trim();
    if (name.isEmpty || name == widget.name) return Navigator.pop(context);
    Navigator.pop(context, (name: name, keepOld: _keepOld));
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
        title: const Text('Rename'),
        content: Column(mainAxisSize: MainAxisSize.min, children: [
          TextField(
            controller: _text,
            autofocus: true,
            maxLength: 120,
            textCapitalization: TextCapitalization.words,
            textInputAction: TextInputAction.done,
            onSubmitted: (_) => _save(),
            decoration: const InputDecoration(labelText: 'Name', counterText: ''),
          ),
          CheckboxListTile(
            value: _keepOld,
            onChanged: (on) => setState(() => _keepOld = on ?? true),
            contentPadding: EdgeInsets.zero,
            controlAffinity: ListTileControlAffinity.leading,
            title: Text('“${widget.name}” still means them', style: Txt.body),
          ),
        ]),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context), child: const Text('Cancel')),
          FilledButton(onPressed: _save, child: const Text('Save')),
        ],
      );
}
