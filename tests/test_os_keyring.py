from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from sentinel.security import os_keyring
from sentinel.security.os_keyring import (
    require_supported_os_keyring_backend as validate_backend,
)


@pytest.mark.parametrize(
    ("platform", "module_name", "class_name"),
    [
        ("win32", "keyring.backends.Windows", "WinVaultKeyring"),
        ("darwin", "keyring.backends.macOS", "Keyring"),
        ("linux", "keyring.backends.SecretService", "Keyring"),
    ],
)
def test_platform_maps_to_its_approved_backend(
    platform: str,
    module_name: str,
    class_name: str,
) -> None:
    module = importlib.import_module(module_name)
    expected_type = getattr(module, class_name)

    assert os_keyring._backend_type_for_platform(platform) is expected_type


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_approved_backend_type_is_accepted(
    platform: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ApprovedBackend:
        priority = 1

    monkeypatch.setattr(
        os_keyring,
        "_backend_type_for_platform",
        lambda selected_platform: ApprovedBackend,
    )

    validate_backend(ApprovedBackend(), platform=platform)


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_unknown_positive_priority_backend_is_rejected(platform: str) -> None:
    with pytest.raises(RuntimeError, match="not an approved OS credential vault"):
        validate_backend(SimpleNamespace(priority=100), platform=platform)


@pytest.mark.parametrize(
    "priority",
    [
        0,
        -1,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
)
def test_invalid_backend_priority_is_rejected(
    priority: int | float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ApprovedBackend:
        pass

    backend = ApprovedBackend()
    backend.priority = priority

    monkeypatch.setattr(
        os_keyring,
        "_backend_type_for_platform",
        lambda selected_platform: ApprovedBackend,
    )

    with pytest.raises(RuntimeError, match="No usable operating-system keyring"):
        validate_backend(backend, platform="win32")


def test_unsupported_platform_is_rejected() -> None:
    with pytest.raises(RuntimeError, match="No approved operating-system"):
        validate_backend(SimpleNamespace(priority=100), platform="freebsd")


def test_memory_service_rejects_unapproved_backend_before_opening_database(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import keyring

    from sentinel.memory.service import MemoryService

    database = tmp_path / "memory.sqlite3"
    monkeypatch.setattr(
        keyring,
        "get_keyring",
        lambda: SimpleNamespace(priority=100),
    )

    with pytest.raises(
        RuntimeError,
        match="not an approved OS credential vault",
    ):
        MemoryService.with_keyring_encrypted_sqlite(database)

    assert not database.exists()
