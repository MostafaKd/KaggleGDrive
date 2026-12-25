"""Two-way sync engine.

Each run has three steps: read both sides, plan, execute. Planning is a three-way
comparison of the local file, the Drive file and the *baseline*, which is the Drive file as
it was when both sides last matched. The baseline tells "changed here" from "changed there"
and "new" from "deleted on the other side", which timestamps alone cannot do.

The baseline is kept in memory. After a kernel restart nothing counts as deleted, and files
that differ count as conflicts: the newer one wins and the other is kept as a copy.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath

from ._api import DriveClient, RemoteFile, RemoteTree
from .errors import KaggleGDriveError, LocalPathError, SyncFailedError

_PART_FILES = ".kagglegdrive-*.part"
_WORKERS = 4
_HASH_BLOCK = 1024 * 1024
_DISK_RESERVE = 64 * 1024 * 1024
_ANNOUNCE_ABOVE = 100 * 1024 * 1024
_MAX_WAIT = 60.0  # Seconds until a file that never stops changing, like a log, is uploaded.


class Kind(Enum):
    UPLOAD = "upload"
    DOWNLOAD = "download"
    MOVE = "move on Drive"
    TRASH = "move to the Drive trash"
    DELETE_LOCAL = "delete here"


@dataclass(frozen=True)
class LocalFile:
    size: int
    mtime_ns: int
    changed_ns: int = field(default=0, compare=False)

    @property
    def modified_ms(self) -> int:
        return self.mtime_ns // 1_000_000


@dataclass
class LocalTree:
    files: dict[str, LocalFile] = field(default_factory=dict)
    folders: set[str] = field(default_factory=set)
    links: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Action:
    kind: Kind
    path: str
    local: LocalFile | None = None
    remote: RemoteFile | None = None
    conflict: bool = False  # Keep a copy of the version that is about to be replaced.
    source: str = ""  # For MOVE: the previous path.

    @property
    def size(self) -> int:
        file = {Kind.UPLOAD: self.local, Kind.DOWNLOAD: self.remote}.get(self.kind)
        return file.size if file else 0


@dataclass
class SyncResult:
    """What a run did. Paths are relative to the synced folder."""

    done: dict[Kind, list[str]] = field(default_factory=lambda: {kind: [] for kind in Kind})
    conflicts: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    postponed: list[str] = field(default_factory=list)
    unavailable: dict[str, str] = field(default_factory=dict)

    def describe_errors(self) -> str:
        lines = [f"  {path}: {error}" for path, error in sorted(self.errors.items())]
        shown = lines[:10] + ([f"  ... and {len(lines) - 10} more"] if len(lines) > 10 else [])
        return f"{len(lines)} item(s) could NOT be synced:\n" + "\n".join(shown)

    def raise_for_errors(self) -> None:
        if self.errors:
            raise SyncFailedError(self.describe_errors())


class SyncEngine:
    def __init__(
        self, client: DriveClient, root: Path, remote_root_id: str, readonly: bool = False
    ) -> None:
        self._client = client
        self._root = root
        self._remote_root_id = remote_root_id
        self._readonly = readonly

        self._lock = threading.RLock()  # One run at a time; the background thread uses it too.
        self._baseline: dict[str, RemoteFile] = {}
        self._known_folders: set[str] = set()
        self._hashes: dict[str, tuple[LocalFile, str]] = {}
        self._remote: RemoteTree | None = None
        self._page_token = ""
        self._waiting: dict[str, int] = {}  # Postponed uploads and since when they wait.
        self._last_scan: LocalTree | None = None  # None forces the next run.

    def resume(self, previous: SyncEngine) -> None:
        """Continue from what an earlier engine knew, if it synced the same Drive folder."""
        if previous._remote_root_id == self._remote_root_id:
            self._baseline = previous._baseline
            self._known_folders = previous._known_folders

    def remove_local_copies(self) -> None:
        """Delete local files that are safe in Drive. Anything else stays."""
        with self._lock:
            local = self._scan_local()
            for path, file in local.files.items():
                base = self._baseline.get(path)
                with contextlib.suppress(OSError):  # In use or already gone.
                    if base and self._md5(path, file) == base.md5:
                        (self._root / path).unlink()
            for folder in ["", *sorted(local.folders)][::-1]:
                try:
                    (self._root / folder).rmdir()
                except OSError:
                    continue  # Not empty.

    def remote_size(self) -> tuple[int, int]:
        """Number of files on Drive and their total size in bytes."""
        with self._lock:
            files = self._load_remote().files.values()
            return len(files), sum(file.size for file in files)

    def local_changes(self) -> bool:
        """Whether the local folder looks different from after the last run."""
        with self._lock:
            return self._last_scan is None or self._scan_local() != self._last_scan

    def run(self, *, min_age: float = 0) -> SyncResult:
        """Run one sync.

        ``min_age`` postpones uploading files changed less than that many seconds ago, which
        avoids uploading a checkpoint that is still being written.
        """
        with self._lock:
            result = SyncResult()
            local = self._scan_local()
            remote = self._load_remote()
            result.unavailable.update(remote.unavailable)
            for path in local.links:
                result.errors[path] = "symbolic links cannot be stored in Drive"
            actions = self._plan(local, remote, result, min_age)
            folders = self._plan_folder_trash(actions, local, remote)
            actions = [a for a in actions if not (a.kind is Kind.TRASH and _below(a.path, folders))]
            moving = {a.source for a in actions if a.kind is Kind.MOVE}
            self._check_disk_space(actions)
            try:
                self._create_folders(local, remote)
                self._execute(actions, remote, result)
                self._remove_folders(folders, moving, local, remote, result)
            except BaseException:
                self._remote = None  # Finished work may be missing from it; list again.
                self._last_scan = None
                raise
            both = local.folders & remote.folders.keys()
            either = local.folders | remote.folders.keys()
            self._known_folders = both | (self._known_folders & either)
            changed = result.postponed or any(result.done.values())
            self._last_scan = None if changed else local
            return result

    # --- Reading both sides --------------------------------------------------------------

    def _scan_local(self) -> LocalTree:
        if not self._root.is_dir():
            # Must not look like "every file was deleted".
            raise LocalPathError(
                f"The folder {self._root} is gone. Nothing was deleted from Drive. "
                "Call drive.mount() with force_remount=True to restore it."
            )
        tree = LocalTree()
        pending = [(self._root, "")]
        while pending:
            folder, prefix = pending.pop()
            try:
                entries = list(os.scandir(folder))
            except FileNotFoundError:
                continue  # Deleted since its parent was read.
            except OSError as exc:
                raise LocalPathError(f"Cannot read {folder}: {exc.strerror}") from exc
            for entry in entries:
                path = prefix + entry.name
                if _is_part_file(entry.name):
                    continue
                if entry.is_symlink():
                    tree.links.add(path)
                elif entry.is_dir():
                    tree.folders.add(path)
                    pending.append((Path(entry.path), path + "/"))
                elif entry.is_file():
                    try:
                        tree.files[path] = _stat(Path(entry.path))
                    except FileNotFoundError:
                        continue
        return tree

    def _load_remote(self) -> RemoteTree:
        """List Drive, or reuse the last listing if the change log shows nothing new."""
        if self._remote is not None:
            changes, token = self._client.list_changes(self._page_token)
            if not any(self._remote.is_news(change) for change in changes):
                self._page_token = token
                return self._remote
            self._remote = None
        # Also detects a trashed root, which would otherwise look like an empty folder.
        self._client.check_folder(self._remote_root_id)
        # Take the token first, so changes made during the listing are seen next time.
        token = self._client.start_page_token()
        self._remote = self._client.list_tree(self._remote_root_id)
        self._page_token = token
        return self._remote

    def _md5(self, path: str, file: LocalFile) -> str:
        cached = self._hashes.get(path)
        if cached and cached[0] == file:
            return cached[1]
        digest = _hash_file(self._root / path)
        self._hashes[path] = (file, digest)
        return digest

    # --- Planning ------------------------------------------------------------------------

    def _plan(
        self, local: LocalTree, remote: RemoteTree, result: SyncResult, min_age: float
    ) -> list[Action]:
        actions: list[Action] = []
        now = time.time_ns()
        settled = now - int(min_age * 1e9)
        for path in sorted({*local.files, *remote.files, *self._baseline}):
            clash = _find_clash(path, local, remote)
            if clash:
                result.errors[path] = clash
                continue
            try:
                action = self._plan_file(path, local, remote, result)
            except OSError as exc:  # The file vanished or cannot be read.
                result.errors[path] = f"cannot read local file: {exc.strerror}"
                continue
            if action is None:
                continue
            if self._readonly and action.kind in (Kind.UPLOAD, Kind.TRASH):
                continue
            actions.append(action)

        ready = []
        waiting = {}
        for action in self._find_moves(actions):
            changed_ns = action.local.changed_ns if action.local else 0
            since = self._waiting.get(action.path, now)
            fresh = settled < changed_ns <= now and now - since < _MAX_WAIT * 1e9
            if action.kind is Kind.UPLOAD and fresh:
                waiting[action.path] = since
            else:
                ready.append(action)
        self._waiting = waiting
        result.postponed.extend(waiting)
        return ready

    def _plan_file(
        self, path: str, local: LocalTree, remote: RemoteTree, result: SyncResult
    ) -> Action | None:
        here, there = local.files.get(path), remote.files.get(path)
        base = self._baseline.get(path)

        if here and there:
            md5 = self._md5(path, here)
            if md5 == there.md5:
                self._baseline[path] = there
                return None
            changed_here = base is None or md5 != base.md5
            changed_there = base is None or there.md5 != base.md5
            conflict = changed_here and changed_there
            upload = here.modified_ms >= there.modified_ms if conflict else changed_here
            if conflict and not (upload and self._readonly):
                result.conflicts.append(path)
            return Action(Kind.UPLOAD if upload else Kind.DOWNLOAD, path, here, there, conflict)

        # A file missing from one side was deleted there if both sides had it before. But if
        # the remaining copy was edited since, the edit wins over the deletion.
        if here:
            if base is None or self._md5(path, here) != base.md5:
                return Action(Kind.UPLOAD, path, here)
            return Action(Kind.DELETE_LOCAL, path, here)
        if there:
            if base is None or there.md5 != base.md5:
                return Action(Kind.DOWNLOAD, path, None, there)
            return Action(Kind.TRASH, path, None, there)

        del self._baseline[path]  # Gone from both sides.
        return None

    def _find_moves(self, actions: list[Action]) -> list[Action]:
        """Turn "deleted here, same content new there" into a move.

        This keeps the Drive file, with its link and sharing, and saves uploading it again.
        """
        deleted: dict[tuple[int, str], list[Action]] = {}
        for action in actions:
            if action.kind is Kind.TRASH and action.remote:
                key = (action.remote.size, action.remote.md5)
                deleted.setdefault(key, []).append(action)
        sizes = {size for size, _ in deleted}
        moved: set[str] = set()
        planned = []
        for action in actions:
            is_new = action.kind is Kind.UPLOAD and not action.remote
            if is_new and action.local and action.local.size in sizes:
                try:
                    md5 = self._md5(action.path, action.local)
                except OSError:
                    md5 = ""  # It vanished; the upload will report that.
                matches = deleted.get((action.local.size, md5))
                if matches:
                    old = matches.pop()
                    moved.add(old.path)
                    action = Action(
                        Kind.MOVE, action.path, action.local, old.remote, source=old.path
                    )
            planned.append(action)
        return [a for a in planned if not (a.kind is Kind.TRASH and a.path in moved)]

    def _plan_folder_trash(
        self, actions: list[Action], local: LocalTree, remote: RemoteTree
    ) -> list[str]:
        """Folders that were deleted here with all their content, topmost ones only.

        Must be carried out after the actions, because files may first move out of the folder.
        A folder is kept if it holds anything the user could not see here, such as a Google Doc
        or a file that has just been added on Drive.
        """
        if self._readonly:
            return []
        leaving = {a.path for a in actions if a.kind is Kind.TRASH}
        leaving |= {a.source for a in actions if a.kind is Kind.MOVE}
        chosen: list[str] = []
        for folder in sorted(self._known_folders & remote.folders.keys() - local.folders):
            if _below(folder, chosen):
                continue
            inside = folder + "/"
            if (
                all(path in leaving for path in remote.files if path.startswith(inside))
                and all(f in self._known_folders for f in remote.folders if f.startswith(inside))
                and not any(path.startswith(inside) for path in remote.unavailable)
            ):
                chosen.append(folder)
        return chosen

    # --- Executing -----------------------------------------------------------------------

    def _check_disk_space(self, actions: list[Action]) -> None:
        needed = sum(action.size for action in actions if action.kind is Kind.DOWNLOAD)
        free = shutil.disk_usage(self._root).free
        if needed and needed + _DISK_RESERVE > free:
            raise LocalPathError(
                f"Not enough disk space: {needed / 1e9:.2f} GB to download, {free / 1e9:.2f} GB "
                "free. Mount a smaller folder with folder=..."
            )

    def _create_folders(self, local: LocalTree, remote: RemoteTree) -> None:
        """Create folders that are new on one side.

        A known folder that is missing from one side was deleted there, so it is only created
        again if a file inside it has to be transferred.
        """
        for path in sorted(remote.folders.keys() - local.folders - self._known_folders):
            if not _find_clash(path + "/", local, remote):
                (self._root / path).mkdir(parents=True, exist_ok=True)
                local.folders.add(path)
        if self._readonly:
            return
        for path in sorted(local.folders - remote.folders.keys() - self._known_folders):
            if not _find_clash(path + "/", local, remote):
                self._ensure_remote_folder(path, remote)

    def _ensure_remote_folder(self, path: str, remote: RemoteTree) -> str:
        if path in ("", "."):
            return self._remote_root_id
        if path not in remote.folders:
            pure = PurePosixPath(path)
            parent_id = self._ensure_remote_folder(str(pure.parent), remote)
            remote.add_folder(path, self._client.create_folder(pure.name, parent_id), parent_id)
        return remote.folders[path]

    def _remove_folders(
        self,
        trashed: list[str],
        stay: set[str],
        local: LocalTree,
        remote: RemoteTree,
        result: SyncResult,
    ) -> None:
        """``stay`` holds files that must not go to the trash along with their folder."""
        for path in trashed:
            inside = [file for file in remote.files if _below(file, [path])]
            if (self._root / path).exists() or stay.intersection(inside):
                continue  # Created again in the meantime, or a file failed to move out.
            self._client.trash(remote.folders[path])
            result.done[Kind.TRASH].append(path)
            for file in inside:
                self._baseline.pop(file, None)
            remote.remove_folder(path)
        # Folders deleted on Drive. rmdir refuses to remove one that still has files.
        for path in sorted((local.folders & self._known_folders) - remote.folders.keys())[::-1]:
            try:
                (self._root / path).rmdir()
            except OSError:
                continue
            local.folders.discard(path)

    def _execute(self, actions: list[Action], remote: RemoteTree, result: SyncResult) -> None:
        if not actions:
            return
        total = sum(action.size for action in actions)
        if total > _ANNOUNCE_ABOVE:
            print(
                f"[kagglegdrive] Transferring {len(actions)} file(s), {total / 1e9:.2f} GB...",
                flush=True,
            )
        # Folders are created here, one at a time, so workers never race to create the same one.
        parents = {
            action.path: self._ensure_remote_folder(str(PurePosixPath(action.path).parent), remote)
            for action in actions
            if not self._readonly and (action.kind in (Kind.UPLOAD, Kind.MOVE) or action.conflict)
        }
        self._client.abort.clear()
        with ThreadPoolExecutor(_WORKERS) as pool:
            futures = {
                pool.submit(self._perform, action, parents.get(action.path)): action
                for action in actions
            }
            try:
                for future in as_completed(futures):
                    action = futures[future]
                    try:
                        synced = future.result()
                    except KaggleGDriveError as exc:
                        if exc.fatal:
                            raise
                        result.errors[action.path] = str(exc)
                    except OSError as exc:
                        result.errors[action.path] = f"local file error: {exc.strerror or exc}"
                    else:
                        gone = action.source or action.path
                        if action.kind in (Kind.MOVE, Kind.TRASH, Kind.DELETE_LOCAL):
                            self._baseline.pop(gone, None)
                            remote.remove_file(gone)
                        for path, file in synced.items():
                            self._baseline[path] = file
                            remote.add_file(path, file)
                        result.done[action.kind].append(action.path)
            except BaseException:
                # Drop queued transfers and stop running ones at the next chunk. Finished ones
                # that were not collected yet have no baseline, which is safe: the next run
                # compares their hashes.
                self._client.abort.set()
                pool.shutdown(wait=False, cancel_futures=True)
                raise

    # The methods below run in worker threads. They return the files that are now in sync.

    def _perform(self, action: Action, parent_id: str | None) -> dict[str, RemoteFile]:
        if action.kind is Kind.UPLOAD:
            assert action.local and parent_id
            return self._upload(action, action.local, parent_id)
        if action.kind is Kind.DELETE_LOCAL:
            base = self._baseline[action.path]
            if self._client.still_there(base):
                return {action.path: base}  # The listing lagged behind; nothing was deleted.
            self._require_unchanged(action.path, action.local)
            (self._root / action.path).unlink()
            return {}
        assert action.remote
        if action.kind is Kind.DOWNLOAD:
            return self._download(action, action.remote, parent_id)
        if action.kind is Kind.MOVE:
            assert parent_id
            name = PurePosixPath(action.path).name
            self._require_unchanged(action.source, None)
            return {action.path: self._client.move(action.remote, name, parent_id)}
        self._require_unchanged(action.path, None)
        self._client.trash(action.remote.id)
        return {}

    def _download(
        self, action: Action, remote: RemoteFile, parent_id: str | None
    ) -> dict[str, RemoteFile]:
        target = self._root / action.path
        part = self._fetch(remote, target)
        backup = None
        try:
            self._require_unchanged(action.path, action.local)
            if action.conflict and action.local:
                backup = _conflict_path(target, "local", action.local.modified_ms)
                os.replace(target, backup)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
        synced = {action.path: remote}
        if backup and parent_id:
            synced |= self._upload_new(backup, parent_id)
        return synced

    def _upload(self, action: Action, local: LocalFile, parent_id: str) -> dict[str, RemoteFile]:
        target = self._root / action.path
        synced = {}
        if action.conflict and action.remote:
            backup = _conflict_path(target, "drive", action.remote.modified_ms)
            os.replace(self._fetch(action.remote, backup), backup)
            synced = self._upload_new(backup, parent_id)

        file_id = action.remote.id if action.remote else None
        base = self._baseline.get(action.path)
        if file_id is None and base and self._client.still_there(base):
            file_id = base.id  # The listing lagged behind; avoid creating a duplicate.
        # The baseline becomes what Drive really received. If the file changed during the
        # upload, its hash no longer matches and the next run uploads it again.
        synced[action.path] = self._client.upload(
            target, local.modified_ms, name=target.name, parent_id=parent_id, file_id=file_id
        )
        return synced

    def _upload_new(self, path: Path, parent_id: str) -> dict[str, RemoteFile]:
        uploaded = self._client.upload(
            path, _stat(path).modified_ms, name=path.name, parent_id=parent_id
        )
        return {path.relative_to(self._root).as_posix(): uploaded}

    def _fetch(self, file: RemoteFile, target: Path) -> Path:
        """Download to a temporary file next to ``target`` and verify it."""
        target.parent.mkdir(parents=True, exist_ok=True)
        tag = hashlib.sha256(target.name.encode()).hexdigest()[:16]
        part = target.parent / _PART_FILES.replace("*", tag)
        try:
            self._client.download(file, part)
            if _hash_file(part) != file.md5:
                raise KaggleGDriveError("download was corrupted or the Drive file just changed")
            os.utime(part, ns=(file.modified_ms * 1_000_000,) * 2)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        return part

    def _require_unchanged(self, path: str, expected: LocalFile | None) -> None:
        """Refuse to go on if a local file was edited, deleted or created after planning."""
        try:
            current = _stat(self._root / path)
        except FileNotFoundError:
            current = None
        if current != expected:
            raise KaggleGDriveError("the local file changed during the sync")


def _is_part_file(name: str) -> bool:
    return fnmatch.fnmatchcase(name, _PART_FILES)


def _below(path: str, folders: list[str]) -> bool:
    return any(path.startswith(folder + "/") for folder in folders)


def _find_clash(path: str, local: LocalTree, remote: RemoteTree) -> str | None:
    """Explain why a path cannot be synced: a link, or a file on one side and folder on the other.

    Pass a trailing slash to check a folder.
    """
    is_folder = path.endswith("/")
    path = path.rstrip("/")
    if not is_folder and (path in local.folders or path in remote.folders):
        return "a file on one side and a folder on the other"
    ancestors = [str(parent) for parent in PurePosixPath(path).parents][:-1]
    for item in [path, *ancestors]:
        if item in local.links:
            return f"'{item}' is a symbolic link"
        if (is_folder or item != path) and (item in local.files or item in remote.files):
            return f"'{item}' is a file on one side and a folder on the other"
    return None


def _stat(path: Path) -> LocalFile:
    info = path.stat()
    return LocalFile(info.st_size, info.st_mtime_ns, max(info.st_ctime_ns, info.st_mtime_ns))


def _hash_file(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as handle:
        while block := handle.read(_HASH_BLOCK):
            digest.update(block)
    return digest.hexdigest()


def _conflict_path(path: Path, side: str, modified_ms: int) -> Path:
    stamp = datetime.fromtimestamp(modified_ms / 1000, tz=timezone.utc)
    base = f"{path.stem}.conflict-{side}-{stamp:%Y%m%d-%H%M%S}"
    candidate = path.with_name(base + path.suffix)
    counter = 1
    while candidate.exists():
        counter += 1
        candidate = path.with_name(f"{base}-{counter}{path.suffix}")
    return candidate
