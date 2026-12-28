import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../people/photos.dart';

/// What Pip answers to one message, by the intent the SERVER decided
/// (invariant 9): a receipt, a "which X?", an answer, a fix, photos, a greeting.
class MessageResultView extends StatelessWidget {
  const MessageResultView(this.result, {super.key, this.onFix});

  final MessageResult result;

  /// "Fix": the user wants to say what was wrong (focuses the composer).
  final VoidCallback? onFix;

  @override
  Widget build(BuildContext context) {
    final r = result;
    if (r.isQuestion) {
      return PipSays(r.answer ?? "I don't know that yet.", mood: Mood.happy);
    }
    if (r.isChitchat) return PipSays(r.reply ?? 'Hi!', mood: Mood.happy);
    if (r.isCorrection) return CorrectionView(r.correction);
    if (r.isNote) return NoteResultView(r.note, onFix: onFix);
    if (r.isPhoto) return PhotosOf(r.person ?? '');
    return const PipSays('Got it.');
  }
}

/// Pip's speech bubble.
class PipSays extends StatelessWidget {
  const PipSays(this.text, {super.key, this.mood = Mood.idle, this.tone, this.child});

  final String text;
  final Mood mood;
  final Tone? tone;
  final Widget? child;

  @override
  Widget build(BuildContext context) => Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Pip(mood: mood, size: 40),
          const SizedBox(width: 10),
          Expanded(
            child: Bubble(
              tone: tone,
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(text, style: Txt.body),
                ?child,
              ]),
            ),
          ),
        ],
      );
}

/// A note's answer: parked on a question, or saved with its receipt.
class NoteResultView extends StatefulWidget {
  const NoteResultView(this.result, {super.key, this.onFix});

  final NoteResult result;
  final VoidCallback? onFix;

  @override
  State<NoteResultView> createState() => _NoteResultViewState();
}

class _NoteResultViewState extends State<NoteResultView> {
  late NoteResult _result = widget.result;

  @override
  Widget build(BuildContext context) {
    final r = _result;
    if (r.parked) {
      return WhichCard(
        r.pendingReferences.first,
        onAnswered: (answer) => setState(() => _result = answer),
      );
    }
    return Receipt(r, onFix: widget.onFix);
  }
}

/// "Which Arjun did you mean?" — invariant 3 as a card: every candidate the
/// server listed, described by its own hint, plus "someone new" when the
/// name may be a new person. Nothing is saved until the user chooses.
class WhichCard extends StatefulWidget {
  const WhichCard(this.reference, {super.key, required this.onAnswered, this.transcript});

  final Reference reference;
  final String? transcript;
  final void Function(NoteResult answer) onAnswered;

  @override
  State<WhichCard> createState() => _WhichCardState();
}

class _WhichCardState extends State<WhichCard> {
  bool _busy = false;

  Future<void> _choose(int? candidateId) async {
    setState(() => _busy = true);
    final answer = await act(context,
        () => Services.of(context).api.selectReference(widget.reference.id, candidateId));
    if (!mounted) return;
    setState(() => _busy = false);
    if (answer != null) widget.onAnswered(answer);
  }

  @override
  Widget build(BuildContext context) {
    final ref = widget.reference;
    final conflict = ref.conflict;
    final existing = conflict?['existing'] as Map<String, Object?>?;
    final why = conflict != null
        ? '${ref.reference}\'s ${conflict['relation']} on record is '
            '${existing?['name'] ?? '…'} — this says ${conflict['claimed'] ?? '…'}.'
        : ref.suspectedNew
            ? 'Sounds like a different ${ref.reference}.'
            : null;
    final quoted = widget.transcript ?? ref.transcript;
    return PipSays(
      'Which ${ref.reference} did you mean?',
      mood: Mood.alert,
      tone: Palette.purple,
      child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
        if (why != null) Padding(
            padding: const EdgeInsets.only(top: 6), child: Text(why, style: Txt.small)),
        if (quoted != null) Padding(
            padding: const EdgeInsets.only(top: 6),
            child: Text('“$quoted”', style: Txt.small.copyWith(fontStyle: FontStyle.italic),
                maxLines: 3, overflow: TextOverflow.ellipsis)),
        const SizedBox(height: 10),
        for (final c in ref.candidates)
          Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: Bubble(
              padding: const EdgeInsets.all(12),
              onTap: _busy ? null : () => _choose(c.id),
              child: Row(children: [
                Avatar(c.name, size: 36),
                const SizedBox(width: 10),
                Expanded(
                  child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                    Text(c.name, style: Txt.strong),
                    Text([?c.kindWord, ?c.hint].join(' · '),
                        style: Txt.small),
                  ]),
                ),
              ]),
            ),
          ),
        if (ref.allowNew)
          Align(
            alignment: Alignment.centerLeft,
            child: Pill('Someone new', icon: Icons.person_add_alt_1_rounded,
                onPressed: _busy ? null : () => _choose(null)),
          ),
        const SizedBox(height: 6),
        const Text('Nothing is saved until you choose.', style: Txt.small),
      ]),
    );
  }
}

/// "Saved! Here's what I kept": every row the note wrote (facts, gifts,
/// connections, contacts, nicknames) and, when it finished an open to-do,
/// the offer to tick it off.
class Receipt extends StatelessWidget {
  const Receipt(this.result, {super.key, this.onFix});

  final NoteResult result;
  final VoidCallback? onFix;

