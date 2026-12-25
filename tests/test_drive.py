import os
import shutil
import time

import httplib2
import pytest
from google.oauth2.credentials import Credentials

import kagglegdrive
from kagglegdrive import _api, _auth, drive, errors
from kagglegdrive._api import DriveClient


@pytest.fixture
def colab(server, tmp_path, monkeypatch):
    """Mounts at a temporary folder with fast background checks. Returns (mount, MyDrive)."""
    monkeypatch.setattr(drive, "DriveClient", lambda _: DriveClient(http_factory=lambda: server))
    monkeypatch.setattr(drive, "_CHECK_LOCAL", 0.02)
    monkeypatch.setattr(drive, "_CHECK_DRIVE", 0.05)
    monkeypatch.setattr(drive, "_SETTLE", 0)
    point = tmp_path / "content" / "drive"

    def mount(*args, **options):
        options.setdefault("credentials", object())
        drive.mount(str(point), *args, **options)

    return mount, point / "MyDrive"


@pytest.fixture
def sign_outs(monkeypatch):
    calls = []
    monkeypatch.setattr(_auth, "sign_out", lambda: calls.append(1))
    return calls


def wait_for(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_works_like_colab(colab, server, capsys, sign_outs):
    mount, my_drive = colab
    server.file("data.csv", b"1,2", server.folder("project"))
    mount()
    assert "Mounted at" in capsys.readouterr().out
    assert (my_drive / "project/data.csv").read_text() == "1,2"

    (my_drive / "project/out.txt").write_text("result")
    wait_for(lambda: "out.txt" in server.names())
    os.remove(my_drive / "project/data.csv")
    wait_for(lambda: server.names() == ["out.txt"])
    server.file("added.txt", b"x", "root-id")
    wait_for((my_drive / "added.txt").exists)

    (my_drive / "last.txt").write_text("saved by the final sync")
    drive.flush_and_unmount()
    assert "last.txt" in server.names()
    assert not my_drive.exists() and sign_outs
    drive.flush_and_unmount()
    assert "nothing to flush" in capsys.readouterr().out


def test_my_drive_alias(colab, server):
    mount, my_drive = colab
    server.file("a.txt", b"a", "root-id")
    mount()
    alias = my_drive.with_name("My Drive")
    if not os.path.lexists(alias):
        pytest.skip("symlinks are not permitted here")
    assert (alias / "a.txt").read_text() == "a"


def test_mounting_twice(colab, capsys):
    mount, _ = colab
    mount()
    first = drive._active
    mount()
    assert "already mounted" in capsys.readouterr().out and drive._active is first
    mount(force_remount=True)
    assert drive._active is not first and not first.is_running()


def test_remount_still_knows_what_was_deleted(colab, server):
    mount, my_drive = colab
    server.file("a.txt", b"a", "root-id")
    mount()
    drive._active._stop.set()
    drive._active._thread.join()
    os.remove(my_drive / "a.txt")
    mount()  # The background thread is dead, so this mounts again.
    assert drive._active.is_running() and server.names() == []


def test_remount_after_losing_the_local_folder_restores_it(colab, server, capsys):
    mount, my_drive = colab
    server.file("a.txt", b"a", "root-id")
    mount()
    shutil.rmtree(my_drive)
    mount(force_remount=True)
    assert (my_drive / "a.txt").exists() and server.names() == ["a.txt"]


def test_mounting_another_folder_removes_the_old_copies(colab, server):
    mount, my_drive = colab
    server.file("a.txt", b"a", server.folder("one"))
    server.file("b.txt", b"b", server.folder("two"))
    mount(folder="one")
    mount(folder="two")
    assert sorted(p.name for p in my_drive.rglob("*")) == ["b.txt", "two"]
    assert server.names() == ["a.txt", "b.txt"]
    drive.flush_and_unmount()
    assert not my_drive.exists() and server.names() == ["a.txt", "b.txt"]


def test_mount_works_right_after_the_login_expired(colab, server, monkeypatch):
    mount, _ = colab
    monkeypatch.setattr(drive, "_CHECK_LOCAL", 60)
    mount()
    server.failures.append(("GET", "/changes?", 401, "authError"))
    with pytest.raises(errors.AuthError):
        drive.sync()
    mount()
    assert drive._active.is_running()


def test_single_folder(colab, server, capsys):
    mount, my_drive = colab
    server.file("private.txt", b"x", "root-id")
    server.file("a.txt", b"a", server.folder("cats", server.folder("projects")))
    mount(folder="projects/cats")
    assert (my_drive / "projects/cats/a.txt").exists()
    assert not (my_drive / "private.txt").exists()
    (my_drive / "lost.txt").write_text("x")
    wait_for(lambda: "NOT saved to Drive" in capsys.readouterr().out)
    mount(folder="projects/dogs")
    assert "Created the new folder" in capsys.readouterr().out
    assert "dogs" in server.folders()


def test_folder_errors(colab):
    mount, _ = colab
    with pytest.raises(ValueError):
        mount(folder="../x")
    with pytest.raises(errors.NotFoundError, match="nope"):
        mount(folder="nope", readonly=True)


def test_big_drives_need_a_folder(colab, server, monkeypatch):
    mount, my_drive = colab
    monkeypatch.setattr(drive, "_MAX_FILES", 1)
    server.file("a.txt", b"a", "root-id")
    server.file("b.txt", b"b", "root-id")
    with pytest.raises(errors.KaggleGDriveError, match="folder='NAME'"):
        mount()
    assert not my_drive.exists()
    mount(folder="/")
    assert (my_drive / "b.txt").exists()


def test_readonly(colab, server):
    mount, my_drive = colab
    server.file("a.txt", b"a", "root-id")
    mount(readonly=True)
    os.remove(my_drive / "a.txt")
    (my_drive / "b.txt").write_text("b")
    drive.sync()
    assert server.names() == ["a.txt"]
    drive.flush_and_unmount()
    assert (my_drive / "b.txt").exists()  # It is not in Drive, so it is not removed.


def test_sync(colab, server):
    mount, my_drive = colab
    with pytest.raises(errors.KaggleGDriveError, match="not mounted"):
        drive.sync()
    mount()
    (my_drive / "a.txt").write_text("a")
    drive.sync()
    assert server.names() == ["a.txt"]


def test_failed_flush_keeps_everything(colab, server, monkeypatch):
    mount, my_drive = colab
    mount()
    monkeypatch.setattr(drive, "_CHECK_LOCAL", 60)
    mount(force_remount=True)
    (my_drive / "a.txt").write_text("a")
    server.failures.append(("POST", "/upload/", 403, "insufficientFilePermissions"))
    with pytest.raises(errors.SyncFailedError, match=r"a\.txt"):
        drive.flush_and_unmount()
    assert (my_drive / "a.txt").exists() and drive._active.is_running()
    drive.flush_and_unmount()
    assert server.names() == ["a.txt"] and not my_drive.exists()


def test_background_sync_survives_errors_but_stops_when_signed_out(
    colab, server, capsys, sign_outs
):
    mount, _ = colab
    mount()
    server.failures.append(("GET", "/changes?", 400, "badRequest"))
    wait_for(lambda: "will be retried" in capsys.readouterr().out)
    server.failures.append(("GET", "/changes?", 401, "authError"))
    wait_for(lambda: not drive._active.is_running())
    assert "NOT being saved" in capsys.readouterr().out and sign_outs


def test_repeated_errors_are_printed_once(colab, server, capsys):
    mount, my_drive = colab
    server.file("inner.txt", b"i", server.folder("x"))
    my_drive.mkdir(parents=True)
    (my_drive / "x").write_text("a file")
    mount()
    time.sleep(0.4)
    assert capsys.readouterr().out.count("could NOT be synced") == 1


def test_failed_sign_in_is_forgotten(colab, server, sign_outs):
    mount, _ = colab
    server.failures.append(("GET", "/files/root", 403, "insufficientPermissions"))
    with pytest.raises(errors.AuthError, match="does not include Drive"):
        mount()
    assert sign_outs


def test_own_credentials_work_where_nobody_can_sign_in(server, tmp_path, monkeypatch):
    """Real google-auth credentials, through the real HTTP layer, down to a fake network."""

    class Network:
        def request(self, uri, method="GET", body=None, headers=None, **_):
            if uri == "https://oauth2.googleapis.com/token":
                assert b"refresh_token=my-login" in body
                return httplib2.Response({"status": 200}), b'{"access_token": "fresh"}'
            assert headers["authorization"] == "Bearer fresh"
            return server.request(uri, method, body, headers)

    monkeypatch.setenv("KAGGLE_KERNEL_RUN_TYPE", "Batch")
    monkeypatch.setattr(_api, "build_http", Network)
    login = {"refresh_token": "my-login", "client_id": "id", "client_secret": "secret"}
    with pytest.raises(errors.AuthError, match="credentials="):
        drive.mount(tmp_path / "drive")
    server.file("a.txt", b"a", "root-id")
    drive.mount(tmp_path / "drive", credentials=Credentials.from_authorized_user_info(login))
    (tmp_path / "drive/MyDrive/b.txt").write_text("b")
    drive.flush_and_unmount()
    assert server.names() == ["a.txt", "b.txt"]


def test_mountpoint_is_a_file(tmp_path, colab):
    (tmp_path / "content").write_text("x")
    with pytest.raises(errors.LocalPathError):
        colab[0]()


def test_public_names():
    assert set(drive.__all__) == {"mount", "flush_and_unmount", "sync"}
    assert all(hasattr(kagglegdrive, name) for name in kagglegdrive.__all__)
