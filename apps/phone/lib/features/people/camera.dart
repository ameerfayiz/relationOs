import 'package:image_picker/image_picker.dart' show ImagePicker, ImageSource;

import '../you/files.dart' show PickedFile;

/// Where a photo comes from.
abstract interface class Camera {
  /// Null when the user backed out.
  Future<PickedFile?> take();
  Future<PickedFile?> choose();
}

/// Android's own camera app and photo picker: the app asks for no camera and
/// no storage permission. The picture is made the size a phone shows
/// before it is sent (a camera's own is many times that).
final class DeviceCamera implements Camera {
  const DeviceCamera();

  static const side = 1600.0;

  @override
  Future<PickedFile?> take() => _pick(ImageSource.camera);

  @override
  Future<PickedFile?> choose() => _pick(ImageSource.gallery);

  Future<PickedFile?> _pick(ImageSource source) async {
    final photo = await ImagePicker().pickImage(source: source,
        maxWidth: side, maxHeight: side, imageQuality: 85);
    return photo == null ? null : (name: photo.name, bytes: await photo.readAsBytes());
  }
}
