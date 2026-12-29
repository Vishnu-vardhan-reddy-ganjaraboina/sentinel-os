from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path

import pytest

from sentinel.plugins.state_store import SQLitePluginStateStore


def test_rejects_final_component_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    target.touch()
    link = tmp_path / "plugins.sqlite3"
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("Creating symlinks requires platform support or privileges")

    with pytest.raises(RuntimeError, match="regular non-link file"):
        SQLitePluginStateStore(link)


def test_rejects_symlinked_database_parent(tmp_path: Path) -> None:
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    try:
        linked_parent.symlink_to(real_parent, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip(
            "Creating directory symlinks requires platform support or privileges"
        )

    database = linked_parent / "plugins.sqlite3"
    with pytest.raises(
        RuntimeError,
        match="database parent path contains a symlink or reparse point",
    ):
        SQLitePluginStateStore(database)

    assert not (real_parent / "plugins.sqlite3").exists()


def test_rejects_directory_as_database_path(tmp_path: Path) -> None:
    database = tmp_path / "plugins.sqlite3"
    database.mkdir()

    with pytest.raises(RuntimeError, match="regular non-link file"):
        SQLitePluginStateStore(database)


def test_connect_detects_database_path_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "plugins.sqlite3"
    store = SQLitePluginStateStore(database)
    replacement = tmp_path / "replacement.sqlite3"
    replacement.touch()
    real_connect = sqlite3.connect
    replaced = False

    def replace_before_connect(*args, **kwargs):
        nonlocal replaced
        if not replaced:
            replaced = True
            os.replace(replacement, database)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", replace_before_connect)

    with pytest.raises(RuntimeError, match="path changed while connecting"):
        store._connect()


def test_registry_primary_key_scopes_records_by_version(tmp_path: Path) -> None:
    store = SQLitePluginStateStore(tmp_path / "plugins.sqlite3")
    connection = store._connect()
    try:
        for version in ("1.0.0", "2.0.0"):
            connection.execute(
                "INSERT INTO plugin_registry "
                "(plugin_id, version, owner_id, manifest_json, state, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "multi-version-plugin",
                    version,
                    "owner-1",
                    "{}",
                    "registered",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
        connection.commit()
    finally:
        connection.close()

    assert {
        (record.plugin_id, record.version)
        for record in store.records()
    } == {
        ("multi-version-plugin", "1.0.0"),
        ("multi-version-plugin", "2.0.0"),
    }


def test_migrates_legacy_single_version_registry_atomically(tmp_path: Path) -> None:
    database = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "CREATE TABLE plugin_registry ("
            "plugin_id TEXT PRIMARY KEY, version TEXT NOT NULL, "
            "owner_id TEXT NOT NULL, manifest_json TEXT NOT NULL, "
            "state TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO plugin_registry VALUES (?, ?, ?, ?, ?, ?)",
            (
                "legacy-plugin",
                "1.2.3",
                "owner-legacy",
                "{}",
                "registered",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    store = SQLitePluginStateStore(database)
    assert [
        (record.plugin_id, record.version, record.owner_id)
        for record in store.records()
    ] == [("legacy-plugin", "1.2.3", "owner-legacy")]

    connection = store._connect()
    try:
        primary_key = [
            str(row[1])
            for row in sorted(
                connection.execute("PRAGMA table_info(plugin_registry)").fetchall(),
                key=lambda row: int(row[5]),
            )
            if int(row[5]) > 0
        ]
    finally:
        connection.close()
    assert primary_key == ["plugin_id", "version"]


def test_unregister_rejects_active_plugin_state(tmp_path: Path) -> None:
    store = SQLitePluginStateStore(tmp_path / "plugins.sqlite3")
    connection = store._connect()
    try:
        connection.execute(
            "INSERT INTO plugin_registry "
            "(plugin_id, version, owner_id, manifest_json, state, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "active-plugin",
                "1.0.0",
                "owner-1",
                "{}",
                "enabled",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="must be unloaded"):
        store.unregister("active-plugin", "1.0.0")
    assert any(
        record.plugin_id == "active-plugin" and record.state == "enabled"
        for record in store.records()
    )


def test_unregister_rejects_transitioning_plugin_state(tmp_path: Path) -> None:
    store = SQLitePluginStateStore(tmp_path / "plugins.sqlite3")
    connection = store._connect()
    try:
        connection.execute(
            "INSERT INTO plugin_registry "
            "(plugin_id, version, owner_id, manifest_json, state, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "transitioning-plugin",
                "1.0.0",
                "owner-1",
                "{}",
                "transitioning_unload",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="must be unloaded"):
        store.unregister("transitioning-plugin", "1.0.0")


def test_concurrent_plugin_transitions_allow_only_one_winner(
    tmp_path: Path,
) -> None:
    store = SQLitePluginStateStore(tmp_path / "plugins.sqlite3")
    connection = store._connect()
    try:
        connection.execute(
            "INSERT INTO plugin_registry "
            "(plugin_id, version, owner_id, manifest_json, state, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "concurrent-plugin",
                "1.0.0",
                "owner-1",
                "{}",
                "registered",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    barrier = Barrier(2)

    def claim_transition() -> bool:
        barrier.wait()
        try:
            store.begin_transition("concurrent-plugin", "1.0.0", "load")
        except RuntimeError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: claim_transition(), range(2)))

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 1
    records = store.records()
    assert len(records) == 1
    assert records[0].state == "transitioning_load"
