import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../today/actions.dart';

/// One person (or thing, or circle): the card the server builds — the
/// top-3 briefing, the rhythm, the last touch, contacts, gifts — their
/// connections (`GET /graph`) and their timeline, newest first.
class PersonScreen extends StatelessWidget {
  const PersonScreen(this.entityId, this.name, {super.key});

  final int entityId;
  final String name;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Scaffold(
      appBar: AppBar(title: Text(name)),
      body: Loader<(PersonCard, Graph)>(
        load: () async {
          final (card, graph) = await (api.card(entityId), api.graph(entityId)).wait;
          return (card, graph);
        },
        builder: (context, data, _) => _Card(data.$1, data.$2),
      ),
    );
  }
}

class _Card extends StatelessWidget {
  const _Card(this.card, this.graph);

  final PersonCard card;
  final Graph graph;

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
    final ties = [
      for (final e in graph.edges)
        if (e.a == card.entityId) (e.b, e.bName, e.relation, true)
        else if (e.b == card.entityId) (e.a, e.aName, e.relation, false),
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
              if (status.isNotEmpty) Text(status, style: Txt.small),
            ]),
          ),
        ]),
        if (card.touchable) ...[
          const SizedBox(height: 14),
          TouchChips(card.entityId, card.name),
          const SectionLabel('Keep in touch'),
          RhythmChips(card.entityId, current: card.everyDays),
        ],
        if (briefing.isNotEmpty) ...[
          const SectionLabel('Before you meet'),
          Bubble(
            child: Column(children: [
              for (final (i, f) in briefing.indexed)
                Padding(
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
                  ]),
                ),
            ]),
          ),
        ],
        if (card.contacts.isNotEmpty || card.gifts.isNotEmpty) ...[
          const SectionLabel('Phone, email & gifts'),
          Bubble(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              for (final c in card.contacts)
                _Line(Icons.contact_phone_rounded, c.value, c.channel, selectable: true),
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
  const _Line(this.icon, this.title, this.sub, {this.selectable = false});

  final IconData icon;
  final String title;
  final String sub;
  final bool selectable;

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
        ]),
      );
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
            child: Row(children: [
              Expanded(
                child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  Text(f.text, style: Txt.body),
                  if (f.eventDate != null || f.entity != widget.card.name)
                    Text([
                      if (f.entity != widget.card.name) f.entity,
                      if (f.eventDate != null) [f.eventDate, ?f.eventTime].join(' '),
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
