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
        assert first.result(timeout=30) == destination.resolve()
        assert second.result(timeout=30) == destination.resolve()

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

    assert list(tmp_path.glob(".destination.db.*.restore-tmp")) == []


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

    real_replace = Path.replace
    calls = 0

    def fail_transiently_then_replace(self, target):
        nonlocal calls
        calls += 1
        if calls <= 3:
            error = PermissionError("simulated transient Windows access denial")
            error.winerror = 5
            raise error
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_transiently_then_replace)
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

    assert list(tmp_path.glob(".retry-destination.db.*.restore-tmp")) == []
