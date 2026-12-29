from __future__ import annotations

import os
import sqlite3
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
