from __future__ import annotations

import importlib.util
import multiprocessing
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "provision_memory_key.py"
    spec = importlib.util.spec_from_file_location("provision_memory_key", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_provision_memory_key_stores_secret_without_printing_it(
    monkeypatch, capsys
) -> None:
    stored: dict[tuple[str, str], str] = {}
    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=1),
        get_password=lambda service, username: stored.get((service, username)),
        set_password=lambda service, username, password: stored.__setitem__(
            (service, username), password
        ),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setattr(sys, "argv", ["provision_memory_key.py"])

    result = _load_script().main()

    output = capsys.readouterr().out
    assert result == 0
    assert stored[("sentinel-os-memory-v1", "default")]
    assert stored[("sentinel-os-memory-v1", "default")] not in output
    assert "provisioned and verified" in output


def test_provision_memory_key_refuses_to_overwrite_existing_key(
    monkeypatch, capsys
) -> None:
    existing = "existing-test-key"
    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=1),
        get_password=lambda service, username: existing,
        set_password=lambda *args: (_ for _ in ()).throw(AssertionError("overwrite")),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setattr(sys, "argv", ["provision_memory_key.py"])

    result = _load_script().main()

    assert result == 1
    assert "Refusing to overwrite" in capsys.readouterr().err


def test_provision_memory_key_rejects_unavailable_keyring(monkeypatch, capsys) -> None:
    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=0),
        get_password=lambda service, username: None,
        set_password=lambda *args: None,
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setattr(sys, "argv", ["provision_memory_key.py"])

    result = _load_script().main()

    assert result == 1
    assert "No usable operating-system keyring" in capsys.readouterr().err

def test_invalid_encryption_key_does_not_create_database(
    tmp_path: Path,
) -> None:
    from sentinel.memory.service import MemoryService

    database = tmp_path / "invalid-key" / "memory.sqlite3"

    with pytest.raises(ValueError, match="valid URL-safe Fernet key"):
        MemoryService.with_encrypted_sqlite(database, "invalid-key")

    assert not database.exists()
    assert not database.parent.exists()


def test_keyring_missing_key_does_not_create_database(
    monkeypatch, tmp_path: Path
) -> None:
    from sentinel.memory.service import MemoryService

    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_keyring=lambda: SimpleNamespace(priority=1),
            get_password=lambda service, username: None,
        ),
    )
    database = tmp_path / "missing-key" / "memory.sqlite3"

    with pytest.raises(RuntimeError, match="not provisioned"):
        MemoryService.with_keyring_encrypted_sqlite(database)

    assert not database.exists()
    assert not database.parent.exists()


def test_keyring_unavailable_fails_closed(
    monkeypatch, tmp_path: Path
) -> None:
    from sentinel.memory.service import MemoryService

    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_keyring=lambda: SimpleNamespace(priority=0),
            get_password=lambda service, username: None,
        ),
    )
    database = tmp_path / "unavailable" / "memory.sqlite3"

    with pytest.raises(RuntimeError, match="No usable operating-system keyring"):
        MemoryService.with_keyring_encrypted_sqlite(database)

    assert not database.exists()
    assert not database.parent.exists()


def test_keyring_retrieval_exception_fails_closed(
    monkeypatch, tmp_path: Path
) -> None:
    from sentinel.memory.service import MemoryService

    def fail_get_password(service, username):
        raise RuntimeError("test keyring failure")

    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_keyring=lambda: SimpleNamespace(priority=1),
            get_password=fail_get_password,
        ),
    )
    database = tmp_path / "retrieval-failure" / "memory.sqlite3"

    with pytest.raises(RuntimeError, match="could not return the memory key"):
        MemoryService.with_keyring_encrypted_sqlite(database)

    assert not database.exists()
    assert not database.parent.exists()


def test_keyring_invalid_key_does_not_create_database(
    monkeypatch, tmp_path: Path
) -> None:
    from sentinel.memory.service import MemoryService

    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_keyring=lambda: SimpleNamespace(priority=1),
            get_password=lambda service, username: "invalid-key",
        ),
    )
    database = tmp_path / "invalid-key" / "memory.sqlite3"

    with pytest.raises(ValueError, match="valid URL-safe Fernet key"):
        MemoryService.with_keyring_encrypted_sqlite(database)

    assert not database.exists()
    assert not database.parent.exists()



def _cross_process_lock_worker(
    lock_path: str,
    barrier,
    active,
    maximum,
) -> None:
    module = _load_script()
    barrier.wait(timeout=15)

    with module._exclusive_file_lock(Path(lock_path)):
        with active.get_lock():
            active.value += 1
            maximum.value = max(maximum.value, active.value)

        time.sleep(0.15)

        with active.get_lock():
            active.value -= 1


