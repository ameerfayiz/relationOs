import 'dart:convert';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../people/same_person_screen.dart';
import 'phone_settings.dart';

/// Your data: bring it in, take it out, erase it. Every erase asks first —
/// the server never does.
class SettingsScreen extends StatelessWidget {
  const SettingsScreen({super.key});

  Future<void> _export(BuildContext context) async {
    final Services(:api, :files) = Services.of(context);
    await act(context, () async {
      final dump = await api.export();
      await files.save('relationos-export.json', jsonEncode(dump));
      return dump;
    });
  }

  Future<void> _erase(BuildContext context, {required bool account}) async {
    final services = Services.of(context);
    final sure = await confirm(context,
        title: account ? 'Delete your account?' : 'Clear everything?',
        body: account
            ? 'Every memory, every sign-in and this account are erased. This cannot be undone.'
            : 'Everyone you told me about and everything you said is erased. Your account '
                'stays. This cannot be undone.',
        yes: account ? 'Delete my account' : 'Clear everything');
    if (!sure || !context.mounted) return;
    final gone = await act(context, () => services.api.clear(account: account),
        done: account ? 'Your account is gone' : 'All cleared');
    if (gone == null) return;
    // What was said but not sent yet is part of "everything".
    for (final c in [...services.outbox.waiting, ...services.outbox.failed]) {
      await services.outbox.discard(c);
    }
    if (!account) return;
    if (context.mounted) Navigator.of(context).popUntil((r) => r.isFirst);
    await services.account.signOut();
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Settings')),
        body: ListView(
          padding: const EdgeInsets.fromLTRB(16, 4, 16, 48),
          children: [
            const Bubble(
              tone: Palette.purple,
              child: Text('I only remember what you tell me. You can take it all with you, '
                  'or erase it, whenever you like.', style: Txt.body),
            ),
            const SectionLabel('This phone'),
            const PhoneSettings(),
            const SectionLabel('Bring in'),
            const ImportOptions(),
            const SectionLabel('Your data'),
            Bubble(
              onTap: () => _export(context),
              child: const _Row(Icons.ios_share_rounded, 'Export everything',
                  'One file with all of it'),
            ),
            const SectionLabel('Time zone'),
            const Text('Follows this phone, so “tomorrow” is always yours.', style: Txt.small),
            const SectionLabel('Start over'),
            Wrap(spacing: 8, runSpacing: 8, children: [
              Pill('Clear everything', tone: Palette.coral,
                  onPressed: () => _erase(context, account: false)),
              Pill('Delete my account', tone: Palette.coral,
                  onPressed: () => _erase(context, account: true)),
            ]),
          ],
        ),
      );
}

/// Contacts, a calendar, a WhatsApp chat: each a file the user chooses. They
/// only ever add. Shared by settings and the first-run welcome.
class ImportOptions extends StatelessWidget {
  const ImportOptions({super.key});

  static const _kinds = [
    ('contacts', Icons.contacts_rounded, 'Contacts', 'A .vcf or .csv file'),
    ('calendar', Icons.calendar_month_rounded, 'Calendar', 'An .ics file: who you met, who is next'),
    ('chat', Icons.forum_rounded, 'A WhatsApp chat', 'Only the days you talked, never the words'),
  ];

  Future<void> _import(BuildContext context, String what) async {
    final Services(:api, :files) = Services.of(context);
    final file = await act(context, () async => (picked: await files.pick()));
    final picked = file?.picked;
    if (picked == null || !context.mounted) return;
    showDone(context, 'Reading ${picked.name}…');
    var result = await act(context, () => api.import(what, picked.name, picked.bytes));
    if (result != null && result.ambiguous.isNotEmpty && context.mounted) {
      final who = await _which(context, result.ambiguous);
      if (who == null || !context.mounted) return;
      result = await act(context,
          () => api.import(what, picked.name, picked.bytes, entityId: who));
    }
    if (result == null || !context.mounted) return;
    showDone(context, _said(what, result));
    if (result.unsure > 0) {
      await Navigator.of(context).push(MaterialPageRoute<void>(
          builder: (_) => const SamePersonScreen()));
    }
  }

  static String _said(String what, ImportResult r) => switch (what) {
        'chat' => r.days == 0 ? 'Nothing new with ${r.name}'
            : '${r.name}: logged ${r.days} ${r.days == 1 ? 'day' : 'days'} you talked',
        'calendar' => '${r.events} meetings · ${r.people} new people',
        _ => '${r.people} new people · ${r.known} already known',
      };

  static Future<int?> _which(BuildContext context, List<Candidate> people) => showDialog<int>(
        context: context,
        builder: (context) => SimpleDialog(
          title: const Text('Who is this chat with?'),
          children: [
            for (final c in people)
              SimpleDialogOption(
                onPressed: () => Navigator.pop(context, c.id),
                child: Text([c.name, ?c.hint].join(' · '), style: Txt.body),
              ),
          ],
        ),
      );

  @override
  Widget build(BuildContext context) => Column(children: [
        for (final (what, icon, title, sub) in _kinds)
          Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: Bubble(
              onTap: () => _import(context, what),
              child: _Row(icon, title, sub),
            ),
          ),
      ]);
}

class _Row extends StatelessWidget {
  const _Row(this.icon, this.title, this.sub);

  final IconData icon;
  final String title;
  final String sub;

  @override
  Widget build(BuildContext context) => Row(children: [
        Icon(icon, color: Palette.purple.ink),
        const SizedBox(width: 12),
        Expanded(
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text(title, style: Txt.strong),
            Text(sub, style: Txt.small),
          ]),
        ),
      ]);
}
