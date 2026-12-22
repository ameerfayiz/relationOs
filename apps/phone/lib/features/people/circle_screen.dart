import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/keys.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../talk/results.dart';
import '../today/actions.dart';
import 'paged_entities.dart';

/// Someone or something, as a screen hands it on.
typedef Named = ({int id, String name});

/// Put people in a circle: a new one — a name, who is in it, how often to keep
/// in touch — or, given [circle], more of them in that one. It is saved as a
/// note (`POST /circles/tag`), so a new name like an old one's may come back
/// as "which one?"; the rhythm is set once the circle exists.
class CircleScreen extends StatefulWidget {
  const CircleScreen({super.key, this.circle, this.inside = const [], this.first,
      this.withYou = false});

  final Named? circle;

  /// Who is in it already.
  final List<EntityRow> inside;

  /// Ticked from the start: who this was opened for.
  final Named? first;
  final bool withYou;

  @override
  State<CircleScreen> createState() => _CircleScreenState();
}

class _CircleScreenState extends State<CircleScreen> {
  static const _most = 50; // the server's cap for one tag
  final _name = TextEditingController();
  late final Map<int, String> _members = {
    if (widget.first case final first?) first.id: first.name,
  };
  late bool _you = widget.withYou;
  late final Set<int> _inside = {for (final m in widget.inside) m.id};
  late final bool _youInside = widget.inside.any((m) => m.isYou);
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

  int get _count => _members.length + (_you ? 1 : 0);

  bool get _ready => (widget.circle != null || _name.text.trim().isNotEmpty)
      && _count > 0 && !_busy;

  void _changed(VoidCallback change) => setState(() {
        change();
        _key = newActionKey();
      });

  Future<void> _save() async {
    setState(() => _busy = true);
    final api = Services.of(context).api;
    final circle = widget.circle;
    final saved = await act(context, () async => api.tagCircle(
        [..._members.keys, if (_you) (await api.me()).entityId],
        name: circle == null ? _name.text.trim() : null, circleId: circle?.id, key: _key));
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
    final name = widget.circle?.name ?? _name.text.trim();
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
    showDone(context, widget.circle == null ? '$name is ready' : '✓ added to $name');
    Navigator.of(context).pop();
  }

  Widget _tile({required String name, String? hint, required bool inside, required bool ticked,
          required void Function(bool on) onTick}) =>
      CheckboxListTile(
        value: inside || ticked,
        secondary: Avatar(name, size: 38),
        title: Text(name, style: Txt.strong),
        subtitle: switch (inside ? 'already in' : hint) {
          final s? => Text(s, style: Txt.sub),
          null => null,
        },
        onChanged: inside || (_count >= _most && !ticked)
            ? null : (on) => _changed(() => onTick(on ?? false)),
      );

  Widget _header() {
    final isNew = widget.circle == null;
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        if (isNew) ...[
          TextField(
            controller: _name,
            textCapitalization: TextCapitalization.sentences,
            decoration: const InputDecoration(hintText: 'Name it — College, Book club…'),
            onChanged: (_) => _changed(() {}),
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
        ],
        SectionLabel(isNew ? (_count == 0 ? "Who's in" : "Who's in · $_count")
            : (_count == 0 ? 'Who to add' : 'Who to add · $_count')),
        if (_count > 0)
          Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: Wrap(spacing: 8, runSpacing: 8, children: [
              if (_you)
                InputChip(label: const Text('You', style: Txt.body),
                    onDeleted: () => _changed(() => _you = false)),
              for (final m in _members.entries)
                InputChip(label: Text(m.value, style: Txt.body),
                    onDeleted: () => _changed(() => _members.remove(m.key))),
            ]),
          ),
        TextField(
          decoration: const InputDecoration(
              hintText: 'Find someone', prefixIcon: Icon(Icons.search_rounded)),
          onChanged: (q) {
            _debounce?.cancel();
            _debounce = Timer(const Duration(milliseconds: 250),
                () => setState(() => _query = q.trim()));
          },
        ),
        if (_query.isEmpty) ...[
          const SizedBox(height: 10),
          RowCard([_tile(name: 'You', inside: _youInside, ticked: _you,
              onTick: (on) => _you = on)]),
        ],
      ]),
    );
  }

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    final question = _question;
    final circle = widget.circle;
    return Scaffold(
      appBar: AppBar(title: Text(circle == null ? 'New circle' : 'Add to ${circle.name}')),
      body: question != null
          ? ListView(padding: const EdgeInsets.all(16), children: [
              WhichCard(question, key: ValueKey(question.id),
                  onAnswered: (r) => unawaited(_answered(r))),
            ])
          : NestedScrollView(
              headerSliverBuilder: (_, _) => [SliverToBoxAdapter(child: _header())],
              body: PagedEntities(
                key: ValueKey(_query),
                load: (offset) => api.entities(q: _query.isEmpty ? null : _query,
                    kind: 'person', offset: offset),
                row: (p) => _tile(name: p.name, hint: p.hint,
                    inside: _inside.contains(p.id), ticked: _members.containsKey(p.id),
                    onTick: (on) => on ? _members[p.id] = p.name : _members.remove(p.id)),
                empty: Padding(
                  padding: const EdgeInsets.all(20),
                  child: Text(_query.isEmpty
                      ? 'Tell me about someone and they will appear here.'
                      : 'Nobody called “$_query” yet.', style: Txt.small),
                ),
              ),
            ),
      // Always in reach: above the keyboard, and never under a message.
      bottomNavigationBar: question != null ? null : Padding(
        padding: EdgeInsets.only(bottom: MediaQuery.viewInsetsOf(context).bottom),
        child: SafeArea(
          minimum: const EdgeInsets.fromLTRB(16, 8, 16, 12),
          child: Opacity(
            opacity: _ready ? 1 : .45,
            child: SizedBox(
              width: double.infinity,
              child: Pill(_busy ? 'Saving…' : circle == null ? 'Make the circle' : 'Add',
                  filled: true, onPressed: _ready ? _save : null),
            ),
          ),
        ),
      ),
    );
  }
}

