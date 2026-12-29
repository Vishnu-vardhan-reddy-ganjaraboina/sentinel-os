from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from sentinel.memory.lifecycle import MemoryLifecycle


def _make_backup(path: Path, value: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE storage (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO storage (key, value) VALUES (?, ?)",
            ("restore-marker", value),
        )
        connection.commit()
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        connection.close()


def test_concurrent_restores_use_independent_temporary_files(tmp_path):
    backup_a = tmp_path / "backup-a.db"
    backup_b = tmp_path / "backup-b.db"
    destination = tmp_path / "destination.db"

    _make_backup(backup_a, "snapshot-a")
    _make_backup(backup_b, "snapshot-b")

    start = Barrier(2)

    def restore_after_barrier(backup: Path) -> Path:
        start.wait(timeout=10)
        return MemoryLifecycle.restore(backup, destination)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(restore_after_barrier, backup_a)
        second = executor.submit(restore_after_barrier, backup_b)
        outcomes = []
        for future in (first, second):
            try:
                outcomes.append(future.result(timeout=30))
            except FileExistsError:
                outcomes.append("destination-already-published")

    assert outcomes.count(destination.resolve()) == 1
    assert outcomes.count("destination-already-published") == 1

    check = sqlite3.connect(destination)
    try:
        assert check.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        tables = {
            row[0]
            for row in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "storage" in tables
        value = check.execute(
            "SELECT value FROM storage WHERE key = ?",
            ("restore-marker",),
        ).fetchone()[0]
        assert value in {"snapshot-a", "snapshot-b"}
    finally:
        check.close()

    assert list(tmp_path.glob(".destination.db.*.restore-staging")) == []


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_backup_rejects_symlink_source(tmp_path):
    source = tmp_path / "real-source.db"
    linked_source = tmp_path / "linked-source.db"
    destination = tmp_path / "backup.db"
    _make_backup(source, "source")
    try:
        linked_source.symlink_to(source)
    except OSError:
        pytest.skip("symlink creation is not permitted")

    with pytest.raises(ValueError, match="symlinks or reparse"):
        MemoryLifecycle.backup(linked_source, destination)

    assert not destination.exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
@pytest.mark.skipif(os.name == "nt", reason="Windows locks an open SQLite source")
def test_backup_detects_source_replacement_during_open(tmp_path, monkeypatch):
    import sentinel.memory.lifecycle as lifecycle

    source = tmp_path / "source.db"
    replacement = tmp_path / "replacement.db"
    moved = tmp_path / "original.db"
    destination = tmp_path / "backup.db"
    _make_backup(source, "original")
    _make_backup(replacement, "replacement")
    real_connect = lifecycle.sqlite3.connect
    replaced = False

    def replace_after_open(database, *args, **kwargs):
        nonlocal replaced
        connection = real_connect(database, *args, **kwargs)
        if not replaced and str(database).startswith(source.as_uri()):
            source.rename(moved)
            replacement.rename(source)
            replaced = True
        return connection

    monkeypatch.setattr(lifecycle.sqlite3, "connect", replace_after_open)
    with pytest.raises(
        RuntimeError, match="Backup source changed while opening SQLite"
    ):
        MemoryLifecycle.backup(source, destination)

    assert replaced
    assert not destination.exists()
    assert source.exists()
    assert moved.exists()

def test_backup_detects_staging_file_replacement_before_publication(
    tmp_path, monkeypatch
):
    import sentinel.memory.lifecycle as lifecycle

    source = tmp_path / "source.db"
    destination = tmp_path / "backup.db"
    _make_backup(source, "source-data")
    real_validated_path = lifecycle._validated_restore_path
    replaced = False
    def replace_before_publish(path, *, allow_missing):
        nonlocal replaced
        validated = real_validated_path(path, allow_missing=allow_missing)
        if validated.suffix == ".backup-tmp" and not replaced:
            replacement = tmp_path / "replacement.db"
            _make_backup(replacement, "attacker-data")
            validated.unlink()
            replacement.rename(validated)
            replaced = True
        return validated

    monkeypatch.setattr(
        lifecycle, "_validated_restore_path", replace_before_publish
    )
    with pytest.raises(
        RuntimeError, match="Backup staging file changed before publication"
    ):
        MemoryLifecycle.backup(source, destination)

    assert replaced
    assert not destination.exists()


def test_backup_does_not_overwrite_existing_destination(tmp_path):
    source = tmp_path / "source.db"
    destination = tmp_path / "existing-backup.db"
    _make_backup(source, "new-backup")
    destination.write_bytes(b"preserve-existing-backup")

    with pytest.raises(FileExistsError):
        MemoryLifecycle.backup(source, destination)

    assert destination.read_bytes() == b"preserve-existing-backup"
    assert list(tmp_path.glob(".existing-backup.db.*.backup-tmp")) == []


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_backup_rejects_symlink_destination(tmp_path):
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    linked = tmp_path / "linked-backup.db"
    _make_backup(source, "new-backup")
    target.write_bytes(b"preserve-link-target")
    try:
        linked.symlink_to(target)
    except OSError:
        pytest.skip("symlink creation is not permitted")

    with pytest.raises(ValueError, match="symlinks or reparse"):
        MemoryLifecycle.backup(source, linked)

    assert linked.is_symlink()
    assert target.read_bytes() == b"preserve-link-target"


def test_backup_rejects_symlink_destination_parent(tmp_path):
    source = tmp_path / "source.db"
    real_parent = tmp_path / "real-parent"
    linked_parent = tmp_path / "linked-parent"
    real_parent.mkdir()
    _make_backup(source, "source")
    try:
        linked_parent.symlink_to(real_parent, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not permitted")

    with pytest.raises(ValueError, match="symlinks or reparse"):
        MemoryLifecycle.backup(source, linked_parent / "backup.db")

    assert list(real_parent.iterdir()) == []


def test_compact_sqlite_rejects_symlink_database(tmp_path):
    database = tmp_path / "database.db"
    linked = tmp_path / "linked.db"
    _make_backup(database, "compact-target")
    try:
        linked.symlink_to(database)
    except OSError:
        pytest.skip("symlink creation is not permitted")

    with pytest.raises(ValueError, match="symlinks or reparse"):
        MemoryLifecycle.compact_sqlite(linked)


def test_restore_rejects_non_directory_destination_parent(tmp_path):
    backup = tmp_path / "backup.db"
    parent_file = tmp_path / "not-a-directory"
    _make_backup(backup, "trusted-snapshot")
    parent_file.write_text("not a directory", encoding="utf-8")

    with pytest.raises(ValueError, match="parent components must be directories"):
        MemoryLifecycle.restore(backup, parent_file / "destination.db")

    assert parent_file.read_text(encoding="utf-8") == "not a directory"


def test_restore_detects_backup_replacement_before_copy(tmp_path, monkeypatch):
    import sentinel.memory.lifecycle as lifecycle

    backup = tmp_path / "backup.db"
    replacement = tmp_path / "replacement.db"
    moved = tmp_path / "original.db"
    destination = tmp_path / "restored.db"
    _make_backup(backup, "original")
    _make_backup(replacement, "replacement")
    real_connect = lifecycle.sqlite3.connect
    replaced = False

    def replace_after_open(database, *args, **kwargs):
        nonlocal replaced
        connection = real_connect(database, *args, **kwargs)
        if not replaced and str(database).startswith(backup.as_uri()):
            connection.close()
            backup.rename(moved)
            replacement.rename(backup)
            replaced = True
            return real_connect(database, *args, **kwargs)
        return connection

    monkeypatch.setattr(lifecycle.sqlite3, "connect", replace_after_open)
    with pytest.raises(
        RuntimeError, match="Restore backup changed while opening SQLite"
    ):
        MemoryLifecycle.restore(backup, destination)

    assert replaced
    assert not destination.exists()

def test_restore_detects_staging_file_replacement_before_sqlite_open(
    tmp_path, monkeypatch
):
    import sentinel.memory.lifecycle as lifecycle

    backup = tmp_path / "backup.db"
    destination = tmp_path / "restored.db"
    _make_backup(backup, "trusted-backup")
    real_connect = lifecycle.sqlite3.connect
    replaced = False

    def replace_before_sqlite_open(database, *args, **kwargs):
        nonlocal replaced
        if (
            not replaced
            and isinstance(database, (str, Path))
            and str(database).endswith(".restore-tmp")
        ):
            staged = Path(database)
            replacement = staged.with_name("replacement.db")
            _make_backup(replacement, "attacker-backup")
            replacement.replace(staged)
            replaced = True
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(
        lifecycle.sqlite3, "connect", replace_before_sqlite_open
    )
    with pytest.raises(
        RuntimeError,
        match="Restore staging file changed after SQLite open",
    ):
        MemoryLifecycle.restore(backup, destination)

    assert replaced
    assert not destination.exists()

def test_restore_rejects_destination_parent_replacement_before_publish(
    tmp_path, monkeypatch
):
    import sentinel.memory.lifecycle as lifecycle

    backup = tmp_path / "backup.db"
    parent = tmp_path / "destination-parent"
    moved_parent = tmp_path / "moved-parent"
    parent.mkdir()
    _make_backup(backup, "parent-swap")
    real_lock = lifecycle._restore_publication_lock

    def replace_parent_before_publish(target: Path):
        parent.rename(moved_parent)
        parent.mkdir()
        return real_lock(target)

    monkeypatch.setattr(
        lifecycle, "_restore_publication_lock", replace_parent_before_publish
    )
    destination = parent / "restored.db"

    with pytest.raises(
        RuntimeError, match="Restore destination parent changed before publication"
    ):
        MemoryLifecycle.restore(backup, destination)

    assert not destination.exists()
    assert list(parent.iterdir()) == []
    assert list(moved_parent.glob("*.restore-tmp")) == []
    for staging in moved_parent.glob(".*.restore-staging"):
        for child in staging.iterdir():
            child.unlink()
        staging.rmdir()
    moved_parent.rmdir()

def test_restore_uses_private_staging_directory(tmp_path, monkeypatch):
    backup = tmp_path / "backup.db"
    destination = tmp_path / "destination.db"
    _make_backup(backup, "private-stage")

    real_mkdtemp = __import__("tempfile").mkdtemp
    created = []

    def record_staging_directory(*args, **kwargs):
        path = Path(real_mkdtemp(*args, **kwargs))
        created.append(path)
        return str(path)

    monkeypatch.setattr(
        "sentinel.memory.lifecycle.tempfile.mkdtemp", record_staging_directory
    )

    MemoryLifecycle.restore(backup, destination)

    assert len(created) == 1
    assert not created[0].exists()
    assert destination.exists()


def test_failed_restore_cleans_temporary_file_and_preserves_destination(
    tmp_path, monkeypatch
):
    backup = tmp_path / "backup.db"
    destination = tmp_path / "destination.db"
    _make_backup(backup, "valid-snapshot")
    destination.write_bytes(b"preserve-existing-destination")

    real_connect = sqlite3.connect
    calls = 0

    def fail_when_opening_restore_destination(database, *args, **kwargs):
        nonlocal calls
        calls += 1
        # Calls: source validation, source copy, then temporary destination.
        if calls == 3:
            raise OSError("simulated destination-open failure")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(
        "sentinel.memory.lifecycle.sqlite3.connect",
        fail_when_opening_restore_destination,
    )

    with pytest.raises(OSError, match="simulated destination-open failure"):
        MemoryLifecycle.restore(backup, destination)

    assert destination.read_bytes() == b"preserve-existing-destination"
    assert list(tmp_path.glob(".destination.db.*.restore-tmp")) == []

@pytest.mark.skipif(os.name != "nt", reason="Windows replacement retry behavior")
def test_restore_retries_transient_windows_replace_failures(tmp_path, monkeypatch):
    backup = tmp_path / "retry-backup.db"
    destination = tmp_path / "retry-destination.db"
    _make_backup(backup, "retry-snapshot")

    import sentinel.memory.lifecycle as lifecycle

    real_rename = lifecycle.os.rename
    calls = 0

    def fail_transiently_then_rename(source, target):
        nonlocal calls
        calls += 1
        if calls <= 3:
            error = PermissionError("simulated transient Windows access denial")
            error.winerror = 5
            raise error
        return real_rename(source, target)

    monkeypatch.setattr(lifecycle.os, "rename", fail_transiently_then_rename)
    monkeypatch.setattr("sentinel.memory.lifecycle.time.sleep", lambda _: None)

    result = MemoryLifecycle.restore(backup, destination)

    assert result == destination.resolve()
    assert calls == 4

    check = sqlite3.connect(destination)
    try:
        assert check.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert check.execute(
            "SELECT value FROM storage WHERE key = ?",
            ("restore-marker",),
        ).fetchone() == ("retry-snapshot",)
    finally:
        check.close()

    assert list(tmp_path.glob(".retry-destination.db.*.restore-staging")) == []


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_restore_rejects_symlink_backup(tmp_path):
    backup = tmp_path / "real-backup.db"
    link = tmp_path / "linked-backup.db"
    destination = tmp_path / "destination.db"
    _make_backup(backup, "trusted-snapshot")
    try:
        link.symlink_to(backup)
    except OSError:
        pytest.skip("symlink creation is not permitted")

    with pytest.raises(ValueError, match="symlinks or reparse"):
        MemoryLifecycle.restore(link, destination)

    assert not destination.exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_restore_rejects_symlink_destination_parent(tmp_path):
    backup = tmp_path / "backup.db"
    real_parent = tmp_path / "real-parent"
    linked_parent = tmp_path / "linked-parent"
    real_parent.mkdir()
    _make_backup(backup, "trusted-snapshot")
    try:
        linked_parent.symlink_to(real_parent, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is not permitted")

    with pytest.raises(ValueError, match="symlinks or reparse"):
        MemoryLifecycle.restore(backup, linked_parent / "destination.db")

    assert list(real_parent.iterdir()) == []
