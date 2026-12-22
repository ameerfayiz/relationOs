import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../people/person_screen.dart';
import '../people/why_screen.dart';
import 'recap_screen.dart';
import 'settings_screen.dart';

/// You: the note-taker as the graph knows them (`GET /facts?person=me` —
/// computed by the server, no model unless the summary is on), the devices
/// signed in, the Telegram link, and sign out.
class YouScreen extends StatelessWidget {
  const YouScreen({super.key});

  @override
  Widget build(BuildContext context) {
    final Services(:api, :account) = Services.of(context);
    final you = Loader<(PersonCard, SessionPage)>(
      load: () async {
        final (me, sessions) = await (api.me(), api.sessions()).wait;
        return (me, sessions);
      },
      builder: (context, data, _) => _You(data.$1, data.$2),
    );
    final server = account.dev?.last?.server;
    if (server == null) return you;
    // Outside the Loader: a server that moved is exactly when this is needed.
    return Column(children: [
      ListTile(
        leading: Icon(Icons.wifi_rounded, color: Palette.purple.ink),
        title: const Text('Debug server', style: Txt.strong),
        subtitle: Text('$server', style: Txt.small),
        trailing: Pill('Change', onPressed: account.signOut),
      ),
      Expanded(child: you),
    ]);
  }
}

class _You extends StatelessWidget {
  const _You(this.me, this.sessions);

  final PersonCard me;
  final SessionPage sessions;

  void _open(BuildContext context, int id, String name) => Navigator.of(context)
      .push(MaterialPageRoute<void>(builder: (_) => PersonScreen(id, name)));

