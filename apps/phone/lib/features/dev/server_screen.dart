import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/errors.dart';
import '../../core/auth/dev_server.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// The debug build's first screen, in place of sign-in: which server on the
/// local network to use, and as whom.
class ServerScreen extends StatefulWidget {
  const ServerScreen({super.key, required this.dev});

  final DevServer dev;

  @override
  State<ServerScreen> createState() => _ServerScreenState();
}

class _ServerScreenState extends State<ServerScreen> {
  late final _address = TextEditingController(text: '${widget.dev.last?.server ?? ''}');
  late final _token = TextEditingController(text: widget.dev.last?.token ?? '');
  late final _user = TextEditingController(text: widget.dev.last?.userId ?? 'dev:me');
  bool _busy = false;
  String? _problem;

  @override
  void dispose() {
    _address.dispose();
    _token.dispose();
    _user.dispose();
    super.dispose();
  }

  Future<void> _connect() async {
    final server = DevConnection.parseAddress(_address.text);
    if (server == null) {
      setState(() => _problem = 'Type the address like 192.168.1.5:8321');
      return;
    }
    setState(() {
      _busy = true;
      _problem = null;
    });
    String? problem;
    try {
      await Services.of(context).account.connect(DevConnection(
          server: server, userId: _user.text.trim(), token: _token.text.trim()));
    } on Object catch (e) {
      problem = _explain(e, server);
    }
    if (mounted) {
      setState(() {
        _busy = false;
        _problem = problem;
      });
    }
  }

  static String _explain(Object e, Uri server) => switch (e) {
        Offline() => 'Nothing answered at $server. Is the server running with '
            'host 0.0.0.0, on the same Wi-Fi, and allowed through the firewall?',
        SignedOut() => 'The server refused the token. Copy server.internal_token '
            'from its config.yaml.',
        Refused(notFound: true) => 'Something answered at $server, but it is not relationOs.',
        ApiException(:final message) => message,
        _ => 'Could not connect: $e',
      };

  @override
  Widget build(BuildContext context) => Scaffold(
        body: SafeArea(
          child: ListView(
            padding: const EdgeInsets.fromLTRB(28, 40, 28, 28),
            children: [
              Center(child: Pip(mood: _busy ? Mood.think : Mood.happy, size: 112)),
              const SizedBox(height: 16),
              const Text('Where do I live?', style: Txt.title, textAlign: TextAlign.center),
              const SizedBox(height: 8),
              const Text('Debug build: connect to the relationOs server on your network.',
                  style: Txt.body, textAlign: TextAlign.center),
              const SizedBox(height: 24),
              TextField(
                key: const Key('address'),
                controller: _address,
                keyboardType: TextInputType.url,
                autocorrect: false,
                decoration: const InputDecoration(
                    labelText: 'Server address', hintText: '192.168.1.5:8321'),
              ),
              const SizedBox(height: 16),
              TextField(
                key: const Key('token'),
                controller: _token,
                obscureText: true,
                autocorrect: false,
                enableSuggestions: false,
                decoration: const InputDecoration(
                    labelText: 'Server token',
                    helperText: 'server.internal_token in config.yaml'),
              ),
              const SizedBox(height: 16),
              TextField(
                key: const Key('user'),
                controller: _user,
                autocorrect: false,
                decoration: const InputDecoration(
                    labelText: 'Open the memories of',
                    helperText: 'telegram:<your Telegram id> shares them with the bot',
                    helperMaxLines: 2),
              ),
              if (_problem != null) ...[
                const SizedBox(height: 16),
                Bubble(tone: Palette.coral, child: Text(_problem!, style: Txt.body)),
              ],
              const SizedBox(height: 24),
              Center(
                child: Pill(_busy ? 'Connecting…' : 'Connect',
                    icon: Icons.wifi_rounded, filled: true,
                    onPressed: _busy ? null : _connect),
              ),
            ],
          ),
        ),
      );
}
