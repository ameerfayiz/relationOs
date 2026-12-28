"""Photo files: where they live, which ones a tenant may read, when they go.

A media ROW (db.media) is graph data; the FILE it names is not in the
database, so nothing in SQLite can delete or confine it. This class is the one
owner of those files:

- every tenant's files live in exactly one directory, `<root>/<tenant_id>/`;
- a row's `local_path` is served only if it resolves to a regular file inside
  the requesting tenant's own directory (`resolve`). A path is data — an
  export dump carries it verbatim — and a restored row pointing at another
  tenant's photo, or at /etc/passwd, must read as "no file", never as that file;
- files follow rows: after a tenant's rows change wholesale (clear, restore,
  account deletion) `sweep` deletes every file in its directory that no row
  still names. Rows are committed first and files go after, so a crash between
  the two leaves an unreferenced file for the next sweep — never a row whose
  photo was deleted under it.

No DB access here: the engine passes the paths its rows still hold.
"""
from __future__ import annotations

import logging
import os
import secrets

log = logging.getLogger(__name__)

# The pictures every client can show, told by their first bytes. An upload's
# name and declared type are the client's word: a page saved as "face.jpg" is
# not a photo, whatever it is called.
_KINDS = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"),
          (b"GIF87a", ".gif"), (b"GIF89a", ".gif"))


def image_ext(data: bytes) -> str | None:
    """The file extension of a picture, by its content; None = not one."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return next((ext for magic, ext in _KINDS if data.startswith(magic)), None)


class MediaStore:
    def __init__(self, root: str):
        # Nothing touches the disk until a photo is stored: a CLI that never
        # handles media must not create directories.
        self.root = os.path.abspath(root)

    def tenant_dir(self, tenant_id: int) -> str:
        return os.path.join(self.root, str(int(tenant_id)))

    def save(self, tenant_id: int, data: bytes) -> str:
        """Store a photo under a fresh, unguessable name in the tenant's
        directory; ValueError when it is not a picture. Its row comes after: a
        crash in between leaves a file for the next sweep."""
        ext = image_ext(data)
        if ext is None:
            raise ValueError("that file is not a photo I can keep — send a "
                             "JPEG, PNG, WebP or GIF")
        d = self.tenant_dir(tenant_id)
        os.makedirs(d, mode=0o700, exist_ok=True)
        path = os.path.join(d, secrets.token_hex(16) + ext)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def discard(self, path: str) -> None:
        """Delete a file `save` just made whose row was never written."""
        try:
            os.unlink(path)
        except OSError as exc:
            log.warning("could not delete %s: %s", path, exc)

    def resolve(self, tenant_id: int, local_path: str | None) -> str | None:
        """The file a tenant's media row may serve, or None: only a regular
        file whose real path (links followed) lies inside that tenant's own
        directory."""
        if not local_path:
            return None
        base = os.path.realpath(self.tenant_dir(tenant_id))
        real = os.path.realpath(local_path)
        if os.path.dirname(real) != base or not os.path.isfile(real):
            return None
        return real

    def sweep(self, tenant_id: int, keep: list[str] | tuple = ()) -> int:
        """Delete every file in the tenant's directory that no row names
        (`keep`: the local_paths its media rows still hold), then the directory
        itself once empty. Never follows a path outside the directory — it only
        lists what is in it. Returns the number of files deleted; a file that
        cannot be deleted is logged and left for the next sweep."""
        d = self.tenant_dir(tenant_id)
        if not os.path.isdir(d):
            return 0
        kept = {os.path.realpath(p) for p in keep if p}
        deleted = 0
        with os.scandir(d) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    continue                    # nothing of ours nests; leave it
                if os.path.realpath(entry.path) in kept and not entry.is_symlink():
                    continue
                try:
                    os.unlink(entry.path)
                    deleted += 1
                except OSError as exc:
                    log.warning("media sweep: could not delete %s: %s",
                                entry.path, exc)
        try:
            os.rmdir(d)                         # only succeeds when empty
        except OSError:
            pass
        return deleted
