import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/keys.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../talk/results.dart';
import '../today/actions.dart';

/// A new circle: a name, who is in it, and how often to keep in touch. It is
/// saved as a note (`POST /circles/tag`), so it may come back as "which
/// Arjun?" like any other; the rhythm is set once the circle exists.
class NewCircleScreen extends StatefulWidget {
  const NewCircleScreen({super.key});

  @override
  State<NewCircleScreen> createState() => _NewCircleScreenState();
}

class _NewCircleScreenState extends State<NewCircleScreen> {
  static const _most = 50; // the server's cap for one tag
  final _name = TextEditingController();
  final Map<int, String> _members = {};
  String _query = '';
  Timer? _debounce;
  int? _rhythm;
  bool _busy = false;

  /// One circle, one key: a second tap after a lost answer writes nothing new.
  String _key = newActionKey();
  Reference? _question;

  @override
  void dispose() {
    _debounce?.cancel();
    _name.dispose();
    super.dispose();
  }

  bool get _ready => _name.text.trim().isNotEmpty && _members.isNotEmpty && !_busy;

  void _changed(VoidCallback change) => setState(() {
        change();
        _key = newActionKey();
      });

  Future<void> _make() async {
    setState(() => _busy = true);
    final name = _name.text.trim();
    final saved = await act(context,
        () => Services.of(context).api.tagCircle([..._members.values], name, key: _key));
    if (!mounted) return;
    setState(() => _busy = false);
    if (saved != null) await _answered(saved);
  }

  Future<void> _answered(NoteResult result) async {
    if (result.parked) {
      setState(() => _question = result.pendingReferences.first);
      return;
    }
    final api = Services.of(context).api;
    final name = _name.text.trim();
    final rhythm = _rhythm;
    if (rhythm != null) {
      await act(context, () async {
        final found = await api.entities(q: name, kind: 'group');
        final circle = found.entities
            .where((e) => e.name.toLowerCase() == name.toLowerCase()).firstOrNull;
        return circle == null ? null : await api.setCadence(circle.id, rhythm);
      });
    }
    if (!mounted) return;
    showDone(context, '$name is ready');
    Navigator.of(context).pop();
  }

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    final question = _question;
    return Scaffold(
      appBar: AppBar(title: const Text('New circle')),
      body: question != null
          ? ListView(padding: const EdgeInsets.all(16), children: [
              WhichCard(question, key: ValueKey(question.id),
                  onAnswered: (r) => unawaited(_answered(r))),
            ])
          : ListView(
              padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
              children: [
                TextField(
                  controller: _name,
                  textCapitalization: TextCapitalization.sentences,
                  decoration: const InputDecoration(hintText: 'Name it — College, Book club…'),
                  onChanged: (_) => _changed(() {}),
                ),
                SectionLabel(_members.isEmpty ? "Who's in" : "Who's in · ${_members.length}"),
                if (_members.isNotEmpty)
                  Wrap(spacing: 8, runSpacing: 8, children: [
                    for (final m in _members.entries)
                      InputChip(
                        label: Text(m.value, style: Txt.body),
                        onDeleted: () => _changed(() => _members.remove(m.key)),
                      ),
                  ]),
                const SizedBox(height: 8),
                TextField(
                  decoration: const InputDecoration(
                      hintText: 'Find someone', prefixIcon: Icon(Icons.search_rounded)),
                  onChanged: (q) {
                    _debounce?.cancel();
                    _debounce = Timer(const Duration(milliseconds: 250),
                        () => setState(() => _query = q.trim()));
                  },
                ),
                SizedBox(
                  height: 280,
                  child: Loader<EntityPage>(
                    key: ValueKey(_query),
                    load: () => api.entities(
                        q: _query.isEmpty ? null : _query, kind: 'person',
                        view: _query.isEmpty ? 'recent' : 'name', limit: 20),
                    builder: (context, page, _) => ListView(children: [
                      for (final p in page.entities)
                        CheckboxListTile(
                          value: _members.containsKey(p.id),
                          title: Text(p.name, style: Txt.strong),
                          onChanged: _members.length >= _most && !_members.containsKey(p.id)
                              ? null
                              : (on) => _changed(() => on == true
                                  ? _members[p.id] = p.name : _members.remove(p.id)),
                        ),
                      if (page.entities.isEmpty)
                        Padding(
                          padding: const EdgeInsets.all(16),
                          child: Text(_query.isEmpty ? 'Type a name to find someone.'
                              : 'Nobody called “$_query” yet.', style: Txt.small),
                        ),
                    ]),
                  ),
                ),
                const SectionLabel('Keep in touch'),
                Wrap(spacing: 8, runSpacing: 8, children: [
                  Pill('No rhythm', filled: _rhythm == null,
                      onPressed: () => setState(() => _rhythm = null)),
                  for (final (days, label) in RhythmChips.presets)
                    Pill(label, filled: _rhythm == days,
                        onPressed: () => setState(() => _rhythm = days)),
                ]),
                const Padding(
                  padding: EdgeInsets.only(top: 8),
                  child: Text('A rhythm on a circle reaches everyone in it.', style: Txt.small),
                ),
                const SizedBox(height: 20),
                Opacity(
                  opacity: _ready ? 1 : .45,
                  child: Pill(_busy ? 'Making it…' : 'Make the circle', filled: true,
                      onPressed: _ready ? _make : null),
                ),
              ],
            ),
    );
  }
}
