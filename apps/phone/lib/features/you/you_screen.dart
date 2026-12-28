import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../chat/search_screen.dart';
import '../people/manage.dart';
import '../people/person_screen.dart';
import '../people/photos.dart';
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

  void _go(BuildContext context, Widget screen) => Navigator.of(context)
      .push(MaterialPageRoute<void>(builder: (_) => screen));

  void _open(BuildContext context, int id, String name) =>
      _go(context, PersonScreen(id, name));

  @override
  Widget build(BuildContext context) {
    final services = Services.of(context);
    final profile = me.profile;
    final summary = me.summary;
    final pattern = profile?.pattern;
    final linked = sessions.providers.contains('telegram');
    final dev = services.account.dev;
    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(16, 12, 16, 120),
      children: [
        Row(children: [
          const Pip(mood: Mood.happy, size: 64),
          const SizedBox(width: 12),
          const Expanded(child: Text('You', style: Txt.title)),
          IconButton.outlined(
            tooltip: 'Settings',
            icon: const Icon(Icons.settings_outlined),
            onPressed: () => _go(context, const SettingsScreen()),
          ),
        ]),
        const SizedBox(height: 14),
        Row(children: [
          for (final (i, (icon, label, screen)) in const [
            (Icons.search_rounded, 'Your notes', SearchScreen()),
            (Icons.auto_awesome_outlined, "Pip's week", RecapScreen()),
          ].indexed) ...[
            if (i > 0) const SizedBox(width: 8),
            Expanded(child: Bubble(
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 13),
              onTap: () => _go(context, screen),
              child: Row(children: [
                Icon(icon, size: 20, color: Palette.purple.ink),
                const SizedBox(width: 8),
                Expanded(child: Text(label, style: Txt.row.copyWith(fontSize: 14))),
              ]),
            )),
          ],
        ]),
        PhotoStrip(me),
        if (profile != null && profile.about.isNotEmpty) ...[
          const SectionLabel('About you'),
          Wrap(spacing: 8, runSpacing: 8, children: [
            for (final f in profile.about)
              Material(
                color: Palette.surface,
                shape: const RoundedRectangleBorder(
                    borderRadius: BorderRadius.all(Radius.circular(20)),
                    side: BorderSide(color: Palette.ring)),
                clipBehavior: Clip.antiAlias,
                child: InkWell(
                  onTap: () => WhyScreen.open(context, f.factId),
                  child: Padding(
                    padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 9),
                    child: Text(f.text, style: Txt.strong.copyWith(fontSize: 14)),
                  ),
                ),
              ),
          ]),
        ],
        if (summary != null && summary.sentences.isNotEmpty) ...[
          const SizedBox(height: 12),
          Bubble(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text("PIP'S TAKE", style: Txt.label.copyWith(
                  fontSize: 12, color: Palette.purple.ink)),
              const SizedBox(height: 6),
              Text(summary.sentences.join(' '), style: Txt.strong.copyWith(fontSize: 15)),
              const SizedBox(height: 6),
              const Text('only what you said', style: Txt.sub),
            ]),
          ),
        ],
        if (profile != null && profile.relationships.isNotEmpty) ...[
          const SectionLabel('Your people'),
          Wrap(spacing: 8, runSpacing: 8, children: [
            for (final r in profile.relationships)
              TieChip(r.name, relation: r.hint,
                  onTap: () => _open(context, r.entityId, r.name),
                  onLongPress: () => manage(context, r.entityId, r.name, kind: r.kind)),
          ]),
        ],
        if (pattern != null && pattern.touches > 0) ...[
          SectionLabel('Your last ${pattern.days} days'),
          Bubble(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text('${pattern.touches} ${pattern.touches == 1 ? 'catch-up' : 'catch-ups'} '
                  'with ${pattern.people} ${pattern.people == 1 ? 'person' : 'people'}',
                  style: Txt.heading.copyWith(fontSize: 18)),
              const SizedBox(height: 12),
              _ChannelMix(pattern.channels),
              const SizedBox(height: 12),
              Row(children: [
                for (final t in pattern.top)
                  Expanded(child: InkWell(
                    borderRadius: BorderRadius.circular(16),
                    onTap: () => _open(context, t.entityId, t.name),
                    onLongPress: () => manage(context, t.entityId, t.name, kind: 'person'),
                    child: Column(children: [
                      Avatar(t.name),
                      const SizedBox(height: 4),
                      Text(t.name, style: Txt.strong.copyWith(fontSize: 12),
                          maxLines: 1, overflow: TextOverflow.ellipsis),
                      Text('${t.days} ${t.days == 1 ? 'day' : 'days'}',
                          style: Txt.sub.copyWith(fontSize: 12)),
                    ]),
                  )),
              ]),
            ]),
          ),
        ],
        if (profile != null && profile.slipping.isNotEmpty) ...[
          const SectionLabel('Slipping away'),
          RowCard([
            for (final s in profile.slipping)
              CardRow(
                leading: Avatar(s.name, size: 42),
                title: s.name,
                detail: '${s.days} days · you said ${s.phrase}',
                onTap: () => _open(context, s.entityId, s.name),
                onLongPress: () => manage(context, s.entityId, s.name, kind: 'person'),
              ),
          ]),
        ],
        const SectionLabel('Telegram'),
        Bubble(
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text(linked ? 'Linked — the bot and this app share your memories.'
                : dev == null
                    ? 'Use the bot too? Link it, and both open the same memories.'
                    : 'This test app has no sign-in to link. To open the bot\'s memories '
                        'here, connect again as telegram:<your id> — send the bot '
                        '/devices to see it. What you saved as ${dev.last?.userId} stays there.',
                style: Txt.body),
            if (!linked) ...[
              const SizedBox(height: 10),
              dev == null
                  ? Pill('Link Telegram', icon: Icons.link_rounded, filled: true,
                      onPressed: () => _link(context))
                  : Pill('Use my Telegram', icon: Icons.link_rounded, filled: true,
                      onPressed: services.account.signOut),
            ] else if (dev == null) ...[
              const SizedBox(height: 10),
              Pill('Unlink Telegram', tone: Palette.coral, onPressed: () => act(context,
                  () => services.api.unlink('telegram'), done: 'Telegram unlinked')),
            ],
          ]),
        ),
        if (dev == null) ...[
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
    // A build that was not told the bot's name still links: the same code,
    // sent to the bot by hand.
    final bot = services.telegramBot;
    final command = '/link ${code.code}';
    await showDialog<void>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Link Telegram'),
        content: Column(mainAxisSize: MainAxisSize.min, children: [
          if (bot == null) ...[
            const Text('Send this to your relationOs bot:', style: Txt.body),
            const SizedBox(height: 8),
            SelectableText(command, style: Txt.strong),
            const SizedBox(height: 12),
          ],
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
              await (bot == null
                  ? Clipboard.setData(ClipboardData(text: command))
                  : launchUrl(Uri.https('t.me', '/$bot', {'start': 'link_${code.code}'}),
                      mode: LaunchMode.externalApplication));
              if (context.mounted) Navigator.pop(context);
            },
            child: Text(bot == null ? 'Copy' : 'Open Telegram'),
          ),
        ],
      ),
    );
    services.changes.bump();
  }
}

