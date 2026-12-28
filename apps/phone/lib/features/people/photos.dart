import 'dart:async' show scheduleMicrotask;
import 'dart:ui' show Codec, ImmutableBuffer;

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart' show PlatformException;
import 'package:material_ui/material_ui.dart';

import '../../app/services.dart';
import '../../core/api/models.dart';
import '../../core/api/relation_api.dart';
import '../../ui/pip.dart';
import '../../ui/theme.dart';
import '../../ui/widgets.dart';
import '../talk/results.dart' show PipSays;
import '../you/files.dart' show PickedFile;
import 'person_screen.dart';

/// A photo the server keeps, by its id: fetched with the credential, then in
/// Flutter's own image cache like any other picture.
@immutable
class ServerPhoto extends ImageProvider<ServerPhoto> {
  const ServerPhoto(this.api, this.id);

  final RelationApi api;
  final int id;

  /// Small, for a tile or a face: a strip of full photos would be a strip of
  /// full photos in memory. One size, so a page asks for each photo once.
  static ImageProvider small(BuildContext context, int id) => ResizeImage(
      ServerPhoto(Services.of(context).api, id),
      width: (PhotoTile.size * MediaQuery.devicePixelRatioOf(context) * 1.5).round(),
      policy: ResizeImagePolicy.fit);

  @override
  Future<ServerPhoto> obtainKey(ImageConfiguration configuration) => SynchronousFuture(this);

  @override
  ImageStreamCompleter loadImage(ServerPhoto key, ImageDecoderCallback decode) =>
      MultiFrameImageStreamCompleter(
        codec: _load(key, decode),
        scale: 1,
      );

  Future<Codec> _load(ServerPhoto key, ImageDecoderCallback decode) async {
    try {
      return await decode(await ImmutableBuffer.fromUint8List(await api.photo(id)));
    } on Object {
      // Not kept as a failure: the next look asks again (the phone was offline).
      scheduleMicrotask(() => PaintingBinding.instance.imageCache.evict(key));
      rethrow;
    }
  }

  @override
  bool operator ==(Object other) => other is ServerPhoto && other.id == id && other.api == api;

  @override
  int get hashCode => Object.hash(api, id);
}

/// A photo in a rounded square; what cannot be shown says so quietly.
class PhotoTile extends StatelessWidget {
  const PhotoTile(this.photo, {super.key, required this.onTap});

  static const size = 88.0;

  final Photo photo;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) => Semantics(
        button: true,
        label: photo.caption ?? 'Photo, ${photo.said}',
        child: ClipRRect(
          borderRadius: BorderRadius.circular(18),
          child: Material(
            color: Palette.purple.wash,
            child: InkWell(
              onTap: onTap,
              child: Image(
                image: ServerPhoto.small(context, photo.id),
                width: size, height: size, fit: BoxFit.cover, excludeFromSemantics: true,
                errorBuilder: (_, _, _) => SizedBox.square(dimension: size,
                    child: Icon(Icons.broken_image_outlined, color: Palette.purple.ink)),
              ),
            ),
          ),
        ),
      );
}

/// Everything you have a picture of on this page, newest first, and the way
/// to add one: anyone's, a thing's or your own.
class PhotoStrip extends StatefulWidget {
  const PhotoStrip(this.card, {super.key});

  final PersonCard card;

  @override
  State<PhotoStrip> createState() => _PhotoStripState();
}

class _PhotoStripState extends State<PhotoStrip> {
  bool _sending = false;

  Future<void> _add() async {
    final Services(:api, :camera) = Services.of(context);
    final from = await showModalBottomSheet<Future<PickedFile?> Function()>(
      context: context,
      builder: (context) => SafeArea(
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          for (final (icon, label, source) in [
            (Icons.photo_camera_rounded, 'Take a photo', camera.take),
            (Icons.photo_library_rounded, 'Choose a photo', camera.choose),
          ])
            ListTile(leading: Icon(icon, color: Palette.purple.ink),
                title: Text(label, style: Txt.strong),
                onTap: () => Navigator.pop(context, source)),
        ]),
      ),
    );
    if (from == null) return;
    final PickedFile? photo;
    try {
      photo = await from();
    } on PlatformException {
      if (mounted) showDone(context, 'Your phone would not open that');
      return;
    }
    if (photo == null || !mounted) return;
    setState(() => _sending = true);
    final PickedFile(:name, :bytes) = photo;
    await act(context, () => api.addPhoto(widget.card.entityId, name, bytes),
        done: '✓ photo saved');
    if (mounted) setState(() => _sending = false);
  }

  @override
  Widget build(BuildContext context) {
    final photos = widget.card.photos;
    return Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
      const SectionLabel('Photos'),
      SizedBox(
        height: PhotoTile.size,
        child: ListView.separated(
          scrollDirection: Axis.horizontal,
          itemCount: photos.length + 1,
          separatorBuilder: (_, _) => const SizedBox(width: 8),
          itemBuilder: (context, i) => i == 0
              ? _AddTile(sending: _sending, onTap: _sending ? null : _add)
              : PhotoTile(photos[i - 1], onTap: () => Navigator.of(context).push(
                  MaterialPageRoute<void>(builder: (_) => PhotoScreen(photos[i - 1])))),
        ),
      ),
    ]);
  }
}

