"""Exercise real scans and offline backups against disposable directories."""

import errno
import os
import sqlite3
import subprocess
import sys
import threading

import pytest

from tabarc_media.backup import backup_catalogue
from tabarc_media.catalogue import Catalogue
from tabarc_media.scanner import Scanner


def run_scan(scanner, lib, resume_id=None):
    job = scanner.start(lib, resume_id=resume_id)
    scanner._thread.join(8)
    assert not scanner._thread.is_alive()
    return scanner.catalogue.job(job)


@pytest.fixture
def replacement(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    (root / "film.mkv").write_bytes(b"old")
    (root / "missing.mkv").touch()
    store = Catalogue(tmp_path / "state")
    lib = store.add_library("Films", root, ["films"], [])
    scanner = Scanner(store)
    assert run_scan(scanner, lib)["state"] == "completed"
    old = root.stat()
    root.rename(tmp_path / "original")
    root.mkdir()
    (root / "film.mkv").write_bytes(b"replacement")
    (root / "extra.mkv").touch()
    new = root.stat()
    scanner.reauthorise_root(lib, old.st_dev, old.st_ino, new.st_dev, new.st_ino, "REAUTHORISE")
    return scanner, store, lib, root


@pytest.mark.parametrize("error", [errno.EACCES, errno.ESTALE, errno.EIO])
def test_unreadable_folder_leaves_previous_inventory_intact(replacement, monkeypatch, error):
    scanner, store, lib, root = replacement
    before = store.files(lib)
    blocked = root / "offline"
    blocked.mkdir()
    original = os.scandir

    def unavailable(path):
        if path == blocked:
            raise OSError(error, os.strerror(error))
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", unavailable)
        job = run_scan(scanner, lib)
    assert job["state"] == "completed_with_errors"
    assert store.root_review(lib)["hold_prune"]
    assert store.files(lib) == before
    assert (root / "film.mkv").read_bytes() == b"replacement"
    assert (root.parent / "original" / "film.mkv").read_bytes() == b"old"
    assert run_scan(scanner, lib)["changed"] == 2
    assert not store.root_review(lib)["hold_prune"]
    assert len(store.files(lib)) == 3
    assert run_scan(scanner, lib)["changed"] == 0
    assert len(store.files(lib)) == 2


def test_final_job_write_failure_keeps_hold_and_previous_inventory(replacement):
    scanner, store, lib, _root = replacement
    before = store.files(lib)
    with store.connect() as db:
        db.execute("""CREATE TRIGGER reject_completion BEFORE UPDATE OF state ON jobs
                      WHEN NEW.state='completed' BEGIN SELECT RAISE(ABORT,'test failure'); END""")
    job = run_scan(scanner, lib)
    assert job["state"] == "failed"
    assert "test failure" in job["message"]
    assert store.root_review(lib)["hold_prune"]
    assert store.files(lib) == before


def test_pause_and_active_review_after_first_batch(replacement, monkeypatch):
    scanner, store, lib, root = replacement
    before = store.files(lib)
    for i in range(75):
        (root / f"{i}.mkv").touch()
    waiting = threading.Event()
    release = threading.Event()
    update = store.update_job

    def after_batch(job_id, **kwargs):
        update(job_id, **kwargs)
        if kwargs.get("seen") == 64 and not waiting.is_set():
            waiting.set()
            assert release.wait(8)

    monkeypatch.setattr(store, "update_job", after_batch)
    job_id = scanner.start(lib)
    try:
        assert waiting.wait(8)
        with pytest.raises(ValueError, match="active scan"):
            scanner.reauthorise_root(lib, 0, 0, 1, 1, "REAUTHORISE")
        scanner.pause(job_id)
    finally:
        release.set()
        scanner._thread.join(8)
    assert store.job(job_id)["state"] == "paused"
    assert store.root_review(lib)["hold_prune"]
    assert store.files(lib) == before
    assert run_scan(scanner, lib, job_id)["state"] == "completed"
    assert len(store.files(lib, limit=100)) == 78


def test_clock_correction_cannot_prune_observed_file(tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    (root / "film.mkv").touch()
    store = Catalogue(tmp_path / "state")
    lib = store.add_library("Films", root, ["films"], [])
    times = iter([100.0, 90.0])
    monkeypatch.setattr("tabarc_media.scanner.utc_now", lambda: next(times, 90.0))
    job = run_scan(Scanner(store), lib)
    assert job["state"] == "completed" and job["seen"] == 1
    assert [row["relative_path"] for row in store.files(lib)] == ["film.mkv"]


@pytest.mark.parametrize("redirect", [False, True])
def test_backup_excludes_moved_media_tree(tmp_path, redirect):
    root = tmp_path / "media"
    subdir = root / "films"
    subdir.mkdir(parents=True)
    store = Catalogue(tmp_path / "state")
    store.add_library("Films", root, ["films"], [])
    moved = tmp_path / "relocated"
    root.rename(moved)
    if redirect:
        root.symlink_to(moved, target_is_directory=True)
    target = (root if redirect else moved) / "films" / "private.sqlite3"
    with pytest.raises(ValueError, match="media root"):
        backup_catalogue(store.directory, target)
    assert list((moved / "films").iterdir()) == []
    backup_catalogue(store.directory, tmp_path / "outside.sqlite3")


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_snapshot_cannot_be_a_live_sidecar(tmp_path, suffix):
    store = Catalogue(tmp_path / "state")
    target = store.db_path.with_name(store.db_path.name + suffix)
    assert not target.exists()
    with pytest.raises(ValueError, match="reserved"):
        backup_catalogue(store.directory, target)
    assert not target.exists()


def test_redirect_to_different_tree_is_also_excluded(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    store = Catalogue(tmp_path / "state")
    store.add_library("Films", root, ["films"], [])
    root.rename(tmp_path / "previous")
    current = tmp_path / "current"
    current.mkdir()
    root.symlink_to(current, target_is_directory=True)
    with pytest.raises(ValueError, match="media root"):
        backup_catalogue(store.directory, current / "private.sqlite3")
    assert list(current.iterdir()) == []


def test_replacement_during_scan_discards_staged_rows(replacement, monkeypatch):
    scanner, store, lib, root = replacement
    before = store.files(lib)
    update = store.update_job

    def switch_mount(job_id, **kwargs):
        update(job_id, **kwargs)
        if kwargs.get("seen") == 2 and "state" not in kwargs:
            root.rename(root.parent / "detached")
            root.mkdir()

    monkeypatch.setattr(store, "update_job", switch_mount)
    job = run_scan(scanner, lib)
    assert job["state"] == "failed"
    assert "changed during the scan" in job["message"]
    assert store.root_review(lib)["hold_prune"]
    assert store.files(lib) == before


def test_late_destination_is_preserved(tmp_path, monkeypatch):
    store = Catalogue(tmp_path / "state")
    target = tmp_path / "backup.sqlite3"
    original = os.link

    def publish(source, dest):
        target.write_bytes(b"another backup")
        original(source, dest)

    monkeypatch.setattr(os, "link", publish)
    with pytest.raises(FileExistsError):
        backup_catalogue(store.directory, target)
    assert target.read_bytes() == b"another backup"
    assert not list(tmp_path.glob(".tabarc-backup-*"))


def test_repeat_scan_refreshes_observation_without_counting_a_change(tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    (root / "film.mkv").touch()
    store = Catalogue(tmp_path / "state")
    lib = store.add_library("Films", root, ["films"], [])
    scanner = Scanner(store)
    for instant, changes in [(10.0, 1), (20.0, 0)]:
        monkeypatch.setattr("tabarc_media.scanner.utc_now", lambda t=instant: t)
        job = run_scan(scanner, lib)
        assert job["state"] == "completed" and job["changed"] == changes
        with store.connect() as db:
            assert db.execute("SELECT observed_at FROM files").fetchone()[0] == instant


def test_full_catalogue_rolls_back_publication(replacement, monkeypatch):
    scanner, store, lib, root = replacement
    before = store.files(lib)
    for i in range(300):
        (root / f"{i:04d}-{'a' * 120}.mkv").touch()
    publish = store.finalise_scan
    failures = []

    def limit_growth(db, *args):
        pages = db.execute("PRAGMA main.page_count").fetchone()[0]
        db.execute(f"PRAGMA main.max_page_count={pages}")
        try:
            publish(db, *args)
        except sqlite3.Error as exc:
            failures.append(exc.sqlite_errorcode)
            raise

    with monkeypatch.context() as patch:
        patch.setattr(store, "finalise_scan", limit_growth)
        job = run_scan(scanner, lib)
    assert failures == [sqlite3.SQLITE_FULL]
    assert job["state"] == "failed"
    assert store.files(lib) == before
    assert store.root_review(lib)["hold_prune"]
    assert run_scan(scanner, lib)["changed"] == 302
    assert len(store.files(lib, limit=500)) == 303


def test_process_exit_before_commit_preserves_inventory_and_hold(replacement):
    _scanner, store, lib, root = replacement
    before = store.files(lib)
    # Exit only the disposable child, after the file and root updates but
    # before the final job update. No context managers get to roll back.
    child = """
import os
import sys
from pathlib import Path
from tabarc_media.catalogue import Catalogue
from tabarc_media.instance_lock import CatalogueLock

state = Path(sys.argv[1])
lock = CatalogueLock(state)
store = Catalogue(state)
lib = int(sys.argv[2])
job = store.new_job(lib)
info = Path(store.library(lib)["root"]).stat()
with store.scan_buffer() as db:
    store.stage_batch(db, [("film.mkv", "film", 9999, 123, 1.0)])
    db.create_function("stop_worker", 0, lambda: os._exit(73))
    db.execute('''CREATE TEMP TRIGGER stop_before_commit BEFORE UPDATE OF state ON main.jobs
                  WHEN NEW.state='completed' BEGIN SELECT stop_worker(); END''')
    store.finalise_scan(db, lib, job, info.st_dev, info.st_ino)
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(store.directory), str(lib)],
        timeout=20, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 73, result.stderr
    restarted = Catalogue(store.directory)
    assert restarted.files(lib) == before
    assert restarted.root_review(lib)["hold_prune"]
    job = restarted.jobs()[0]
    assert job["state"] == "paused"
    assert run_scan(Scanner(restarted), lib, job["id"])["state"] == "completed"
    assert len(restarted.files(lib)) == 3
    assert (root / "film.mkv").read_bytes() == b"replacement"


def test_restore_snapshot_to_separate_state_directory(replacement, tmp_path):
    scanner, store, lib, _root = replacement
    before = store.files(lib)
    history = store.root_review(lib)["history"]
    restore = tmp_path / "restored"
    restore.mkdir()
    backup_catalogue(store.directory, restore / "catalogue.sqlite3")
    assert run_scan(scanner, lib)["state"] == "completed"
    recovered = Catalogue(restore)
    assert recovered.files(lib) == before
    assert recovered.root_review(lib)["history"] == history
    assert recovered.root_review(lib)["hold_prune"]
    with recovered.connect() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert run_scan(Scanner(recovered), lib)["state"] == "completed"
    assert recovered.files(lib) == store.files(lib)


def test_pause_is_refused_once_publication_begins(replacement, monkeypatch):
    scanner, store, lib, _root = replacement
    publish = store.finalise_scan

    def check_pause(db, library_id, job_id, *identity):
        with pytest.raises(ValueError, match="not running"):
            scanner.pause(job_id)
        publish(db, library_id, job_id, *identity)

    monkeypatch.setattr(store, "finalise_scan", check_pause)
    assert run_scan(scanner, lib)["state"] == "completed"
    assert len(store.files(lib)) == 3
