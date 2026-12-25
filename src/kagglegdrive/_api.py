"""Thin, typed wrapper around the Drive v3 API.

This is the only module that knows about google-api-python-client. The sync engine
depends on this class's public methods, which makes it easy to fake in tests.
"""

from __future__ import annotations

import http.client
import json
import os
import ssl
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import google_auth_httplib2
import httplib2
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest, MediaFileUpload, MediaIoBaseDownload, build_http

from .errors import (
    AuthError,
    DriveError,
    KaggleGDriveError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    StorageFullError,
)

FOLDER_MIME = "application/vnd.google-apps.folder"
_FILE_FIELDS = "id,name,mimeType,md5Checksum,size,modifiedTime,parents,trashed"
_RETRIES = 5
_CHUNK = 16 * 1024 * 1024  # Must be a multiple of 256 KiB.
_RESUMABLE_ABOVE = 5 * 1024 * 1024
_PARENTS_PER_QUERY = 40


@dataclass(frozen=True)
class RemoteFile:
    id: str
    name: str
    parent_id: str
    md5: str
    size: int
    modified_ms: int


@dataclass(frozen=True)
class Change:
    """One entry of Drive's change log. ``md5`` is None for folders and Google Docs."""

    file_id: str
    gone: bool
    name: str = ""
    parents: tuple[str, ...] = ()
    md5: str | None = None


@dataclass
class RemoteTree:
    """Everything below the synced folder, keyed by POSIX-style relative path."""

    root_id: str
    files: dict[str, RemoteFile] = field(default_factory=dict)
    folders: dict[str, str] = field(default_factory=dict)
    unavailable: dict[str, str] = field(default_factory=dict)
    # Every listed item, including unavailable ones, as ID -> (name, parent ID, MD5).
    items: dict[str, tuple[str, str, str | None]] = field(default_factory=dict)

    def add_file(self, path: str, file: RemoteFile) -> None:
        self.files[path] = file
        self.items[file.id] = (file.name, file.parent_id, file.md5)

    def add_folder(self, path: str, folder_id: str, parent_id: str) -> None:
        self.folders[path] = folder_id
        self.items[folder_id] = (path.rsplit("/", 1)[-1], parent_id, None)

    def remove_file(self, path: str) -> None:
        file = self.files.pop(path, None)
        if file:
            self.items.pop(file.id, None)

    def remove_folder(self, path: str) -> None:
        inside = path + "/"
        for file in [p for p in self.files if p.startswith(inside)]:
            self.remove_file(file)
        for folder in [p for p in self.folders if p == path or p.startswith(inside)]:
            self.items.pop(self.folders.pop(folder), None)

    def is_news(self, change: Change) -> bool:
        """Whether a change differs from this tree. Our own changes do not."""
        if change.file_id == self.root_id:
            return change.gone
        known = self.items.get(change.file_id)
        if known is None:
            inside = any(p == self.root_id or p in self.items for p in change.parents)
            return inside and not change.gone
        name, parent_id, md5 = known
        return (
            change.gone
            or name != change.name
            or parent_id not in change.parents
            or md5 != change.md5
        )