class _AddTile extends StatelessWidget {
  const _AddTile({required this.sending, required this.onTap});

  final bool sending;
  final VoidCallback? onTap;

  @override
  Widget build(BuildContext context) => Tooltip(
        message: 'Add a photo',
        child: Material(
          color: Palette.surface,
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(18),
              side: const BorderSide(color: Palette.ring, width: 2)),
          clipBehavior: Clip.antiAlias,
          child: InkWell(
            onTap: onTap,
            child: SizedBox.square(
              dimension: PhotoTile.size,
              child: Center(child: sending
                  ? const SizedBox.square(dimension: 24,
                      child: CircularProgressIndicator(strokeWidth: 3))
                  : Icon(Icons.add_a_photo_outlined, color: Palette.purple.ink)),
            ),
          ),
        ),
      );
}

/// One photo, whole: pinch to look closer, or take it back.
class PhotoScreen extends StatelessWidget {
  const PhotoScreen(this.photo, {super.key});

  final Photo photo;

  Future<void> _remove(BuildContext context) async {
    final sure = await confirm(context, title: 'Remove this photo?',
        body: "It won't be shown anywhere any more.", yes: 'Remove');
    if (!sure || !context.mounted) return;
    final done = await act(context, () => Services.of(context).api.forgetPhoto(photo.id),
        done: '✓ photo removed');
    if (done != null && context.mounted) Navigator.of(context).pop();
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(actions: [
          IconButton(tooltip: 'Remove', icon: const Icon(Icons.delete_outline_rounded),
              onPressed: () => _remove(context)),
        ]),
        body: Column(children: [
          Expanded(
            child: InteractiveViewer(
              maxScale: 5,
              child: Center(
                child: Image(
                  image: ServerPhoto(Services.of(context).api, photo.id),
                  semanticLabel: photo.caption ?? 'Photo',
                  loadingBuilder: (_, child, loading) =>
                      loading == null ? child : const Pip(mood: Mood.think, size: 88),
                  errorBuilder: (_, error, _) => EmptyState(
                      title: "I can't show this one", body: explain(error)),
                ),
              ),
            ),
          ),
          SafeArea(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Text([?photo.caption, photo.said].join(' · '), style: Txt.small,
                  textAlign: TextAlign.center),
            ),
          ),
        ]),
      );
}

/// Pip's answer to "show me a picture of Arjun".
class PhotosOf extends StatefulWidget {
  const PhotosOf(this.name, {super.key});

  final String name;

  @override
  State<PhotosOf> createState() => _PhotosOfState();
}

class _PhotosOfState extends State<PhotosOf> {
  Future<PhotoPage>? _page;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    _page ??= Services.of(context).api.photosOf(widget.name);
  }

  void _open(int id, String name) => Navigator.of(context).push(
      MaterialPageRoute<void>(builder: (_) => PersonScreen(id, name)));

  @override
  Widget build(BuildContext context) => FutureBuilder(
        future: _page,
        builder: (context, answer) {
          if (answer.error case final error?) {
            return PipSays(explain(error));
          }
          final page = answer.data;
          if (page == null) return const PipSays('Looking…', mood: Mood.think);
          if (page.candidates.isNotEmpty) {
            return PipSays('Which ${page.person} did you mean?', mood: Mood.alert,
                tone: Palette.purple,
                child: Padding(
                  padding: const EdgeInsets.only(top: 10),
                  child: Wrap(spacing: 8, runSpacing: 8, children: [
                    for (final c in page.candidates)
                      TieChip(c.name, relation: c.hint, onTap: () => _open(c.id, c.name)),
                  ]),
                ));
          }
          final you = page.person == 'me';
          return PipSays(you ? 'Here you are' : 'Here is ${page.person}', mood: Mood.happy,
              child: Padding(
                padding: const EdgeInsets.only(top: 10),
                child: Wrap(spacing: 8, runSpacing: 8, children: [
                  for (final p in page.photos.take(6))
                    PhotoTile(p, onTap: () => Navigator.of(context).push(
                        MaterialPageRoute<void>(builder: (_) => PhotoScreen(p)))),
                  if (page.photos.length > 6 && page.entityId != null)
                    Pill('See all ${page.photos.length}',
                        onPressed: () => _open(page.entityId!, you ? 'You' : page.person)),
                ]),
              ));
        },
      );
}