def test_provisioning_file_lock_serializes_separate_processes(
    tmp_path: Path,
) -> None:
    context = multiprocessing.get_context("spawn")
    worker_count = 4

    barrier = context.Barrier(worker_count)
    active = context.Value("i", 0)
    maximum = context.Value("i", 0)
    lock_path = str(tmp_path / "locks" / "provisioning.lock")

    processes = [
        context.Process(
            target=_cross_process_lock_worker,
            args=(lock_path, barrier, active, maximum),
        )
        for _ in range(worker_count)
    ]

    try:
        for process in processes:
            process.start()

        for process in processes:
            process.join(timeout=30)

        stuck = [process for process in processes if process.is_alive()]
        for process in stuck:
            process.terminate()
            process.join(timeout=5)

        assert not stuck, "A lock worker did not finish."
        assert [process.exitcode for process in processes] == [0] * worker_count
        assert maximum.value == 1
        assert active.value == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)


def _concurrent_provisioning_worker(
    home: str,
    shared_store_path: str,
    barrier,
    result_path: str,
) -> None:
    import os

    module = _load_script()

    # Give both spawned processes the same isolated lock directory.
    os.environ["HOME"] = home
    os.environ["USERPROFILE"] = home

    # Replace only the backend validator in this isolated child process.
    module.os_keyring.require_supported_os_keyring_backend = (
        lambda backend: None
    )

    backend = SimpleNamespace(priority=1)

    def get_password(service: str, username: str) -> str | None:
        with sqlite3.connect(shared_store_path, timeout=15) as connection:
            row = connection.execute(
                "SELECT password FROM keyring WHERE service=? AND username=?",
                (service, username),
            ).fetchone()
        return None if row is None else str(row[0])

    def set_password(service: str, username: str, password: str) -> None:
        with sqlite3.connect(shared_store_path, timeout=15) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO keyring (service, username, password) "
                "VALUES (?, ?, ?)",
                (service, username, password),
            )

    fake_keyring = SimpleNamespace(
        get_keyring=lambda: backend,
        get_password=get_password,
        set_password=set_password,
    )
    sys.modules["keyring"] = fake_keyring
    sys.argv = ["provision_memory_key.py"]

    barrier.wait(timeout=20)
    result = module.main()
    Path(result_path).write_text(str(result), encoding="ascii")


def test_concurrent_provisioning_creates_only_one_key(
    tmp_path: Path,
) -> None:
    context = multiprocessing.get_context("spawn")

    shared_store_path = tmp_path / "fake-keyring.sqlite3"
    with sqlite3.connect(shared_store_path) as connection:
        connection.execute(
            "CREATE TABLE keyring (service TEXT, username TEXT, password TEXT, "
            "PRIMARY KEY(service, username))"
        )

    barrier = context.Barrier(2)
    result_paths = [tmp_path / f"result-{index}.txt" for index in range(2)]
    processes = [
        context.Process(
            target=_concurrent_provisioning_worker,
            args=(str(tmp_path), str(shared_store_path), barrier, str(result_path)),
        )
        for result_path in result_paths
    ]

    try:
        for process in processes:
            process.start()

        for process in processes:
            process.join(timeout=40)

        stuck = [process for process in processes if process.is_alive()]
        for process in stuck:
            process.terminate()
            process.join(timeout=5)

        assert not stuck, "Provisioning worker did not finish."
        assert [process.exitcode for process in processes] == [0, 0]
        outcomes = sorted(
            int(path.read_text(encoding="ascii")) for path in result_paths
        )
        assert outcomes == [0, 1]

        with sqlite3.connect(shared_store_path) as connection:
            stored_rows = connection.execute(
                "SELECT password FROM keyring"
            ).fetchall()
        assert len(stored_rows) == 1
        from cryptography.fernet import Fernet

        Fernet(str(stored_rows[0][0]).encode("ascii"))
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows mutex API test.")
def test_windows_mutex_handle_is_closed_when_release_fails(
    monkeypatch, tmp_path: Path
) -> None:
    import ctypes

    module = _load_script()
    close_calls: list[int] = []

    class FakeFunction:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    fake_kernel32 = SimpleNamespace(
        CreateMutexW=FakeFunction(lambda *args: 123),
        WaitForSingleObject=FakeFunction(lambda *args: 0),
        ReleaseMutex=FakeFunction(lambda *args: 0),
        CloseHandle=FakeFunction(
            lambda handle: close_calls.append(handle) or 1
        ),
    )

    monkeypatch.setattr(
        ctypes,
        "WinDLL",
        lambda *args, **kwargs: fake_kernel32,
    )

    with pytest.raises(OSError):
        with module._exclusive_file_lock(tmp_path / "provisioning.lock"):
            pass

    assert close_calls == [123]