class DriveClient:
    def __init__(
        self, credentials: Any = None, *, http_factory: Callable[[], Any] | None = None
    ) -> None:
        if http_factory is None:

            def http_factory() -> Any:
                return google_auth_httplib2.AuthorizedHttp(credentials, http=build_http())

        self._http_factory = http_factory
        self._local = threading.local()
        self.abort = threading.Event()  # Set to stop running transfers at the next chunk.
        # The discovery document is bundled with the library, so this makes no request.
        self._service = build(
            "drive",
            "v3",
            http=self._http(),
            requestBuilder=self._build_request,
            cache_discovery=False,
            static_discovery=True,
        )

    # httplib2 is not thread-safe, so every thread gets its own connection.
    def _http(self) -> Any:
        if not hasattr(self._local, "http"):
            self._local.http = self._http_factory()
        return self._local.http

    def _build_request(self, _http: Any, *args: Any, **kwargs: Any) -> HttpRequest:
        return HttpRequest(self._http(), *args, **kwargs)

    # --- Folders -------------------------------------------------------------------------

    def check_folder(self, folder_id: str) -> None:
        """Raise if a folder has been deleted or moved to the trash."""
        with _translated("open the Drive folder"):
            data = (
                self._service.files()
                .get(fileId=folder_id, fields="trashed")
                .execute(num_retries=_RETRIES)
            )
        if data.get("trashed"):
            raise NotFoundError("The Drive folder was moved to the trash. Restore it or remount.")

    def root_id(self) -> str:
        """The ID of My Drive itself."""
        with _translated("open My Drive"):
            data = (
                self._service.files().get(fileId="root", fields="id").execute(num_retries=_RETRIES)
            )
        return str(data["id"])

    def open_folder(self, path: str, create: bool = True) -> tuple[str, bool]:
        """Find a folder path below My Drive, creating what is missing if ``create`` is set.

        Returns its ID and whether it was created.
        """
        parent, created = "root", False
        parts = [part for part in path.split("/") if part]
        for index, name in enumerate(parts):
            matches = self._find_folders(name, parent)
            shown = "/".join(parts[: index + 1])
            if not matches and not create:
                raise NotFoundError(f"There is no folder '{shown}' in your Drive.")
            if len(matches) > 1:
                raise DriveError(
                    f"Your Drive has {len(matches)} folders at '{shown}'. Rename one of them."
                )
            created = not matches
            parent = matches[0] if matches else self.create_folder(name, parent)
        return parent, created

    def _find_folders(self, name: str, parent: str) -> list[str]:
        query = (
            f"name = {_quote(name)} and {_quote(parent)} in parents "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        return [item["id"] for item in self._list(query)]

    def create_folder(self, name: str, parent_id: str) -> str:
        with _translated(f"create the Drive folder '{name}'"):
            data = (
                self._service.files()
                .create(
                    body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                    fields="id",
                )
                .execute(num_retries=_RETRIES)
            )
        return str(data["id"])

    # --- Listing -------------------------------------------------------------------------

    def list_tree(self, root_id: str) -> RemoteTree:
        """List everything below ``root_id``, breadth first, several folders per request."""
        tree = RemoteTree(root_id)
        level = {root_id: ""}
        while level:
            children: dict[str, str] = {}
            ids = list(level)
            for start in range(0, len(ids), _PARENTS_PER_QUERY):
                batch = ids[start : start + _PARENTS_PER_QUERY]
                clause = " or ".join(f"{_quote(folder)} in parents" for folder in batch)
                # Newest first: Drive allows duplicate names, and the newest one is used.
                items = self._list(f"({clause}) and trashed = false", "modifiedTime desc")
                for item in items:
                    parent = next(p for p in item["parents"] if p in level)
                    self._add_item(tree, item, parent, level[parent], children)
            level = children
        return tree

    @staticmethod
    def _add_item(
        tree: RemoteTree,
        item: dict[str, Any],
        parent_id: str,
        prefix: str,
        children: dict[str, str],
    ) -> None:
        if item["id"] in tree.items:
            return
        name, md5 = item["name"], item.get("md5Checksum")
        path = prefix + name
        tree.items[item["id"]] = (name, parent_id, md5)
        # Drive names are free text. Never let one escape the local folder.
        if not is_safe_name(name):
            tree.unavailable[path] = "the name cannot be used for a local file"
        elif path in tree.files or path in tree.folders:
            tree.unavailable[path] = "Drive has several items with this name; the newest is used"
        elif item["mimeType"] == FOLDER_MIME:
            tree.add_folder(path, item["id"], parent_id)
            children[item["id"]] = path + "/"
        elif md5 is None:
            tree.unavailable[path] = "not a regular file"
        else:
            tree.add_file(path, _remote_file(item, parent_id))

    def _list(self, query: str, order_by: str | None = None) -> Iterator[dict[str, Any]]:
        token = None
        while True:
            with _translated("list Drive files"):
                page = (
                    self._service.files()
                    .list(
                        q=query,
                        orderBy=order_by,
                        pageToken=token,
                        pageSize=1000,
                        fields=f"nextPageToken,files({_FILE_FIELDS})",
                    )
                    .execute(num_retries=_RETRIES)
                )
            yield from page.get("files", [])
            token = page.get("nextPageToken")
            if not token:
                return

    def start_page_token(self) -> str:
        with _translated("read the Drive change log"):
            data = self._service.changes().getStartPageToken().execute(num_retries=_RETRIES)
        return str(data["startPageToken"])

    def list_changes(self, token: str) -> tuple[list[Change], str]:
        """Return the changes since ``token`` and the token to use next time."""
        changes: list[Change] = []
        while True:
            with _translated("read the Drive change log"):
                page = (
                    self._service.changes()
                    .list(
                        pageToken=token,
                        pageSize=1000,
                        fields="nextPageToken,newStartPageToken,"
                        "changes(fileId,removed,file(name,parents,md5Checksum,trashed))",
                    )
                    .execute(num_retries=_RETRIES)
                )
            for item in page.get("changes", []):
                if "fileId" in item:
                    file = item.get("file", {})
                    changes.append(
                        Change(
                            item["fileId"],
                            gone=item.get("removed", False) or file.get("trashed", False),
                            name=file.get("name", ""),
                            parents=tuple(file.get("parents", ())),
                            md5=file.get("md5Checksum"),
                        )
                    )
            if "nextPageToken" not in page:
                return changes, str(page["newStartPageToken"])
            token = page["nextPageToken"]

    def still_there(self, file: RemoteFile) -> bool:
        """Check by ID, because a listing can lag behind and miss a recent file."""
        try:
            with _translated(f"check '{file.name}'"):
                data = (
                    self._service.files()
                    .get(fileId=file.id, fields="name,parents,trashed")
                    .execute(num_retries=_RETRIES)
                )
        except NotFoundError:
            return False
        return (
            not data.get("trashed")
            and data["name"] == file.name
            and file.parent_id in data.get("parents", [])
        )

    # --- Content -------------------------------------------------------------------------

    def download(self, file: RemoteFile, destination: Path) -> None:
        with open(destination, "wb") as handle:
            if file.size == 0:
                return
            with _translated(f"download '{file.name}'"):
                request = self._service.files().get_media(fileId=file.id)
                downloader = MediaIoBaseDownload(handle, request, chunksize=_CHUNK)
                done = False
                while not done:
                    self._check_abort()
                    _, done = downloader.next_chunk(num_retries=_RETRIES)

    def upload(
        self,
        source: Path,
        modified_ms: int,
        *,
        name: str,
        parent_id: str,
        file_id: str | None = None,
    ) -> RemoteFile:
        """Create a file, or replace the content of ``file_id`` if it is given."""
        media = MediaFileUpload(
            str(source), chunksize=_CHUNK, resumable=source.stat().st_size > _RESUMABLE_ABOVE
        )
        body: dict[str, Any] = {"modifiedTime": _to_rfc3339(modified_ms)}
        common = {"media_body": media, "fields": _FILE_FIELDS}
        try:
            with _translated(f"upload '{name}'"):
                if file_id:
                    request = self._service.files().update(fileId=file_id, body=body, **common)
                else:
                    body |= {"name": name, "parents": [parent_id]}
                    request = self._service.files().create(body=body, **common)
                if request.resumable is None:
                    data = request.execute(num_retries=_RETRIES)
                else:
                    data = None
                    while data is None:
                        self._check_abort()
                        _, data = request.next_chunk(num_retries=_RETRIES)
        finally:
            media.stream().close()
        return _remote_file(data, parent_id)

    def move(self, file: RemoteFile, name: str, parent_id: str) -> RemoteFile:
        """Rename a file and/or move it to another folder."""
        options = {}
        if parent_id != file.parent_id:
            options = {"addParents": parent_id, "removeParents": file.parent_id}
        with _translated(f"move '{file.name}'"):
            self._service.files().update(
                fileId=file.id, body={"name": name}, fields="id", **options
            ).execute(num_retries=_RETRIES)
        return replace(file, name=name, parent_id=parent_id)

    def trash(self, file_id: str) -> None:
        """Move a file or folder to the trash, where the user can restore it."""
        with _translated("move an item to the Drive trash"):
            self._service.files().update(
                fileId=file_id, body={"trashed": True}, fields="id"
            ).execute(num_retries=_RETRIES)

    def _check_abort(self) -> None:
        if self.abort.is_set():
            raise DriveError("transfer cancelled")


def is_safe_name(name: str) -> bool:
    forbidden = "/\\\0" + (":" if os.name == "nt" else "")
    return name not in ("", ".", "..") and not any(char in name for char in forbidden)


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _remote_file(item: dict[str, Any], parent_id: str) -> RemoteFile:
    modified = datetime.fromisoformat(item["modifiedTime"].replace("Z", "+00:00"))
    return RemoteFile(
        id=item["id"],
        name=item["name"],
        parent_id=parent_id,
        md5=item["md5Checksum"],
        size=int(item.get("size", 0)),
        modified_ms=round(modified.timestamp() * 1000),
    )


def _to_rfc3339(modified_ms: int) -> str:
    seconds, millis = divmod(modified_ms, 1000)
    stamp = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return f"{stamp:%Y-%m-%dT%H:%M:%S}.{millis:03d}Z"


# --- Error translation -------------------------------------------------------------------


@contextmanager
def _translated(action: str) -> Iterator[None]:
    """Turn library exceptions into this package's errors.

    Local disk errors (plain OSError) deliberately pass through unchanged.
    """
    try:
        yield
    except HttpError as exc:
        raise _from_http_error(exc, action) from exc
    except RefreshError as exc:
        raise AuthError(
            f"The Google sign-in no longer works. Run drive.mount() again. ({exc})"
        ) from exc
    except (
        TransportError,
        httplib2.HttpLib2Error,
        http.client.HTTPException,
        ConnectionError,
        TimeoutError,
        ssl.SSLError,
    ) as exc:
        raise NetworkError(
            f"Could not {action}: no connection to Google ({type(exc).__name__}). "
            "On Kaggle, check that Internet is on in the notebook's settings panel."
        ) from exc


def _from_http_error(exc: HttpError, action: str) -> KaggleGDriveError:
    status = int(exc.resp.status)
    reason, message = _error_details(exc)
    if status == 401:
        return AuthError("The Google sign-in no longer works. Run drive.mount() again.")
    if reason in ("insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"):
        return AuthError(
            "The Google sign-in does not include Drive. Run drive.mount() again and allow every "
            "permission Google lists."
        )
    if status == 404:
        return NotFoundError(f"Could not {action}: it no longer exists on Drive.")
    if reason == "storageQuotaExceeded":
        return StorageFullError(
            f"Could not {action}: Google Drive storage is full. Free some space, then sync again."
        )
    if status == 429 or reason in (
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "dailyLimitExceeded",
    ):
        return RateLimitError(
            f"Could not {action}: Google's request limit was reached. Wait a few minutes."
        )
    return DriveError(f"Could not {action}: {message or reason or f'HTTP {status}'}")


def _error_details(exc: HttpError) -> tuple[str, str]:
    try:
        error = json.loads(exc.content)["error"]
        details = error.get("errors") or [{}]
        return str(details[0].get("reason", "")), str(error.get("message", ""))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return "", ""
