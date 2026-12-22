import 'package:flutter/services.dart' show PlatformException;
import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../today/actions.dart';
import 'map_view.dart';
import 'rename.dart';
import 'why_screen.dart';

/// One person (or thing, or circle): the card the server builds — the
/// top-3 briefing, the rhythm, the last touch, contacts, gifts — their
/// connections (`GET /graph`) and their timeline, newest first. The pencil
/// renames it, whatever it is.
class PersonScreen extends StatefulWidget {
  const PersonScreen(this.entityId, this.name, {super.key});

  final int entityId;

  /// What it was called where it was tapped, shown until the card is here.
  final String name;

  @override
  State<PersonScreen> createState() => _PersonScreenState();
}

class _PersonScreenState extends State<PersonScreen> {
  PersonCard? _card;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    final entityId = widget.entityId;
    final card = _card;
    return Scaffold(
      appBar: AppBar(
        title: Text(card?.name ?? widget.name),
        actions: [
          if (card != null && card.kind != 'self')
            IconButton(
              tooltip: 'Rename',
              icon: const Icon(Icons.edit_rounded),
              onPressed: () => rename(context, card),
            ),
        ],
      ),
      body: Loader<(PersonCard, Graph, List<EntityRow>)>(
        load: () async {
          final (card, graph) = await (api.card(entityId), api.graph(entityId)).wait;
          final members = card.kind == 'group'
              ? (await api.entities(circle: entityId, limit: 100)).entities
              : const <EntityRow>[];
          if (mounted) setState(() => _card = card);
          return (card, graph, members);
        },
        builder: (context, data, _) => _Card(data.$1, data.$2, data.$3),
      ),
    );
  }
}

class _Card extends StatelessWidget {
  const _Card(this.card, this.graph, this.members);

  final PersonCard card;
  final Graph graph;

  /// Who is in it, for a circle.
  final List<EntityRow> members;

  void _go(BuildContext context, Widget screen) => Navigator.of(context)
      .push(MaterialPageRoute<void>(builder: (_) => screen));

  @override
  Widget build(BuildContext context) {
    final touch = card.lastTouch;
    final rhythm = card.rhythm;
    final status = [
      if (rhythm != null) rhythm.circle == null ? rhythm.phrase
          : '${rhythm.phrase} with ${rhythm.circle}',
      if (touch != null) 'last ${touch.channel} ${touch.ago}'
      else if (card.touchable) 'no conversation logged yet',
    ].join(' · ');
    final briefing = card.briefingFacts;
    final inside = {for (final m in members) m.id};
    final ties = [
      for (final e in graph.edges)
        if (e.a == card.entityId) (e.b, e.bName, e.relationWords, true)
        else if (e.b == card.entityId && !inside.contains(e.a))
          (e.a, e.aName, e.relationWords, false),
    ];
    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
      children: [
        Row(children: [
          Avatar(card.name, size: 64),
          const SizedBox(width: 14),
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(card.name, style: Txt.title),
              if (card.kind != 'person') Text(card.kind, style: Txt.small),
              if (card.also.isNotEmpty) Text('also ${card.also.join(', ')}', style: Txt.small),
              if (status.isNotEmpty) Text(status, style: Txt.small),
            ]),
          ),
        ]),
        if (card.touchable) ...[
          const SizedBox(height: 14),
          TouchChips(card.entityId, card.name),
        ],
        const SizedBox(height: 10),
        Align(
          alignment: Alignment.centerLeft,
          child: Pill('See on your map', icon: Icons.hub_rounded,
              onPressed: () => _go(context, MapScreen(card.entityId, card.name))),
        ),
        if (card.rhythmic) ...[
          const SectionLabel('Keep in touch'),
          RhythmChips(card.entityId, current: card.everyDays),
          if (card.kind == 'group')
            const Padding(
              padding: EdgeInsets.only(top: 6),
              child: Text('A rhythm on a circle reaches everyone in it.', style: Txt.small),
            ),
        ],
        if (members.isNotEmpty) ...[
          SectionLabel("Who's in · ${members.length}"),
          Wrap(spacing: 8, runSpacing: 8, children: [
            for (final m in members)
              ActionChip(
                avatar: Avatar(m.name, size: 24),
                label: Text(m.name, style: Txt.body),
                backgroundColor: Palette.chip,
                side: BorderSide.none,
                shape: const StadiumBorder(),
                onPressed: () => _go(context, PersonScreen(m.id, m.name)),
              ),
          ]),
        ],
        if (briefing.isNotEmpty) ...[
          const SectionLabel('Before you meet'),
          Bubble(
            child: Column(children: [
              for (final (i, f) in briefing.indexed)
                InkWell(
                  onTap: () => WhyScreen.open(context, f.factId),
                  child: Padding(
                    padding: const EdgeInsets.symmetric(vertical: 6),
                    child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
                      CircleAvatar(
                        radius: 13,
                        backgroundColor: Palette.coral.wash,
                        child: Text('${i + 1}',
                            style: Txt.strong.copyWith(color: Palette.coral.ink, fontSize: 13)),
                      ),
                      const SizedBox(width: 10),
                      Expanded(child: Text(f.text, style: Txt.body)),
                      Text('Why?', style: Txt.small.copyWith(color: Palette.purple.ink)),
                    ]),
                  ),
                ),
            ]),
          ),
        ],
        if (card.contacts.isNotEmpty || card.gifts.isNotEmpty) ...[
          const SectionLabel('Phone, email & gifts'),
          Bubble(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              for (final c in card.contacts)
                _Line(Icons.contact_phone_rounded, c.value, c.channel, selectable: true,
                    actions: ContactActions(c)),
              for (final g in card.gifts)
                _Line(Icons.card_giftcard_rounded, g.item,
                    [g.direction == 'given' ? 'you gave' : 'you got', ?g.occasion].join(' · ')),
            ]),
          ),
        ],
        if (ties.isNotEmpty) ...[
          const SectionLabel('Connections'),
          Wrap(spacing: 8, runSpacing: 8, children: [
            for (final (id, name, relation, out) in ties)
              ActionChip(
                avatar: Avatar(name, size: 24),
                label: Text(out ? '$relation $name' : '$name · $relation', style: Txt.body),
                backgroundColor: Palette.chip,
                side: BorderSide.none,
                shape: const StadiumBorder(),
                onPressed: () => Navigator.of(context).push(MaterialPageRoute<void>(
                    builder: (_) => PersonScreen(id, name))),
              ),
          ]),
        ],
        const SectionLabel('Timeline'),
        _Timeline(card),
      ],
    );
  }
}

