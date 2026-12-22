import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/errors.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// The pairs an import could not decide (`GET /same-person`). Joining two
/// cards is never done alone and cannot be tapped back, so every way of
/// doing it is the user's.
class SamePersonScreen extends StatelessWidget {
  const SamePersonScreen({super.key});

  Future<void> _joinAll(BuildContext context, List<SamePerson> sure) async {
    final yes = await confirm(context,
        title: sure.length == 1 ? 'Merge this one?' : 'Merge these ${sure.length}?',
        body: sure.take(6).map((q) => '${q.a.name} and ${q.b.name}').join('\n') +
            (sure.length > 6 ? '\nand ${sure.length - 6} more' : ''),
        yes: 'Merge', no: 'Not yet');
    if (!yes || !context.mounted) return;
    final api = Services.of(context).api;
    await act(context, () async {
      for (final q in sure) {
        try {
          await api.answerSamePerson(q.id, same: true);
        } on Refused catch (e) {
          if (!e.notFound) rethrow;     // an earlier merge of these answered it
        }
      }
      return true;
    }, done: '✓ merged');
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Same person?')),
        body: Loader<SamePersonPage>(
          load: Services.of(context).api.samePerson,
          builder: (context, page, _) {
            final sure = [for (final q in page.questions) if (q.shareContact) q];
            return ListView(
              physics: const AlwaysScrollableScrollPhysics(),
              padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
              children: [
                if (page.questions.isEmpty)
                  const EmptyState(title: 'All sorted',
                      body: "When an import isn't sure who is who, I'll ask here.")
                else ...[
                  Text('${page.total == 1 ? 'One pair' : '${page.total} pairs'} from your '
                      'contacts. I never merge on my own, so you decide.', style: Txt.small),
                  if (sure.length > 1) ...[
                    const SizedBox(height: 12),
                    Pill('Merge the ${sure.length} that share a number or email', filled: true,
                        onPressed: () => _joinAll(context, sure)),
                  ],
                  for (final q in page.questions) ...[
                    const SizedBox(height: 14),
                    _Pair(q, key: ValueKey(q.id)),
                  ],
                ],
              ],
            );
          },
        ),
      );
}

class _Pair extends StatelessWidget {
  const _Pair(this.question, {super.key});

  final SamePerson question;

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    void answer(bool same) => act(context,
        () => api.answerSamePerson(question.id, same: same),
        done: same ? '✓ one person: ${question.a.name}' : '✓ two people');
    Widget side(SameSide s) => Expanded(
          child: Column(children: [
            Avatar(s.name),
            const SizedBox(height: 6),
            Text(s.name, style: Txt.strong, textAlign: TextAlign.center),
            for (final line in [?s.hint, ...s.contacts])
              Text(line, style: Txt.small, textAlign: TextAlign.center),
          ]),
        );
    return Bubble(
      child: Column(children: [
        Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
          side(question.a),
          const SizedBox(width: 12),
          side(question.b),
        ]),
        const SizedBox(height: 10),
        Text(question.shareContact ? 'They share a number or email'
            : 'The same name, different numbers', style: Txt.small),
        const SizedBox(height: 10),
        Wrap(spacing: 8, runSpacing: 8, alignment: WrapAlignment.center, children: [
          Pill('Two people', onPressed: () => answer(false)),
          Pill('Same person', filled: true, tone: Palette.mint, onPressed: () => answer(true)),
        ]),
      ]),
    );
  }
}

/// The way there from People: shown only while something waits.
class SamePersonBanner extends StatelessWidget {
  const SamePersonBanner(this.waiting, {super.key});

  final int waiting;

  @override
  Widget build(BuildContext context) => Notice(
        tone: Palette.yellow,
        leading: CircleAvatar(
          radius: 17,
          backgroundColor: Palette.surface,
          child: Text('$waiting', style: Txt.row.copyWith(color: Palette.yellow.ink)),
        ),
        title: waiting == 1 ? 'Are these two the same person?' : 'Same person?',
        detail: waiting == 1 ? 'One pair to check' : '$waiting pairs to check',
        onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(
            builder: (_) => const SamePersonScreen())),
      );
}
