"""Tests for the APSW VFS routing prototype."""

from __future__ import annotations

import apsw

from scripts.probe_apsw_vfs import exercise_vfs


def test_apsw_vfs_registration_routes_database_and_wal_operations() -> None:
    report = exercise_vfs()

    assert report["apsw_version"] == apsw.apswversion()
    assert report["sqlite_version"] == apsw.sqlitelibversion()
    assert report["registered_vfs"] is True
    assert isinstance(report["connection_open_vfs"], str)
    assert report["connection_open_vfs"]
    assert report["xopen_calls"] >= 1
    assert report["wal_file_opened_through_vfs"] is True
    assert report["wal_checkpoint_exercised"] is True
    assert report["secure_path_protection"] is False
    assert any(
        "probe.sqlite3" in filename
        for filename in report["opened_file_names"]
    )
