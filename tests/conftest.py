"""Shared test-only credential fixtures; never used by application code."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from sentinel.security import os_keyring


@pytest.fixture(autouse=True)
def fake_memory_keyring(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Provide a deterministic fake OS backend for isolated application tests."""
    # This module verifies the real platform-to-backend mapping.
    if request.node.path.name == "test_os_keyring.py":
        return

    key = Fernet.generate_key().decode("ascii")
    backend = SimpleNamespace(priority=1)

    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_password=lambda service, username: key,
            get_keyring=lambda: backend,
            set_password=lambda service, username, value: None,
        ),
    )

    # Keep the production validator active. Only substitute the expected
    # backend type so tests do not depend on the host's actual credential vault.
    monkeypatch.setattr(
        os_keyring,
        "_backend_type_for_platform",
        lambda selected_platform: SimpleNamespace,
    )