class _Line extends StatelessWidget {
  const _Line(this.icon, this.title, this.sub, {this.selectable = false, this.actions});

  final IconData icon;
  final String title;
  final String sub;
  final bool selectable;
  final Widget? actions;

  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.symmetric(vertical: 6),
        child: Row(children: [
          Icon(icon, size: 20, color: Palette.purple.ink),
          const SizedBox(width: 10),
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              selectable ? SelectableText(title, style: Txt.strong)
                  : Text(title, style: Txt.strong),
              Text(sub, style: Txt.small),
            ]),
          ),
          ?actions,
        ]),
      );
}

/// Call, message or write to a stored contact, in the phone's own app.
class ContactActions extends StatelessWidget {
  const ContactActions(this.contact, {super.key});

  final Contact contact;

  Future<void> _open(BuildContext context, String scheme) async {
    final value = contact.value.trim();
    final to = scheme == 'mailto' ? value : value.replaceAll(RegExp(r'[^0-9+*#]'), '');
    var opened = false;
    try {
      opened = await launchUrl(Uri(scheme: scheme, path: to));
    } on PlatformException {
      // no app for it: said below
    }
    if (!opened && context.mounted) showDone(context, 'No app on this phone opens that');
  }

  @override
  Widget build(BuildContext context) => Row(mainAxisSize: MainAxisSize.min, children: [
        for (final (scheme, icon, label) in switch (contact.channel) {
          'phone' => const [('tel', Icons.call_rounded, 'Call'),
              ('sms', Icons.sms_rounded, 'Message')],
          'email' => const [('mailto', Icons.mail_rounded, 'Email')],
          _ => const <(String, IconData, String)>[],
        })
          IconButton(
            tooltip: label,
            icon: Icon(icon, color: Palette.mint.ink),
            onPressed: () => _open(context, scheme),
          ),
      ]);
}

/// The card's facts, with older pages fetched by the server's keyset link.
class _Timeline extends StatefulWidget {
  const _Timeline(this.card);

  final PersonCard card;

  @override
  State<_Timeline> createState() => _TimelineState();
}

class _TimelineState extends State<_Timeline> {
  late List<CardFact> _facts = widget.card.facts;
  late int? _before = widget.card.nextBefore;
  bool _loading = false;

  @override
  void didUpdateWidget(_Timeline old) {
    super.didUpdateWidget(old);
    _facts = widget.card.facts;
    _before = widget.card.nextBefore;
  }

  Future<void> _older() async {
    setState(() => _loading = true);
    try {
      final page = await Services.of(context).api.card(widget.card.entityId, before: _before);
      setState(() {
        _facts = [..._facts, ...page.facts];
        _before = page.nextBefore;
      });
    } on Object catch (e) {
      if (mounted) showError(context, e);
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    if (_facts.isEmpty) return const Text('Nothing yet.', style: Txt.small);
    final api = Services.of(context).api;
    return Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
      for (final f in _facts)
        Padding(
          padding: const EdgeInsets.only(bottom: 8),
          child: Bubble(
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
            onTap: () => WhyScreen.open(context, f.factId),
            child: Row(children: [
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Text(f.text, style: Txt.body),
                  if (f.label != null || f.entity != widget.card.name)
                    Text([
                      if (f.entity != widget.card.name) f.entity,
                      ?f.label,
                    ].join(' · '), style: Txt.small),
                ]),
              ),
              if (f.isLoop)
                IconButton(
                  tooltip: 'Done',
                  icon: Icon(Icons.check_circle_outline_rounded, color: Palette.mint.ink),
                  onPressed: () => act(context, () => api.resolveLoop(f.factId), done: '✓ done'),
                ),
            ]),
          ),
        ),
      if (_before != null)
        Center(child: Pill(_loading ? 'Loading…' : 'Show older',
            onPressed: _loading ? null : _older)),
    ]);
  }
}
