import os
import shutil
import threading

import pytest

from kagglegdrive import _sync
from kagglegdrive.errors import LocalPathError, NotFoundError, StorageFullError, SyncFailedError

OLD, NEW = "2026-01-01T00:00:00", "2026-09-01T00:00:00"
DOC = "application/vnd.google-apps.document"


# --- Copying ---------------------------------------------------------------------------------


def test_download_nested_files_with_their_times(pair):
    deep = pair.server.folder("b", pair.server.folder("a", pair.remote))
    pair.server.file("top.txt", b"top", pair.remote)
    pair.server.file("deep.txt", b"deep", deep, modified="2026-03-04T05:06:07.890Z")
    assert sorted(pair.sync()["download"]) == ["a/b/deep.txt", "top.txt"]
    assert pair.read("a/b/deep.txt") == "deep"
    assert (pair.root / "a/b/deep.txt").stat().st_mtime == pytest.approx(1772600767.89, abs=0.01)


def test_upload_creates_nested_folders_once(pair):
    for i in range(6):
        pair.write(f"x/y/{i}.txt", str(i))
    assert len(pair.sync()["upload"]) == 6
    assert pair.server.folders() == ["Synced", "x", "y"]


def test_overwriting_keeps_the_same_drive_file(pair):
    pair.write("a.txt", "1")
    pair.sync()
    file_id = pair.server.id("a.txt")
    pair.write("a.txt", "2", NEW)
    assert pair.sync() == {"upload": ["a.txt"]}
    assert pair.server.id("a.txt") == file_id and pair.server.content("a.txt") == b"2"


def test_own_changes_do_not_cause_a_new_listing(pair):
    pair.sync()
    before = pair.server.count("GET", "/files?")
    pair.write("d/a.txt", "a")
    pair.write("b.txt", "b")
    pair.sync()
    os.replace(pair.root / "b.txt", pair.root / "d/c.txt")
    pair.sync()
    shutil.rmtree(pair.root / "d")
    pair.sync()
    pair.server.file("elsewhere.txt", b"x", "root-id")
    assert pair.sync() == {}
    assert pair.server.count("GET", "/files?") == before


def test_new_drive_file_is_seen_after_a_cached_listing(pair):
    pair.sync()
    pair.server.file("new.txt", b"new", pair.remote)
    assert pair.sync() == {"download": ["new.txt"]}


def test_one_sided_edits_travel_even_with_misleading_times(pair):
    there = pair.server.file("remote.txt", b"1", pair.remote)
    pair.write("local.txt", "1", NEW)
    pair.sync()
    pair.server.edit(there, b"2", modified="2020-01-01T00:00:00.000Z")
    pair.write("local.txt", "2", "2020-01-01T00:00:00")
    assert pair.sync() == {"upload": ["local.txt"], "download": ["remote.txt"]}
    assert pair.read("remote.txt") == "2" and pair.server.content("local.txt") == b"2"


def test_empty_folders(pair):
    (pair.root / "mine").mkdir()
    pair.server.folder("theirs", pair.remote)
    pair.sync()
    assert pair.names() == ["mine", "theirs"]
    assert pair.server.folders() == ["Synced", "mine", "theirs"]


# --- Deleting and moving ---------------------------------------------------------------------


def test_local_delete_goes_to_the_drive_trash(pair):
    pair.write("a.txt", "a")
    pair.sync()
    file_id = pair.server.id("a.txt")
    (pair.root / "a.txt").unlink()
    assert pair.sync() == {"trash": ["a.txt"]}
    assert pair.server.items[file_id]["trashed"] is True
    assert pair.sync() == {}


def test_drive_delete_removes_the_local_file(pair):
    file_id = pair.server.file("a.txt", b"a", pair.remote)
    pair.sync()
    pair.server.trash(file_id)
    assert pair.sync() == {"delete_local": ["a.txt"]}
    assert pair.names() == []


