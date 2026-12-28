import 'package:flutter/services.dart' show PlatformException;
import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../today/actions.dart';
import 'circle_screen.dart';
import 'manage.dart';
import 'map_view.dart';
import 'photos.dart';
import 'rename.dart';
import 'why_screen.dart';

/// One person (or thing, or circle): the card the server builds — the
/// top-3 briefing, the rhythm, the last touch, contacts, gifts — their
/// connections (`GET /graph`) and their timeline, newest first. The pencil
/// renames it, whatever it is; ⋮ is what a long press on it offers elsewhere.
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

  /// This page's card is gone: show the one that took its place, or go back.
  void _leave(Gone? gone) {
    if (gone == null || !mounted) return;
    final navigator = Navigator.of(context);
    if (gone.into case final id?) {
      navigator.pushReplacement(MaterialPageRoute<void>(
          builder: (_) => PersonScreen(id, gone.name)));
    } else {
      navigator.pop();
    }
  }

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    final entityId = widget.entityId;
    final card = _card;
    return Scaffold(
      appBar: AppBar(
        // Once the card is here the name stands large on the page itself.
        title: card == null ? Text(widget.name) : null,
        actions: [
          if (card != null && card.kind != 'self') ...[
            IconButton(
              tooltip: 'Rename',
              icon: const Icon(Icons.edit_rounded),
              onPressed: () async => _leave(await rename(context, card.entityId, card.name)),
            ),
            IconButton(
              tooltip: 'More',
              icon: const Icon(Icons.more_vert_rounded),
              onPressed: () async => _leave(await manage(context, card.entityId, card.name,
                  kind: card.kind, archived: card.archived)),
            ),
          ],
        ],
      ),
      body: Loader<(PersonCard, Graph, EntityPage?)>(
        load: () async {
          final (card, graph) = await (api.card(entityId), api.graph(entityId)).wait;
          final members = card.kind == 'group'
              ? await api.entities(circle: entityId, limit: 100) : null;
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
  final EntityPage? members;

  Named get _named => (id: card.entityId, name: card.kind == 'self' ? 'You' : card.name);

  void _go(BuildContext context, Widget screen) => Navigator.of(context)
      .push(MaterialPageRoute<void>(builder: (_) => screen));

  /// Everyone tied to them, as "Nisha · daughter": who, and what they are to
  /// whoever this page is about.
  /// Its own members, and the circles they are in, are listed above.
  List<({int id, String name, String relation, String kind})> _ties() {
    final inside = {for (final m in members?.entities ?? const <EntityRow>[]) m.id};
    final circles = {for (final c in card.circles) c.edgeId};
    final nodes = {for (final n in graph.nodes) n.id: n};
    return [
      for (final e in graph.edges)
        if (circles.contains(e.edgeId)) ...[]
        else if (e.a == card.entityId)
          (id: e.b, name: nodes[e.b]?.shown ?? e.bName, relation: e.bIs,
              kind: nodes[e.b]?.kind ?? '')
        else if (e.b == card.entityId && !inside.contains(e.a))
          (id: e.a, name: nodes[e.a]?.shown ?? e.aName, relation: e.aIs,
              kind: nodes[e.a]?.kind ?? ''),
    ];
  }

  @override
  Widget build(BuildContext context) {
    final briefing = card.briefingFacts;
    final ties = _ties();
    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 0, 16, 48),
      children: [
        _Who(card),
        if (card.archived) ...[
          const SizedBox(height: 14),
          Notice(
            leading: const RoundIcon(Icons.archive_rounded, Palette.yellow, size: 36),
            title: 'Archived',
            detail: 'Out of your lists, no reminders. Tap to bring back.',
            tone: Palette.yellow,
            onTap: () => setArchived(context, card.entityId, archived: false),
          ),
        ],
        if (card.touchable) ...[
          const SizedBox(height: 14),
          TouchTiles(card.entityId, card.name),
        ],
        PhotoStrip(card),
        if (members case final members?) ...[
          SectionLabel("Who's in · ${members.total}"),
          Wrap(spacing: 8, runSpacing: 8, crossAxisAlignment: WrapCrossAlignment.center,
              children: [
            for (final m in members.entities)
              TieChip(m.shown, onTap: () => _go(context, PersonScreen(m.id, m.shown)),
                  onLongPress: m.isYou ? null
                      : () => manage(context, m.id, m.name, kind: m.kind),
                  onRemove: m.edgeId == null ? null : () => leaveCircle(
                      context, m.edgeId!, (id: m.id, name: m.shown), _named)),
            Pill('Add people', icon: Icons.add_rounded, onPressed: () => _go(context,
                CircleScreen(circle: _named, inside: members.entities))),
          ]),
        ],
        if (briefing.isNotEmpty) ...[
          const SectionLabel('Before you meet'),
          RowCard([for (final (i, f) in briefing.indexed) _Brief(i, f)]),
        ],
        if (card.rhythmic) ...[
          const SectionLabel('Keep in touch'),
          RhythmChips(card.entityId, current: card.everyDays),
          if (card.kind == 'group')
            const Padding(
              padding: EdgeInsets.only(top: 6),
              child: Text('A rhythm on a circle reaches everyone in it.', style: Txt.small),
            ),
        ],
        if (card.touchable || card.kind == 'self') ...[
          const SectionLabel('Circles'),
          Wrap(spacing: 8, runSpacing: 8, crossAxisAlignment: WrapCrossAlignment.center,
              children: [
            for (final c in card.circles)
              TieChip(c.name, onTap: () => _go(context, PersonScreen(c.entityId, c.name)),
                  onLongPress: () => manage(context, c.entityId, c.name, kind: 'group'),
                  onRemove: () => leaveCircle(
                      context, c.edgeId, _named, (id: c.entityId, name: c.name))),
            Pill('Add to a circle', icon: Icons.add_rounded, onPressed: () => _go(context,
                CirclesOfScreen(_named, you: card.kind == 'self'))),
          ]),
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
            for (final t in ties)
              TieChip(t.name, relation: t.relation,
                  onTap: () => _go(context, PersonScreen(t.id, t.name)),
                  onLongPress: t.kind == 'self' ? null
                      : () => manage(context, t.id, t.name, kind: t.kind)),
          ]),
        ],
        const SizedBox(height: 14),
        OutlinedButton.icon(
          onPressed: () => _go(context, MapScreen(card.entityId, card.name)),
          icon: const Icon(Icons.hub_outlined, size: 18),
          label: Text(card.kind == 'self' ? 'See your map' : 'See ${card.name} on your map',
              style: Txt.row.copyWith(fontSize: 14, color: Palette.purple.ink)),
          style: OutlinedButton.styleFrom(
            foregroundColor: Palette.purple.ink,
            alignment: Alignment.centerLeft,
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 13),
            side: const BorderSide(color: Palette.ring, width: 2),
            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(20)),
          ),
        ),
        const SectionLabel('Timeline'),
        _Timeline(card),
      ],
    );
  }
}

