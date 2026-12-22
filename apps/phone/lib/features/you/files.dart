import 'dart:convert';

import 'package:file_selector/file_selector.dart';
import 'package:share_plus/share_plus.dart';

typedef PickedFile = ({String name, List<int> bytes});

/// The phone's files, as far as settings needs them: choose one to import,
/// hand one over to be kept.
abstract interface class Files {
  /// Null when the user backed out.
  Future<PickedFile?> pick();
  Future<void> save(String name, String json);
}

/// Android's own file chooser and share sheet; the app asks for no storage
/// permission and keeps no copy.
final class DeviceFiles implements Files {
  const DeviceFiles();

  @override
  Future<PickedFile?> pick() async {
    final file = await openFile();
    return file == null ? null : (name: file.name, bytes: await file.readAsBytes());
  }

  @override
  Future<void> save(String name, String json) => SharePlus.instance.share(ShareParams(
        files: [XFile.fromData(utf8.encode(json), mimeType: 'application/json')],
        fileNameOverrides: [name],
      ));
}