def test_an_edit_beats_a_deletion(pair):
    pair.write("here.txt", "1")
    there = pair.server.file("there.txt", b"1", pair.remote)
    pair.sync()
    pair.server.trash(pair.server.id("here.txt"))
    pair.write("here.txt", "edited", NEW)
    (pair.root / "there.txt").unlink()
    pair.server.edit(there, b"edited")
    assert pair.sync() == {"upload": ["here.txt"], "download": ["there.txt"]}


def test_nothing_counts_as_deleted_after_a_restart(pair):
    pair.write("a.txt", "a")
    pair.server.file("b.txt", b"b", pair.remote)
    pair.sync()
    (pair.root / "a.txt").unlink()
    pair.server.trash(pair.server.id("b.txt"))
    pair.restart()
    assert pair.sync() == {"download": ["a.txt"], "upload": ["b.txt"]}


def test_deleted_folder_is_trashed_as_a_whole(pair):
    pair.write("d/a.txt", "a")
    pair.write("d/sub/b.txt", "b")
    pair.sync()
    shutil.rmtree(pair.root / "d")
    before = pair.server.count("PATCH")
    assert pair.sync() == {"trash": ["d"]}
    assert pair.server.count("PATCH") == before + 1
    assert pair.server.folders() == ["Synced"] and pair.sync() == {}


@pytest.mark.parametrize("surprise", ["doc", "new file"])
def test_deleted_folder_with_unseen_content_is_kept(pair, surprise):
    folder = pair.server.folder("d", pair.remote)
    pair.server.file("a.txt", b"a", folder)
    if surprise == "doc":
        pair.server.file("Notes", None, folder, mime=DOC)
    pair.sync()
    shutil.rmtree(pair.root / "d")
    if surprise == "new file":
        pair.server.file("Notes", b"new", folder)
    pair.sync()
    assert pair.server.names() == ["Notes"] and "d" in pair.server.folders()
    assert pair.names() == ([] if surprise == "doc" else ["d", "d/Notes"])


def test_folder_deleted_on_drive_is_removed_here(pair):
    pair.write("d/sub/a.txt", "a")
    pair.sync()
    pair.server.trash(pair.server.id("d"))
    pair.sync()
    assert pair.names() == []
    assert pair.sync() == {}


def test_move_keeps_the_drive_file(pair):
    pair.write("a.txt", "content")
    pair.sync()
    file_id = pair.server.id("a.txt")
    (pair.root / "new").mkdir()
    os.replace(pair.root / "a.txt", pair.root / "new/b.txt")
    uploads = pair.server.count("POST", "/upload/")
    assert pair.sync(min_age=60) == {"move": ["new/b.txt"]}
    assert pair.server.id("b.txt") == file_id
    assert pair.server.items[file_id]["parents"] == [pair.server.id("new")]
    assert pair.server.count("POST", "/upload/") == uploads
    assert pair.sync() == {}


def test_renamed_folder(pair):
    pair.write("old/a.txt", "a")
    pair.write("old/b.txt", "b")
    pair.sync()
    os.replace(pair.root / "old", pair.root / "new")
    assert pair.sync()["trash"] == ["old"]
    assert pair.server.folders() == ["Synced", "new"]
    assert pair.server.names() == ["a.txt", "b.txt"] and pair.sync() == {}


def test_failed_move_does_not_trash_the_file_with_its_old_folder(pair):
    pair.write("old/a.txt", "a")
    pair.sync()
    os.replace(pair.root / "old", pair.root / "new")
    pair.server.failures.append(("PATCH", "/files/", 403, "insufficientFilePermissions"))
    assert pair.engine.run().errors
    assert pair.server.names() == ["a.txt"]
    pair.sync()
    assert pair.server.folders() == ["Synced", "new"] and pair.server.names() == ["a.txt"]


def test_file_missing_from_a_listing_is_not_deleted(pair):
    pair.write("a.txt", "a")
    pair.sync()
    pair.server.hidden_from_list.add(pair.server.id("a.txt"))
    pair.server.file("other.txt", b"x", pair.remote)  # Forces a new listing.
    pair.sync()
    assert pair.read("a.txt") == "a"
    pair.write("a.txt", "a2", NEW)
    pair.sync()
    assert pair.server.content("a.txt") == b"a2"  # content() also checks for duplicates.