  @override
  Widget build(BuildContext context) {
    final services = Services.of(context);
    final profile = me.profile;
    final summary = me.summary;
    final pattern = profile?.pattern;
    final linked = sessions.providers.contains('telegram');
    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 12, 16, 120),
      children: [
        Row(children: [
          const Pip(mood: Mood.happy, size: 64),
          const SizedBox(width: 12),
          const Expanded(child: Text('You', style: Txt.title)),
          Pill('Settings', icon: Icons.settings_rounded, onPressed: () => Navigator.of(context)
              .push(MaterialPageRoute<void>(builder: (_) => const SettingsScreen()))),
        ]),
        const SizedBox(height: 14),
        Bubble(
          tone: Palette.yellow,
          onTap: () => Navigator.of(context).push(MaterialPageRoute<void>(
              builder: (_) => const RecapScreen())),
          child: const Row(children: [
            Icon(Icons.auto_awesome_rounded),
            SizedBox(width: 10),
            Expanded(child: Text("Pip's week", style: Txt.strong)),
            Icon(Icons.chevron_right_rounded),
          ]),
        ),
        if (summary != null && summary.sentences.isNotEmpty) ...[
          const SectionLabel('What I have learned'),
          Bubble(tone: Palette.purple, child: Text(summary.sentences.join(' '), style: Txt.body)),
        ],
        if (profile != null && profile.about.isNotEmpty) ...[
          const SectionLabel('About you'),
          Bubble(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              for (final f in profile.about)
                Padding(padding: const EdgeInsets.symmetric(vertical: 3),
                    child: InkWell(
                      onTap: () => WhyScreen.open(context, f.factId),
                      child: Text('· ${f.text}', style: Txt.body),
                    )),
            ]),
          ),
        ],
        if (profile != null && profile.relationships.isNotEmpty) ...[
          const SectionLabel('Your people'),
          Wrap(spacing: 8, runSpacing: 8, children: [
            for (final r in profile.relationships)
              ActionChip(
                avatar: Avatar(r.name, size: 24),
                label: Text(r.direction == 'out' ? '${r.relationWords} · ${r.name}'
                    : '${r.name} · ${r.relationWords}', style: Txt.body),
                backgroundColor: Palette.chip,
                side: BorderSide.none,
                shape: const StadiumBorder(),
                onPressed: () => _open(context, r.entityId, r.name),
              ),
          ]),
        ],
        if (pattern != null && pattern.touches > 0) ...[
          SectionLabel('Your last ${pattern.days} days'),
          Bubble(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text('${pattern.touches} catch-ups with ${pattern.people} '
                  '${pattern.people == 1 ? 'person' : 'people'}', style: Txt.strong),
              Text(pattern.channels.entries.map((e) => '${e.value} ${e.key}').join(' · '),
                  style: Txt.small),
              const SizedBox(height: 8),
              for (final t in pattern.top)
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  dense: true,
                  leading: Avatar(t.name, size: 32),
                  title: Text(t.name, style: Txt.strong),
                  trailing: Text('${t.days} ${t.days == 1 ? 'day' : 'days'}', style: Txt.small),
                  onTap: () => _open(context, t.entityId, t.name),
                ),
            ]),
          ),
        ],
        if (profile != null && profile.slipping.isNotEmpty) ...[
          const SectionLabel('Slipping'),
          for (final s in profile.slipping)
            ListTile(
              contentPadding: EdgeInsets.zero,
              leading: Avatar(s.name, size: 36),
              title: Text(s.name, style: Txt.strong),
              subtitle: Text('${s.days} days · you said ${s.phrase}', style: Txt.small),
              onTap: () => _open(context, s.entityId, s.name),
            ),
        ],
        if (services.account.dev == null) ...[
          const SectionLabel('Telegram'),
          Bubble(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(linked ? 'Linked — the bot and this app share your memories.'
                  : 'Use the bot too? Link it, and both open the same memories.',
                  style: Txt.body),
              const SizedBox(height: 10),
              if (!linked && services.telegramBot != null)
                Pill('Link Telegram', icon: Icons.link_rounded, filled: true,
                    onPressed: () => _link(context)),
              if (linked)
                Pill('Unlink Telegram', tone: Palette.coral, onPressed: () => act(context,
                    () => services.api.unlink('telegram'), done: 'Telegram unlinked')),
            ]),
          ),
          const SectionLabel('Signed in'),
          for (final s in sessions.sessions)
            ListTile(
              contentPadding: EdgeInsets.zero,
              leading: Icon(s.current ? Icons.smartphone_rounded : Icons.devices_other_rounded,
                  color: Palette.purple.ink),
              title: Text(s.current ? '${s.device} (this one)' : s.device, style: Txt.strong),
              subtitle: Text('${s.provider} · active ${s.active}', style: Txt.small),
              trailing: s.current
                  ? null
                  : IconButton(
                      tooltip: 'Sign out ${s.device}',
                      icon: const Icon(Icons.logout_rounded),
                      onPressed: () => act(context, () => services.api.endSession(s.id),
                          done: '${s.device} signed out'),
                    ),
            ),
          const SizedBox(height: 16),
          Center(
            child: Pill('Sign out', icon: Icons.logout_rounded, tone: Palette.coral,
                onPressed: services.account.signOut),
          ),
        ],
        const SizedBox(height: 12),
        const Center(
          child: Text('I only remember what you told me. Nothing here was guessed.',
              style: Txt.small, textAlign: TextAlign.center),
        ),
      ],
    );
  }

  /// Account linking: the app makes a code, the bot confirms it after the
  /// user taps — Telegram vouches for who is tapping, and the four digits
  /// shown on both screens show it is this phone's request.
  Future<void> _link(BuildContext context) async {
    final services = Services.of(context);
    final code = await act(context, services.api.startLink);
    if (code == null || !context.mounted) return;
    final url = Uri.https('t.me', '/${services.telegramBot}', {'start': 'link_${code.code}'});
    await showDialog<void>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Link Telegram'),
        content: Column(mainAxisSize: MainAxisSize.min, children: [
          const Text('Telegram will ask you to confirm. Check it shows this number:',
              style: Txt.body),
          const SizedBox(height: 12),
          Text(code.match, style: Txt.title.copyWith(letterSpacing: 8)),
          const SizedBox(height: 12),
          const Text('Only confirm if you started this, on your own phone.', style: Txt.small),
        ]),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context), child: const Text('Cancel')),
          FilledButton(
            onPressed: () async {
              await launchUrl(url, mode: LaunchMode.externalApplication);
              if (context.mounted) Navigator.pop(context);
            },
            child: const Text('Open Telegram'),
          ),
        ],
      ),
    );
    services.changes.bump();
  }
}