  @override
  Widget build(BuildContext context) {
    final r = result;
    if (r.wroteNothing && r.known.isNotEmpty) {
      return PipSays(
        'I already have that',
        mood: Mood.happy,
        tone: Palette.mint,
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          for (final p in r.known)
            Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Text.rich(TextSpan(children: [
                TextSpan(text: p.name, style: Txt.strong),
                if (p.hint case final hint?) TextSpan(text: ' · $hint', style: Txt.body),
              ])),
            ),
        ]),
      );
    }
    if (r.wroteNothing) {
      return const PipSays('Nothing worth saving from that — tell me about someone?');
    }
    final lines = <(IconData, String, String)>[
      for (final f in r.facts)
        (f.isLoop ? Icons.check_box_outline_blank_rounded : Icons.circle,
            f.name, f.text),
      for (final g in r.gifts)
        (Icons.card_giftcard_rounded, g.name,
            '${g.direction == 'given' ? 'you gave' : 'gave you'} ${g.item}'),
      for (final e in r.edges) (Icons.swap_horiz_rounded, e.a, e.words),
      for (final c in r.contacts) (Icons.contact_phone_rounded, c.name, '${c.channel} ${c.value}'),
      for (final a in r.aliases) (Icons.edit_rounded, a.name, 'also “${a.alias}”'),
      for (final p in r.named) (Icons.favorite_rounded, p.name, p.hint ?? 'now has a name'),
    ];
    return PipSays(
      r.replayed ? 'Already saved — here it is.' : "Saved! Here's what I kept",
      mood: Mood.happy,
      tone: Palette.mint,
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        if (r.transcript != null) Padding(
            padding: const EdgeInsets.only(top: 6),
            child: Text('“${r.transcript}”',
                style: Txt.small.copyWith(fontStyle: FontStyle.italic))),
        const SizedBox(height: 8),
        for (final (icon, who, what) in lines)
          Padding(
            padding: const EdgeInsets.symmetric(vertical: 3),
            child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Padding(
                padding: const EdgeInsets.only(top: 3, right: 8),
                child: Icon(icon, size: icon == Icons.circle ? 8 : 16, color: Palette.mint.ink),
              ),
              Expanded(
                child: Text.rich(TextSpan(children: [
                  TextSpan(text: who, style: Txt.strong),
                  TextSpan(text: ' · $what', style: Txt.body),
                ])),
              ),
            ]),
          ),
        for (final offer in r.loopOffers) LoopOfferCard(offer),
        if (onFix != null)
          Padding(
            padding: const EdgeInsets.only(top: 8),
            child: Pill('Fix', icon: Icons.edit_rounded, tone: Palette.mint, onPressed: onFix),
          ),
      ]),
    );
  }
}

/// "Does that finish this?" — offered, never closed for the user.
class LoopOfferCard extends StatefulWidget {
  const LoopOfferCard(this.offer, {super.key});

  final LoopOffer offer;

  @override
  State<LoopOfferCard> createState() => _LoopOfferCardState();
}

class _LoopOfferCardState extends State<LoopOfferCard> {
  bool? _done;

  @override
  Widget build(BuildContext context) {
    final o = widget.offer;
    return Padding(
      padding: const EdgeInsets.only(top: 10),
      child: Bubble(
        padding: const EdgeInsets.all(12),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          const Text('DOES THAT FINISH THIS?', style: Txt.label),
          const SizedBox(height: 4),
          Text('${o.text} · ${o.name}', style: Txt.strong),
          const SizedBox(height: 8),
          if (_done == null)
            Wrap(spacing: 8, children: [
              Pill('Yes, done', filled: true, tone: Palette.mint, onPressed: () async {
                final ok = await act(context,
                    () => Services.of(context).api.resolveLoop(o.factId));
                if (ok != null && mounted) setState(() => _done = true);
              }),
              Pill('Not yet', onPressed: () => setState(() => _done = false)),
            ])
          else
            Text(_done! ? '✓ ticked off' : 'still open', style: Txt.small),
        ]),
      ),
    );
  }
}

/// "Fixed!": what a correction replaced, and what it is not sure about.
class CorrectionView extends StatelessWidget {
  const CorrectionView(this.result, {super.key});

  final CorrectionResult result;

  @override
  Widget build(BuildContext context) {
    final r = result;
    final moved = r.reattributed;
    final title = moved != null
        ? 'Got it — moved ${moved['moved_facts']} fact(s) to '
            '${moved['target_existed'] == true ? '' : 'a new '}${moved['name']}.'
        : r.retractedFacts.isEmpty && r.facts.isEmpty && r.removedNames.isEmpty
            ? (r.hint ?? "I couldn't tell what to fix — say it another way?")
            : 'Fixed!';
    return PipSays(title, mood: Mood.happy, tone: Palette.mint,
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          const SizedBox(height: 6),
          for (final f in r.retractedFacts)
            Text('${f['text']}', style: Txt.small.copyWith(
                decoration: TextDecoration.lineThrough)),
          if (r.removedNames.isNotEmpty)
            Text('Removed: ${r.removedNames.join(', ')}', style: Txt.strong),
          for (final f in r.facts) Text('${f.name} · ${f.text}', style: Txt.strong),
          if (r.pendingRetractions.isNotEmpty)
            Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Text(
                  'I kept ${r.pendingRetractions.map((p) => '“${p['text']}”').join(', ')} '
                  "too — I wasn't sure it's wrong.", style: Txt.small),
            ),
          if (r.retractedFacts.isNotEmpty)
            const Padding(
              padding: EdgeInsets.only(top: 6),
              child: Text('The old version stays in history, marked as replaced.',
                  style: Txt.small),
            ),
        ]));
  }
}