def test_vanished_roots_are_errors_not_mass_deletions(pair):
    pair.write("a.txt", "a")
    pair.sync()
    shutil.move(pair.root, pair.root.with_name("moved"))
    with pytest.raises(LocalPathError, match="Nothing was deleted from Drive"):
        pair.engine.run()
    assert pair.server.names() == ["a.txt"]
    shutil.move(pair.root.with_name("moved"), pair.root)
    pair.server.trash(pair.remote)
    with pytest.raises(NotFoundError):
        pair.engine.run()
    assert pair.read("a.txt") == "a"


def test_remove_local_copies_keeps_what_is_not_in_drive(pair):
    pair.write("d/safe.txt", "a")
    pair.sync()
    pair.write("unsaved.txt", "b")
    pair.engine.remove_local_copies()
    assert pair.names() == ["unsaved.txt"]


# --- Conflicts -------------------------------------------------------------------------------


@pytest.mark.parametrize("local_time, winner", [(NEW, "local"), (OLD, "drive")])
def test_conflict_keeps_both_versions_on_both_sides(pair, local_time, winner):
    pair.write("a.txt", "local", local_time)
    pair.server.file("a.txt", b"drive", pair.remote, modified="2026-06-01T00:00:00.000Z")
    pair.sync()
    loser = "drive" if winner == "local" else "local"
    [backup] = [name for name in pair.names() if ".conflict-" in name]
    assert f"conflict-{loser}" in backup and backup.endswith(".txt")
    assert pair.read("a.txt") == winner and pair.read(backup) == loser
    assert pair.server.content("a.txt") == winner.encode()
    assert pair.server.content(backup) == loser.encode()
    assert pair.sync() == {}


def test_identical_files_are_not_a_conflict(pair):
    pair.write("a.txt", "same", NEW)
    pair.server.file("a.txt", b"same", pair.remote)
    assert pair.sync() == {}


def test_file_written_during_upload_is_uploaded_again_without_conflict(pair):
    pair.write("a.txt", "v1")

    def write_more():
        pair.server.on_upload = None
        pair.write("a.txt", "v2", NEW)

    pair.server.on_upload = write_more
    pair.sync()
    assert pair.sync() == {"upload": ["a.txt"]}
    assert pair.server.content("a.txt") == b"v2" and pair.names() == ["a.txt"]


def test_local_edit_during_download_is_not_overwritten(pair, monkeypatch):
    file_id = pair.server.file("a.txt", b"v1", pair.remote)
    pair.sync()
    pair.server.edit(file_id, b"v2")
    download = pair.client.download

    def edit_then_download(file, destination):
        pair.write("a.txt", "mine", NEW)
        download(file, destination)

    monkeypatch.setattr(pair.client, "download", edit_then_download)
    assert "a.txt" in pair.engine.run().errors
    assert pair.names() == ["a.txt"] and pair.read("a.txt") == "mine"


# --- Read-only -------------------------------------------------------------------------------


def test_readonly_never_changes_drive(pair):
    for name in ("deleted", "edited", "updated"):
        pair.server.file(name, b"1", pair.remote)
    pair.restart(readonly=True)
    pair.sync()
    (pair.root / "deleted").unlink()
    pair.write("edited", "mine", NEW)
    pair.write("d/new", "new")
    pair.server.edit(pair.server.id("updated"), b"2")
    before = len(pair.server.changes)
    assert pair.sync() == {"download": ["updated"]}
    assert len(pair.server.changes) == before


# --- Awkward input ---------------------------------------------------------------------------


def test_unsafe_and_unsupported_drive_items(pair, tmp_path):
    pair.server.file("../../escape.txt", b"x", pair.remote)
    pair.server.file("..", b"x", pair.remote)
    pair.server.file("Notes", None, pair.remote, mime=DOC)
    result = pair.engine.run()
    assert set(result.unavailable) == {"../../escape.txt", "..", "Notes"}
    assert pair.names() == [] and not list(tmp_path.rglob("escape.txt"))


