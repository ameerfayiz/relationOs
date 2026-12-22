import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// "Why do you think this?" (`GET /facts/{id}`): the fact, and every version
/// of it in the user's own words — with the ways to put it right.
class WhyScreen extends StatelessWidget {
  const WhyScreen(this.factId, {super.key});

  final int factId;

  static Future<void> open(BuildContext context, int factId) => Navigator.of(context)
      .push(MaterialPageRoute<void>(builder: (_) => WhyScreen(factId)));

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Why I think this')),
        body: Loader<FactHistory>(
          load: () => Services.of(context).api.factHistory(factId),
          builder: (context, history, _) => _Why(history),
        ),
      );
}

class _Why extends StatelessWidget {
  const _Why(this.fact);

  final FactHistory fact;

  Future<void> _write(BuildContext context, Future<Object?> Function() write,
      String done) async {
    if (await act(context, write, done: done) != null && context.mounted) {
      Navigator.of(context).pop();
    }
  }

  @override
  Widget build(BuildContext context) {
    final Services(:api, :composer) = Services.of(context);
    final you = fact.entity == 'me';
    final who = you ? 'you' : fact.entity;
    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
      children: [
        Bubble(
          tone: Palette.purple,
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text([you ? 'You' : fact.entity, ?fact.label].join(' · '), style: Txt.small),
            Text(fact.text, style: Txt.heading),
            if (!fact.active) const Text('No longer current.', style: Txt.small),
          ]),
        ),
        const SectionLabel('Where it came from'),
        for (final (i, s) in fact.sources.indexed)
          Padding(
            padding: const EdgeInsets.only(bottom: 10),
            child: Bubble(
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text([i == 0 ? 'You said' : 'Before that, you said', ?s.said, ?s.ago]
                    .join(' · '), style: Txt.small),
                const SizedBox(height: 6),
                Text(s.words == null ? 'I no longer have the words.' : '“${s.words}”',
                    style: Txt.body.copyWith(fontStyle: FontStyle.italic)),
                if (i > 0) ...[
                  const SizedBox(height: 6),
                  Text([s.text, ?s.label].join(' · '), style: Txt.small.copyWith(
                      decoration: TextDecoration.lineThrough)),
                ],
              ]),
            ),
          ),
        if (fact.active) ...[
          const SectionLabel('Not right?'),
          Wrap(spacing: 8, runSpacing: 8, children: [
            Pill("That's wrong", icon: Icons.edit_rounded, filled: true,
                onPressed: () => composer.start(
                    you ? 'Actually, ' : 'Actually, ${fact.entity} ')),
            if (!you)
              Pill('A different ${fact.entity}', icon: Icons.call_split_rounded,
                  onPressed: () async {
                if (await confirm(context,
                    title: 'A different ${fact.entity}?',
                    body: 'What that note says moves to someone new who is also called '
                        '${fact.entity}.',
                    yes: 'Yes, someone else') && context.mounted) {
                  await _write(context, () => api.split(fact.factId),
                      'Moved to another ${fact.entity}');
                }
              }),
            Pill('Forget this', icon: Icons.delete_outline_rounded, tone: Palette.coral,
                onPressed: () async {
              if (await confirm(context,
                  title: 'Forget this?',
                  body: 'I will stop using “${fact.text}” about $who.',
                  yes: 'Forget it') && context.mounted) {
                await _write(context, () => api.forget(fact.factId), 'Forgotten');
              }
            }),
          ]),
        ],
      ],
    );
  }
}
