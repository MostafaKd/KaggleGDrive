import os
from datetime import datetime, timezone

import pytest
from fake_drive import FakeDrive

from kagglegdrive import _auth, drive
from kagglegdrive._api import DriveClient
from kagglegdrive._sync import SyncEngine


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.delenv("KAGGLE_KERNEL_RUN_TYPE", raising=False)
    yield
    if drive._active:
        drive._active._stop.set()
        drive._active._thread.join()
        drive._active = None
    _auth.sign_out()


@pytest.fixture
def server():
    return FakeDrive()


@pytest.fixture
def client(server):
    return DriveClient(http_factory=lambda: server)


class Pair:
    """A synced local folder and Drive folder, with shortcuts for arranging both sides."""

    def __init__(self, server, client, root):
        self.server, self.client, self.root = server, client, root
        self.remote = server.folder("Synced")
        self.restart()

    def restart(self, readonly=False):
        """A new engine remembers nothing, like after a kernel restart."""
        self.engine = SyncEngine(self.client, self.root, self.remote, readonly)

    def write(self, path, text, modified="2026-01-01T00:00:00"):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())
        stamp = datetime.fromisoformat(modified).replace(tzinfo=timezone.utc).timestamp()
        os.utime(target, (stamp, stamp))
        return target

    def read(self, path):
        return (self.root / path).read_bytes().decode()

    def names(self):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))

    def sync(self, **options):
        """Sync, expecting no errors, and return what was done as {"upload": [paths], ...}."""
        result = self.engine.run(**options)
        assert not result.errors, result.errors
        return {kind.name.lower(): paths for kind, paths in result.done.items() if paths}


@pytest.fixture
def pair(server, client, tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    return Pair(server, client, root)