def test_newest_of_duplicate_names_is_used(pair):
    pair.server.file("a.txt", b"old", pair.remote, modified="2025-01-01T00:00:00.000Z")
    pair.server.file("a.txt", b"new", pair.remote, modified="2026-01-01T00:00:00.000Z")
    pair.sync()
    assert pair.read("a.txt") == "new"


def test_file_and_folder_with_the_same_name(pair):
    pair.server.file("inner.txt", b"i", pair.server.folder("x", pair.remote))
    pair.write("x", "a file")
    result = pair.engine.run()
    assert set(result.errors) == {"x", "x/inner.txt"} and not any(result.done.values())
    assert pair.read("x") == "a file"


def test_symlinks_are_reported_and_not_followed(pair, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, pair.root / "link", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted here")
    pair.server.file("a.txt", b"a", pair.server.folder("link", pair.remote))
    assert "link" in pair.engine.run().errors
    assert list(outside.iterdir()) == []


# --- Failures --------------------------------------------------------------------------------


def test_one_bad_file_does_not_stop_the_others(pair):
    pair.write("a.txt", "a")
    pair.write("b.txt", "b")
    pair.server.failures.append(("POST", "/upload/", 403, "insufficientFilePermissions"))
    result = pair.engine.run()
    assert len(result.errors) == 1 and len(pair.server.names()) == 1
    with pytest.raises(SyncFailedError, match="1 item"):
        result.raise_for_errors()
    pair.sync()
    assert pair.server.names() == ["a.txt", "b.txt"]


def test_full_drive_aborts_and_the_next_run_recovers(pair):
    pair.write("a.txt", "a")
    pair.write("b.txt", "b")
    pair.server.failures.append(("POST", "/upload/", 403, "storageQuotaExceeded"))
    with pytest.raises(StorageFullError):
        pair.engine.run()
    pair.sync()
    assert pair.server.names() == ["a.txt", "b.txt"]


def test_corrupt_download_is_rejected(pair, monkeypatch):
    pair.server.file("a.txt", b"good", pair.remote)
    monkeypatch.setattr(pair.client, "download", lambda file, dest: dest.write_bytes(b"bad"))
    assert "a.txt" in pair.engine.run().errors
    assert pair.names() == []


def test_not_enough_disk_space(pair, monkeypatch):
    pair.server.file("a.txt", b"a", pair.remote)
    usage = type("Usage", (), {"free": 10})
    monkeypatch.setattr(_sync.shutil, "disk_usage", lambda _: usage)
    with pytest.raises(LocalPathError, match="disk space"):
        pair.engine.run()


# --- Background use --------------------------------------------------------------------------


def test_fresh_files_wait_until_they_settle(pair):
    pair.write("a.txt", "half")
    result = pair.engine.run(min_age=60)
    assert result.postponed == ["a.txt"] and pair.server.names() == []
    assert pair.engine.local_changes()
    assert pair.sync() == {"upload": ["a.txt"]}


def test_a_file_that_never_settles_is_uploaded_anyway(pair, monkeypatch):
    pair.write("log.txt", "1")
    assert pair.engine.run(min_age=60).postponed == ["log.txt"]
    monkeypatch.setattr(_sync, "_MAX_WAIT", 0)
    assert pair.sync(min_age=60) == {"upload": ["log.txt"]}


def test_local_changes(pair):
    assert pair.engine.local_changes()
    pair.write("a.txt", "a")
    pair.sync()
    pair.sync()
    assert not pair.engine.local_changes()
    pair.write("a.txt", "b", NEW)
    assert pair.engine.local_changes()


def test_concurrent_runs_are_serialized(pair):
    pair.write("a.txt", "a")
    threads = [threading.Thread(target=pair.engine.run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert pair.server.names() == ["a.txt"]


def test_large_transfers_are_announced(pair, monkeypatch, capsys):
    monkeypatch.setattr(_sync, "_ANNOUNCE_ABOVE", 0)
    pair.write("a.txt", "x")
    pair.sync()
    assert "Transferring 1 file" in capsys.readouterr().out
