import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from sentinel.storage.backends.sqlite import SQLiteBackend
from sentinel.storage.exceptions import (
    StorageConnectionError,
    StorageKeyNotFoundError,
)


def test_save_load_delete(tmp_path: Path) -> None:
    db = tmp_path / "test.db"

    backend = SQLiteBackend(db)

    backend.save("username", "vishnu")

    assert backend.exists("username")
    assert backend.load("username") == "vishnu"

    backend.delete("username")

    assert not backend.exists("username")

    backend.disconnect()


def test_complex_value_round_trip(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    value = {
        "name": "Sentinel",
        "version": 1,
        "enabled": True,
        "items": [1, 2, 3],
    }

    backend.set("config", value)

    assert backend.get("config") == value

    backend.disconnect()


def test_update_existing_key(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    backend.set("counter", 1)
    backend.set("counter", 2)

    assert backend.get("counter") == 2

    backend.disconnect()


def test_missing_key(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    with pytest.raises(StorageKeyNotFoundError):
        backend.get("missing")

    backend.disconnect()


def test_empty_key_rejected(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    with pytest.raises(ValueError):
        backend.set("", "value")

    with pytest.raises(ValueError):
        backend.get("   ")

    backend.disconnect()


def test_non_string_key_rejected(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    with pytest.raises(TypeError):
        backend.set(123, "value")  # type: ignore[arg-type]

    backend.disconnect()


def test_disconnect_prevents_operations(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    backend.disconnect()

    with pytest.raises(StorageConnectionError):
        backend.get("anything")


def test_reconnect(tmp_path: Path) -> None:
    db = tmp_path / "test.db"

    backend = SQLiteBackend(db)

    backend.set("name", "Sentinel")
    backend.disconnect()

    backend.connect()

    assert backend.get("name") == "Sentinel"

    backend.disconnect()


def test_persistence_across_instances(tmp_path: Path) -> None:
    db = tmp_path / "test.db"

    first = SQLiteBackend(db)
    first.set("name", "Sentinel")
    first.disconnect()

    second = SQLiteBackend(db)

    assert second.get("name") == "Sentinel"

    second.disconnect()


def test_keys(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    backend.set("b", 2)
    backend.set("a", 1)

    assert backend.keys() == ["a", "b"]

    backend.disconnect()


def test_clear(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    backend.set("a", 1)
    backend.set("b", 2)

    backend.clear()

    assert backend.keys() == []

    backend.disconnect()


def test_connect_closes_connection_when_initialization_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    from unittest.mock import Mock

    connection = Mock()
    connection.execute.side_effect = sqlite3.OperationalError(
        "simulated initialization failure"
    )

    monkeypatch.setattr(
        "sentinel.storage.backends.sqlite.sqlite3.connect",
        lambda *args, **kwargs: connection,
    )

    with pytest.raises(
        StorageConnectionError,
        match="simulated initialization failure",
    ):
        SQLiteBackend(tmp_path / "failure.db")

    connection.close.assert_called_once()


def test_set_preserves_write_error_when_rollback_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    from unittest.mock import Mock

    from sentinel.storage.exceptions import StorageWriteError

    backend = SQLiteBackend(tmp_path / "rollback_failure.db")
    backend.disconnect()
    connection = Mock()
    connection.execute.side_effect = sqlite3.OperationalError(
        "simulated write failure"
    )
    connection.rollback.side_effect = sqlite3.OperationalError(
        "simulated rollback failure"
    )

    monkeypatch.setattr(backend, "_connection", connection)

    with pytest.raises(
        StorageWriteError,
        match="simulated write failure",
    ) as exc_info:
        backend.set("key", "value")

    notes = getattr(exc_info.value, "__notes__", [])
    assert any("simulated rollback failure" in note for note in notes)

    backend.disconnect()


def test_set_preserves_commit_error_when_rollback_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    from unittest.mock import Mock

    from sentinel.storage.exceptions import StorageWriteError

    backend = SQLiteBackend(tmp_path / "commit_failure.db")
    backend.disconnect()
    connection = Mock()
    connection.commit.side_effect = sqlite3.OperationalError(
        "simulated commit failure"
    )
    monkeypatch.setattr(backend, "_connection", connection)

    with pytest.raises(
        StorageWriteError,
        match="simulated commit failure",
    ) as exc_info:
        backend.set("key", "value")

    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    connection.rollback.assert_called_once()
    backend.disconnect()


def test_set_preserves_commit_and_rollback_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    from unittest.mock import Mock

    from sentinel.storage.exceptions import StorageWriteError

    backend = SQLiteBackend(tmp_path / "commit_rollback_failure.db")
    backend.disconnect()

    connection = Mock()
    connection.commit.side_effect = sqlite3.OperationalError(
        "simulated commit failure"
    )
    connection.rollback.side_effect = sqlite3.OperationalError(
        "simulated rollback failure"
    )
    monkeypatch.setattr(backend, "_connection", connection)

    with pytest.raises(
        StorageWriteError,
        match="simulated commit failure",
    ) as exc_info:
        backend.set("key", "value")

    assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
    notes = getattr(exc_info.value, "__notes__", [])
    assert any("simulated rollback failure" in note for note in notes)
    connection.rollback.assert_called_once()
    backend.disconnect()


def test_connection_remains_usable_after_write_failure(
    tmp_path: Path,
) -> None:
    from sentinel.storage.exceptions import StorageWriteError

    backend = SQLiteBackend(tmp_path / "write_recovery.db")
    connection = backend._ensure_connected()

    connection.execute(
        """
        CREATE TRIGGER reject_blocked_key
        BEFORE INSERT ON storage
        WHEN NEW.key = 'blocked'
        BEGIN
            SELECT RAISE(ABORT, 'simulated write rejection');
        END;
        """
    )

    with pytest.raises(
        StorageWriteError,
        match="simulated write rejection",
    ):
        backend.set("blocked", "value")

    connection.execute("DROP TRIGGER reject_blocked_key")

    backend.set("recovered", "success")

    assert backend.get("recovered") == "success"
    assert backend.exists("recovered")

    backend.disconnect()

def test_delete_missing_key_raises(
    tmp_path: Path,
) -> None:
    backend = SQLiteBackend(tmp_path / "missing_delete.db")

    with pytest.raises(StorageKeyNotFoundError):
        backend.delete("missing")

    backend.disconnect()


def test_len_returns_number_of_stored_values(
    tmp_path: Path,
) -> None:
    backend = SQLiteBackend(tmp_path / "length.db")

    assert len(backend) == 0

    backend.set("first", 1)
    backend.set("second", 2)

    assert len(backend) == 2

    backend.delete("first")

    assert len(backend) == 1

    backend.disconnect()


def test_new_database_file_is_precreated_with_stable_identity(tmp_path: Path) -> None:
    database = tmp_path / "new-database.sqlite3"
    backend = SQLiteBackend(database)
    try:
        assert database.is_file()
        assert backend.maintenance_identity().startswith(str(database.resolve()))
    finally:
        backend.close()


def test_connect_closes_connection_when_database_identity_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    real_connect = sqlite3.connect
    opened_connections: list[sqlite3.Connection] = []

    def tracked_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        opened_connections.append(connection)
        return connection

    monkeypatch.setattr(
        "sentinel.storage.backends.sqlite.sqlite3.connect",
        tracked_connect,
    )
    monkeypatch.setattr(
        SQLiteBackend,
        "_precreate_database_file",
        lambda self: (1, 1),
    )
    monkeypatch.setattr(
        SQLiteBackend,
        "_filesystem_identity",
        lambda self: (1, 2),
    )

    with pytest.raises(
        StorageConnectionError,
        match="path changed while connecting",
    ):
        SQLiteBackend(tmp_path / "identity-change.sqlite3")

    assert len(opened_connections) == 1

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened_connections[0].execute("SELECT 1")



def test_validated_path_identity_rejects_symlink_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = SQLiteBackend.__new__(SQLiteBackend)
    backend._database = tmp_path / "linked.sqlite3"

    fake_stat = SimpleNamespace(
        st_mode=stat.S_IFLNK | 0o777,
        st_dev=1,
        st_ino=2,
        st_file_attributes=0,
    )
    monkeypatch.setattr(Path, "lstat", lambda self: fake_stat)

    with pytest.raises(StorageConnectionError, match="symlink or reparse point"):
        backend._validated_path_identity()


def test_validated_path_identity_rejects_windows_reparse_point(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = SQLiteBackend.__new__(SQLiteBackend)
    backend._database = tmp_path / "reparse.sqlite3"

    fake_stat = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o600,
        st_dev=1,
        st_ino=2,
        st_file_attributes=0x0400,
    )
    monkeypatch.setattr(Path, "lstat", lambda self: fake_stat)

    with pytest.raises(StorageConnectionError, match="symlink or reparse point"):
        backend._validated_path_identity()


def test_precreate_rejects_path_descriptor_identity_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = SQLiteBackend.__new__(SQLiteBackend)
    backend._database = tmp_path / "identity-mismatch.sqlite3"

    monkeypatch.setattr(
        backend,
        "_validated_path_identity",
        lambda: (999, 999),
    )

    with pytest.raises(StorageConnectionError, match="path changed while opening"):
        backend._precreate_database_file()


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

    database = linked_parent / "sentinel.sqlite3"
    with pytest.raises(
        StorageConnectionError,
        match="database parent path contains a symlink or reparse point",
    ):
        SQLiteBackend(database)

    assert not (real_parent / "sentinel.sqlite3").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junction integration test")
def test_rejects_windows_junction_database_parent(tmp_path: Path) -> None:
    target = tmp_path / "real-parent"
    target.mkdir()
    junction = tmp_path / "junction-parent"

    result = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(
            "Windows junction creation is unavailable: " + result.stderr.strip()
        )

    junction_stat = junction.lstat()
    assert getattr(junction_stat, "st_file_attributes", 0) & 0x0400

    with pytest.raises(
        StorageConnectionError,
        match="database parent path contains a symlink or reparse point",
    ):
        SQLiteBackend(junction / "sentinel.sqlite3")

    assert not (target / "sentinel.sqlite3").exists()


def test_database_path_preserves_final_component_before_validation(
    tmp_path: Path,
) -> None:
    requested = tmp_path / "final-component.sqlite3"

    backend = SQLiteBackend(requested)
    try:
        assert backend._database.name == requested.name
        assert backend._database.parent == requested.parent.resolve()
    finally:
        backend.disconnect()