/// Put someone in a circle there already is: one tap.
Future<void> joinCircle(BuildContext context, Named who, Named circle) async {
  final host = Navigator.of(context).context;
  final key = newActionKey();
  await act(host, () => Services.of(host).api.tagCircle([who.id], circleId: circle.id, key: key),
      done: '✓ ${who.name} ${who.name == 'You' ? 'are' : 'is'} in ${circle.name}');
}

/// Take someone out: the tie goes, nobody is forgotten, and it can be undone.
Future<void> leaveCircle(BuildContext context, int edgeId, Named who, Named circle) async {
  // The chip that was tapped is gone once its page reloads.
  final host = Navigator.of(context).context;
  if (await act(host, () => Services.of(host).api.forgetEdge(edgeId)) == null) return;
  if (!host.mounted) return;
  showDone(host, '${who.name} ${who.name == 'You' ? 'are' : 'is'} out of ${circle.name}',
      undo: () => joinCircle(host, who, circle));
}

/// Every circle, ticked where [who] is in it: a tap puts them in or takes them
/// out. What a long press on a person offers, and their page.
class CirclesOfScreen extends StatefulWidget {
  const CirclesOfScreen(this.who, {super.key, this.you = false});

  final Named who;
  final bool you;

  @override
  State<CirclesOfScreen> createState() => _CirclesOfScreenState();
}

class _CirclesOfScreenState extends State<CirclesOfScreen> {
  int? _busy;

  Future<void> _toggle(Named circle, int? edgeId) async {
    setState(() => _busy = circle.id);
    await (edgeId == null ? joinCircle(context, widget.who, circle)
        : leaveCircle(context, edgeId, widget.who, circle));
    if (mounted) setState(() => _busy = null);
  }

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    final who = widget.who;
    return Scaffold(
      appBar: AppBar(title: Text(widget.you ? 'Your circles' : "${who.name}'s circles")),
      body: Loader<(PersonCard, EntityPage)>(
        load: () => (api.card(who.id, limit: 1), api.entities(kind: 'group', limit: 100)).wait,
        builder: (context, data, _) {
          final (card, circles) = data;
          final edges = {for (final c in card.circles) c.entityId: c.edgeId};
          return ListView(
            physics: const AlwaysScrollableScrollPhysics(),
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
            children: [
              if (circles.entities.isEmpty)
                const EmptyState(title: 'No circles yet',
                    body: 'College, family, book club — make the first one.')
              else
                RowCard([
                  for (final c in circles.entities)
                    CheckboxListTile(
                      value: edges.containsKey(c.id),
                      secondary: Avatar(c.name, size: 38),
                      title: Text(c.name, style: Txt.strong),
                      onChanged: _busy != null ? null
                          : (_) => _toggle((id: c.id, name: c.name), edges[c.id]),
                    ),
                ]),
              const SizedBox(height: 14),
              Center(
                child: Pill('New circle', icon: Icons.add_rounded, filled: true,
                    onPressed: () => Navigator.of(context).push(MaterialPageRoute<void>(
                        builder: (_) => CircleScreen(
                            first: widget.you ? null : who, withYou: widget.you)))),
              ),
            ],
          );
        },
      ),
    );
  }
}