/// How you kept in touch: a bar in the channels' colours, and its key.
class _ChannelMix extends StatelessWidget {
  const _ChannelMix(this.channels);

  final Map<String, int> channels;

  static const _shown = {
    'met': ('Met', Color(0xFF7FD3AC)),
    'call': ('Called', Palette.accent),
    'message': ('Messaged', Color(0xFFB9A2EC)),
    'video': ('Video', Color(0xFF9CC8F2)),
    'email': ('Emailed', Palette.sun),
  };

  @override
  Widget build(BuildContext context) {
    final mix = [
      for (final MapEntry(key: channel, value: count) in channels.entries)
        if (count > 0) (_shown[channel] ?? (channel, Palette.line), count),
    ];
    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      ExcludeSemantics(
        child: ClipRRect(
          borderRadius: BorderRadius.circular(Radii.pill),
          child: SizedBox(
            height: 14,
            child: Row(children: [
              for (final (i, ((_, color), count)) in mix.indexed) ...[
                if (i > 0) const SizedBox(width: 3),
                Expanded(flex: count, child: ColoredBox(
                    color: color, child: const SizedBox.expand())),
              ],
            ]),
          ),
        ),
      ),
      const SizedBox(height: 10),
      Wrap(spacing: 14, runSpacing: 6, children: [
        for (final ((label, color), count) in mix)
          Row(mainAxisSize: MainAxisSize.min, children: [
            Container(width: 10, height: 10, decoration: BoxDecoration(
                color: color, borderRadius: BorderRadius.circular(3))),
            const SizedBox(width: 6),
            Text('$label $count', style: Txt.strong.copyWith(fontSize: 13)),
          ]),
      ]),
    ]);
  }
}
