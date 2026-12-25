"""The public API, modelled on ``google.colab.drive``.

Kaggle does not allow real mounts, so ``mount()`` copies Drive files to a local folder and a
background thread keeps both sides equal, in the way Colab's Drive client does.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from pathlib import Path
from typing import Any

from . import _auth
from ._api import DriveClient
from ._sync import SyncEngine, SyncResult
from .errors import AuthError, KaggleGDriveError, LocalPathError

__all__ = ["flush_and_unmount", "mount", "sync"]

_CHECK_LOCAL = 5.0  # Seconds between looks at the local folder.
_CHECK_DRIVE = 60.0  # Seconds between looks at Drive when nothing changed locally.
_SETTLE = 3.0  # Files written this recently wait, because they may be incomplete.

# Copying a whole Drive is only sensible if it is small.
_MAX_FILES = 2000
_MAX_BYTES = 5_000_000_000

_active: _Mount | None = None


def mount(
    mountpoint: str | os.PathLike[str],
    force_remount: bool = False,
    timeout_ms: int = 120000,
    readonly: bool = False,
    *,
    folder: str | None = None,
    credentials: Any = None,
) -> None:
    """Make Google Drive available at ``<mountpoint>/MyDrive``.

    Args:
        mountpoint: Local folder, such as ``"/content/drive"``.
        force_remount: Mount again even if Drive is already mounted there.
        timeout_ms: Accepted so that Colab code runs unchanged; not used.
        readonly: Download changes from Drive, but never change anything on Drive.
        folder: Mount only this folder of My Drive, such as ``"projects/cats"``. It appears at
            the same path as in Colab. It is created if it does not exist. ``"/"`` means all of
            My Drive, whatever its size.
        credentials: google-auth credentials to use instead of the interactive sign-in.
    """
    global _active
    point = Path(mountpoint).expanduser().absolute()
    subfolder = (folder or "").strip("/ ")
    if ".." in subfolder.split("/"):
        raise ValueError("folder must be a path in My Drive, without '..'.")

    same = _active and _active.is_running() and _active.matches(point, subfolder, readonly)
    if same and not force_remount:
        print(
            f"Drive already mounted at {point}; to attempt to forcibly remount, "
            f'call drive.mount("{point}", force_remount=True).'
        )
        return

    previous, _active = _active, None
    if previous:
        try:
            previous.stop()
            previous.sync()
            if (previous.point, previous.folder) != (point, subfolder):
                previous.remove_local_copies()
        except KaggleGDriveError as exc:
            _say(f"Could not finish the previous sync: {exc}")
    client = DriveClient(credentials or _auth.sign_in())
    new = _Mount(client, point, subfolder, readonly, previous)
    try:
        new.start(limited=folder is None)
    except AuthError:
        _auth.sign_out()
        raise
    _active = new
    print(f"Mounted at {point}")


def flush_and_unmount(timeout_ms: int = 24 * 60 * 60 * 1000) -> None:
    """Finish all uploads, then disconnect: local copies and the Google login are deleted.

    If something could not be uploaded, this raises an error and Drive stays mounted.
    ``timeout_ms`` is accepted so that Colab code runs unchanged; not used.
    """
    global _active
    if _active is None:
        print("Drive not mounted, so nothing to flush and unmount.")
        return
    _active.sync()  # Before stopping, so that a failure leaves the background sync running.
    _active.stop()
    _active.sync()
    _active.remove_local_copies()
    _active = None
    _auth.sign_out()


def sync() -> None:
    """Sync now and wait until it is done. Raises an error if a file could not be synced."""
    if _active is None:
        raise KaggleGDriveError("Drive is not mounted. Call drive.mount() first.")
    _active.sync()


class _Mount:
    def __init__(
        self,
        client: DriveClient,
        point: Path,
        folder: str,
        readonly: bool,
        previous: _Mount | None = None,
    ) -> None:
        self.point = point
        self.folder = folder
        self.readonly = readonly
        self._client = client
        self._previous = previous
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._said: dict[str, str] = {}

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def matches(self, point: Path, folder: str, readonly: bool) -> bool:
        return (self.point, self.folder, self.readonly) == (point, folder, readonly)

    def start(self, limited: bool) -> None:
        if self.folder:
            remote_id, created = self._client.open_folder(self.folder, create=not self.readonly)
            if created:
                _say(f"Created the new folder '{self.folder}' in your Drive.")
        else:
            remote_id = self._client.root_id()

        root = self.point / "MyDrive" / self.folder
        self._engine = SyncEngine(self._client, root, remote_id, self.readonly)
        if limited:
            files, size = self._engine.remote_size()
            if files > _MAX_FILES or size > _MAX_BYTES:
                raise KaggleGDriveError(
                    f"Your Drive has {files:,} files ({size / 1e9:.1f} GB). Kaggle cannot open "
                    "Drive files on demand, so they would all have to be downloaded. Mount one "
                    f"folder instead: drive.mount('{self.point}', folder='NAME'), or use "
                    "folder='/' to download everything."
                )
        existed = root.is_dir()  # If not, a resumed sync would take all files for deleted.
        _make_folder(root)
        self._add_colab_alias()
        same = self._previous and self._previous.matches(self.point, self.folder, self.readonly)
        if self._previous and same and existed:
            self._engine.resume(self._previous._engine)
        self._previous = None

        result = self._engine.run()
        self._report(result)
        if result.unavailable:
            _say(
                f"{len(result.unavailable)} item(s) in your Drive are not regular files (such as "
                "Google Docs) and are not shown."
            )
        self._thread = threading.Thread(target=self._loop, name="kagglegdrive", daemon=True)
        self._thread.start()

    def sync(self) -> None:
        try:
            result = self._engine.run()
        except AuthError:
            self._stop.set()  # So that the next mount() signs in again.
            _auth.sign_out()
            raise
        self._warn_about_strays()
        result.raise_for_errors()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join()

    def remove_local_copies(self) -> None:
        self._engine.remove_local_copies()
        my_drive = self.point / "MyDrive"
        with contextlib.suppress(OSError):  # Stops at the first folder that is not empty.
            for part in [Path(self.folder), *Path(self.folder).parents]:
                if (my_drive / part).exists():
                    (my_drive / part).rmdir()
            (self.point / "My Drive").unlink()

    def _loop(self) -> None:
        checked = time.monotonic()
        pause = _CHECK_LOCAL
        while not self._stop.wait(pause):
            pause = _CHECK_LOCAL
            try:
                if time.monotonic() - checked < _CHECK_DRIVE and not self._engine.local_changes():
                    continue
                checked = time.monotonic()
                self._report(self._engine.run(min_age=_SETTLE))
                self._said.pop("failure", None)
                self._warn_about_strays()
            except AuthError as exc:
                _auth.sign_out()
                _say(f"Sync STOPPED, new files are NOT being saved to Drive: {exc}")
                return
            except Exception as exc:  # Keep protecting a long run: try again later.
                self._say_once("failure", f"Sync failed and will be retried: {exc}")
                pause = _CHECK_DRIVE

    def _report(self, result: SyncResult) -> None:
        if result.errors:
            self._say_once("errors", result.describe_errors())
        else:
            self._said.pop("errors", None)

    def _warn_about_strays(self) -> None:
        """Files next to a mounted folder look as if they were in Drive, but are not saved."""
        level = self.point / "MyDrive"
        for part in Path(self.folder).parts:
            strays = [entry.name for entry in os.scandir(level) if entry.name != part]
            if strays:
                self._say_once(
                    "strays",
                    f"NOT saved to Drive, because it is outside the mounted folder "
                    f"'{self.folder}': {level / strays[0]}",
                )
                return
            level /= part

    def _say_once(self, topic: str, message: str) -> None:
        """Print a message unless it repeats the last one on the same topic."""
        if message != self._said.get(topic):
            self._said[topic] = message
            _say(message)

    def _add_colab_alias(self) -> None:
        """Colab accepts ``My Drive`` as well as ``MyDrive``."""
        alias = self.point / "My Drive"
        if not os.path.lexists(alias):
            with contextlib.suppress(OSError):  # Windows needs special rights for this.
                alias.symlink_to("MyDrive", target_is_directory=True)


def _make_folder(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalPathError(f"Cannot create {path}: {exc.strerror}.") from exc


def _say(message: str) -> None:
    print(f"[kagglegdrive] {message}", flush=True)
