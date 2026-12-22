import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../ui/pip.dart';
import '../../ui/widgets.dart';
import '../talk/results.dart';

/// Every note waiting on "which X did you mean?" (`GET /references`),
/// newest first. Answering one saves its note; the list reloads.
class ReviewScreen extends StatelessWidget {
  const ReviewScreen({super.key});

  @override
  Widget build(BuildContext context) {
    final services = Services.of(context);
    return Scaffold(
      appBar: AppBar(title: const Text('Questions for you')),
      body: Loader<ReferencePage>(
        load: services.api.references,
        builder: (context, page, _) {
          final refs = page.references;
          if (refs.isEmpty) {
            return ListView(children: const [
              EmptyState(mood: Mood.happy, title: 'All clear!',
                  body: "Whenever I'm not sure who you mean, I'll ask here."),
            ]);
          }
          return ListView.separated(
            padding: const EdgeInsets.all(16),
            itemCount: refs.length,
            separatorBuilder: (_, _) => const SizedBox(height: 16),
            itemBuilder: (context, i) => WhichCard(
              refs[i],
              key: ValueKey(refs[i].id),
              onAnswered: (_) {},   // the tap already reloads every screen
            ),
          );
        },
      ),
    );
  }
}
