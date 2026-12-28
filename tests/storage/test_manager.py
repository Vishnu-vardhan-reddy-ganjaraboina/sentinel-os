from pathlib import Path

from sentinel.storage.backends.sqlite import SQLiteBackend
from sentinel.storage.manager import StorageManager


def test_storage_manager(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "test.db")

    manager = StorageManager(backend)

    manager.connect()

    manager.save("name", "Sentinel")

    assert manager.exists("name")
    assert manager.load("name") == "Sentinel"

    manager.delete("name")

    assert not manager.exists("name")

    manager.disconnect()
def test_storage_manager_lists_keys(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "keys.db")
    manager = StorageManager(backend)

    manager.connect()
    try:
        manager.save("first", 1)
        manager.save("second", 2)

        assert manager.keys() == ["first", "second"]
    finally:
        manager.disconnect()


def test_storage_manager_atomic_commit(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "commit.db")
    manager = StorageManager(backend)

    manager.connect()
    try:
        with manager.atomic():
            manager.save("first", 1)
            manager.save("second", 2)

        assert manager.load("first") == 1
        assert manager.load("second") == 2
    finally:
        manager.disconnect()


def test_storage_manager_atomic_rollback(tmp_path: Path) -> None:
    backend = SQLiteBackend(tmp_path / "rollback.db")
    manager = StorageManager(backend)

    manager.connect()
    try:
        manager.save("stable", "before")

        try:
            with manager.atomic():
                manager.delete("stable")
                manager.save("temporary", "value")
                raise RuntimeError("simulated failure")
        except RuntimeError as exc:
            assert str(exc) == "simulated failure"

        assert manager.load("stable") == "before"
        assert not manager.exists("temporary")
    finally:
        manager.disconnect()