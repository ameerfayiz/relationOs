import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';

/// "Everything you told me, exactly as you said it": `GET /notes?q=`.
class SearchScreen extends StatefulWidget {
  const SearchScreen({super.key});

  @override
  State<SearchScreen> createState() => _SearchScreenState();
}

class _SearchScreenState extends State<SearchScreen> {
  String _q = '';
  Timer? _debounce;

  @override
  void dispose() {
    _debounce?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final api = Services.of(context).api;
    return Scaffold(
      appBar: AppBar(title: const Text('Your words')),
      body: Column(children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
          child: TextField(
            autofocus: true,
            textInputAction: TextInputAction.search,
            decoration: const InputDecoration(
                hintText: 'A word you remember saying', prefixIcon: Icon(Icons.search_rounded)),
            onChanged: (q) {
              _debounce?.cancel();
              _debounce = Timer(const Duration(milliseconds: 300),
                  () => setState(() => _q = q.trim()));
            },
          ),
        ),
        Expanded(
          child: _q.isEmpty
              ? const EmptyState(title: 'Search what you said',
                  body: 'Every note you saved, word for word.')
              : Loader<NotesPage>(
                  key: ValueKey(_q),
                  load: () => api.searchNotes(_q),
                  builder: (context, page, _) => page.notes.isEmpty
                      ? ListView(children: [EmptyState(title: 'No note says “$_q”')])
                      : ListView(
                          padding: const EdgeInsets.all(16),
                          children: [
                            Text('${page.notes.length}${page.more ? '+' : ''} '
                                '${page.notes.length == 1 ? 'note says' : 'notes say'} “$_q”',
                                style: Txt.small),
                            const SizedBox(height: 8),
                            for (final n in page.notes)
                              Padding(
                                padding: const EdgeInsets.only(bottom: 10),
                                child: Bubble(
                                  child: Column(crossAxisAlignment: CrossAxisAlignment.start,
                                      children: [
                                    Text('“${n.snippet}”', style: Txt.body),
                                    const SizedBox(height: 4),
                                    Text(n.ago, style: Txt.small),
                                  ]),
                                ),
                              ),
                          ],
                        ),
                ),
        ),
      ]),
    );
  }
}
