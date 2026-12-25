"""An in-memory Drive v3 server that plugs in at the HTTP layer.

Tests run the real DriveClient and the real google-api-python-client against it, so request
building, paging, uploads and error parsing are all exercised without a network.
"""

from __future__ import annotations

import email
import hashlib
import itertools
import json
import re
import threading
from urllib.parse import parse_qs, urlsplit

import httplib2

FOLDER = "application/vnd.google-apps.folder"


class FakeDrive:
    def __init__(self):
        self.items = {"root-id": {"id": "root-id", "name": "My Drive", "mimeType": FOLDER}}
        self.items["root-id"].update(parents=[""], trashed=False, modifiedTime="2020")
        self.changes = []
        self.requests = []
        self.failures = []  # (method, uri substring, status, reason), each used once.
        self.page_size = 2  # Small, so that paging is always exercised.
        self.hidden_from_list = set()
        self.on_upload = None
        self._sessions = {}
        self._ids = itertools.count(1)
        self._lock = threading.RLock()

    # --- Test helpers --------------------------------------------------------------------

    def folder(self, name, parent="root-id"):
        return self._save({"name": name, "mimeType": FOLDER, "parents": [parent]})["id"]

    def file(self, name, content, parent, modified="2026-01-01T00:00:00.000Z", mime="text/plain"):
        meta = {"name": name, "parents": [parent], "modifiedTime": modified, "mimeType": mime}
        return self._save(meta, content)["id"]

    def edit(self, file_id, content, modified="2026-06-01T00:00:00.000Z"):
        self._save({"modifiedTime": modified}, content, file_id)

    def trash(self, file_id):
        self._save({"trashed": True}, None, file_id)

    def content(self, name):
        found = [i for i in self.items.values() if i["name"] == name and not self._trashed(i)]
        assert len(found) == 1, f"{len(found)} live items called {name!r}"
        return found[0]["content"]

    def id(self, name):
        [item] = [i for i in self.items.values() if i["name"] == name and not self._trashed(i)]
        return item["id"]

    def folders(self):
        live = [i for i in self.items.values() if not self._trashed(i)]
        return sorted(i["name"] for i in live if i["mimeType"] == FOLDER and i["id"] != "root-id")

    def names(self):
        live = [i for i in self.items.values() if not self._trashed(i)]
        return sorted(i["name"] for i in live if i["mimeType"] != FOLDER)

    def count(self, method, part=""):
        return sum(1 for m, uri in self.requests if m == method and part in uri)

    # --- httplib2 interface --------------------------------------------------------------

    def request(self, uri, method="GET", body=None, headers=None, **_):
        with self._lock:
            self.requests.append((method, uri))
            for failure in self.failures:
                if failure[0] == method and failure[1] in uri:
                    self.failures.remove(failure)
                    return self._error(failure[2], failure[3])
            url = urlsplit(uri)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            headers = {k.lower(): v for k, v in (headers or {}).items()}
            if hasattr(body, "read"):
                body = body.read()
            if isinstance(body, str):
                body = body.encode()
            if "session" in query:
                return self._resumable_chunk(query["session"], headers, body)
            return self._route(url.path, method, query, headers, body)

    def _route(self, path, method, query, headers, body):
        file_id = path.rsplit("/files/", 1)[1] if "/files/" in path else None
        file_id = "root-id" if file_id == "root" else file_id
        if path.endswith("/changes/startPageToken"):
            return self._json({"startPageToken": str(len(self.changes))})
        if path.endswith("/changes"):
            return self._list_changes(int(query["pageToken"]))
        if file_id and file_id not in self.items:
            return self._error(404, "notFound")
        if method == "GET" and file_id:
            item = self.items[file_id]
            if query.get("alt") == "media":
                return self._media(item["content"], headers)
            return self._json(self._public(item))
        if method == "GET":
            return self._list_files(query)
        if path.startswith("/upload/"):
            if query["uploadType"] == "resumable":
                session = str(next(self._ids))
                self._sessions[session] = [json.loads(body), file_id, b""]
                location = f"https://www.googleapis.com/upload?session={session}"
                return self._respond(200, b"", location=location)
            meta, content = self._parse_multipart(headers["content-type"], body)
            return self._json(self._public(self._receive(meta, content, file_id)))
        meta = json.loads(body)
        if "addParents" in query:
            assert self.items[file_id]["parents"] == [query["removeParents"]]
            meta["parents"] = [query["addParents"]]
        return self._json(self._public(self._save(meta, None, file_id)))

    def _receive(self, meta, content, file_id):
        if self.on_upload:
            self.on_upload()
        return self._save(meta, content, file_id)

    def _resumable_chunk(self, session, headers, body):
        state = self._sessions[session]
        state[2] += body
        total = int(headers["content-range"].rsplit("/", 1)[1])
        if len(state[2]) < total:
            return self._respond(308, b"", range=f"bytes=0-{len(state[2]) - 1}")
        meta, file_id, content = self._sessions.pop(session)
        return self._json(self._public(self._receive(meta, content, file_id)))

    def _list_files(self, query):
        q = query["q"]
        parents = {"root-id" if p == "root" else p for p in re.findall(r"'([^']+)' in parents", q)}
        name = re.search(r"name = '((?:\\.|[^'\\])*)'", q)
        found = [
            item
            for item in self.items.values()
            if parents & set(item["parents"])
            and not self._trashed(item)
            and item["id"] not in self.hidden_from_list
            and (name is None or item["name"] == re.sub(r"\\(.)", r"\1", name[1]))
            and ("mimeType = " not in q or item["mimeType"] == FOLDER)
        ]
        found.sort(key=lambda item: item["modifiedTime"], reverse=True)
        start = int(query.get("pageToken", 0))
        page = {"files": [self._public(i) for i in found[start : start + self.page_size]]}
        if start + self.page_size < len(found):
            page["nextPageToken"] = str(start + self.page_size)
        return self._json(page)

    def _list_changes(self, start):
        end = start + self.page_size
        page = {
            "changes": [
                {"fileId": i, "file": self._public(self.items[i])} for i in self.changes[start:end]
            ]
        }
        if end < len(self.changes):
            page["nextPageToken"] = str(end)
        else:
            page["newStartPageToken"] = str(len(self.changes))
        return self._json(page)

    def _save(self, meta, content=None, file_id=None):
        if file_id is None:
            file_id = f"id{next(self._ids)}"
            self.items[file_id] = {
                "id": file_id,
                "mimeType": "text/plain",
                "modifiedTime": "2026-01-01T00:00:00.000Z",
                "trashed": False,
            }
        item = self.items[file_id]
        item.update(meta)
        if item["parents"] == ["root"]:
            item["parents"] = ["root-id"]
        if content is not None:
            item["content"] = content
            if not item["mimeType"].startswith("application/vnd.google-apps."):
                item["md5Checksum"] = hashlib.md5(content).hexdigest()
                item["size"] = str(len(content))
        self.changes.append(file_id)
        return item

    def _trashed(self, item):
        while item:
            if item["trashed"]:
                return True
            item = self.items.get(item["parents"][0])
        return False

    def _public(self, item):
        data = {k: v for k, v in item.items() if k != "content"}
        return data | {"trashed": self._trashed(item)}

    @staticmethod
    def _parse_multipart(content_type, body):
        message = email.message_from_bytes(
            b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
        )
        meta, media = message.get_payload()
        return json.loads(meta.get_payload()), media.get_payload(decode=True)

    def _media(self, content, headers):
        first, last = re.match(r"bytes=(\d+)-(\d+)", headers["range"]).groups()
        chunk = content[int(first) : int(last) + 1]
        total = f"bytes {first}-{int(first) + len(chunk) - 1}/{len(content)}"
        return self._respond(206, chunk, **{"content-range": total})

    def _json(self, data):
        return self._respond(200, json.dumps(data).encode(), **{"content-type": "application/json"})

    def _error(self, status, reason):
        error = {"code": status, "message": reason, "errors": [{"reason": reason}]}
        return self._respond(status, json.dumps({"error": error}).encode())

    @staticmethod
    def _respond(status, content, **headers):
        return httplib2.Response({"status": str(status), **headers}), content