/// The head of the page: who it is, and how you two are doing.
class _Who extends StatelessWidget {
  const _Who(this.card);

  final PersonCard card;

  @override
  Widget build(BuildContext context) {
    final self = card.kind == 'self';
    final rhythm = switch (card.rhythm) {
      Rhythm(circle: final circle?, :final phrase) => '$phrase with $circle',
      final r => r?.phrase,
    };
    final touch = switch (card.lastTouch) {
      final t? => 'last ${t.channel} ${t.ago}',
      null => card.touchable ? 'no conversation logged yet' : null,
    };
    final status = [?rhythm, ?touch].join(' · ');
    final about = [?card.kindWord, ?card.hint].join(' · ');
    return Column(children: [
      Avatar(card.name, size: 84, photo: card.photos.isEmpty ? null
          : ServerPhoto.small(context, card.photos.first.id)),
      const SizedBox(height: 8),
      Text(self ? 'You' : card.name, textAlign: TextAlign.center,
          style: Txt.title.copyWith(fontSize: 26)),
      if (about.isNotEmpty) Text(about, textAlign: TextAlign.center, style: Txt.small),
      if (card.also.isNotEmpty)
        Text('also ${card.also.join(', ')}', textAlign: TextAlign.center, style: Txt.small),
      if (status.isNotEmpty)
        Padding(
          padding: const EdgeInsets.only(top: 8),
          child: Tag(status[0].toUpperCase() + status.substring(1), Palette.mint),
        ),
    ]);
  }
}

/// One of the three things worth knowing before you meet.
class _Brief extends StatelessWidget {
  const _Brief(this.at, this.fact);

  final int at;
  final CardFact fact;

  @override
  Widget build(BuildContext context) {
    final tone = const [Palette.mint, Palette.yellow, Palette.coral][at % 3];
    return CardRow(
      leading: CircleAvatar(
        radius: 13,
        backgroundColor: tone.wash,
        child: Text('${at + 1}', style: Txt.row.copyWith(color: tone.ink, fontSize: 13)),
      ),
      title: fact.title,
      detail: fact.label,
      onTap: () => WhyScreen.open(context, fact.factId),
      trailing: [
        Text('Why?', style: Txt.sub.copyWith(
            color: Palette.purple.ink, fontWeight: FontWeight.w900)),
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
      RowCard([
        for (final f in _facts)
          CardRow(
            leading: SizedBox(width: 54, child: Text(f.said ?? '', style: Txt.sub)),
            title: f.title,
            detail: [
              if (f.entity != widget.card.name) f.entity,
              ?f.label,
            ].join(' · '),
            onTap: () => WhyScreen.open(context, f.factId),
            trailing: [
              if (f.isLoop) TickRing(onPressed: () => act(context,
                  () => api.resolveLoop(f.factId), done: '✓ done'))
              else const SizedBox.shrink(),
            ],
          ),
      ]),
      const SizedBox(height: 12),
      if (_before != null)
        Center(child: Pill(_loading ? 'Loading…' : 'Show older',
            onPressed: _loading ? null : _older)),
    ]);
  }
}
