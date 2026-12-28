
"""Fail-closed validation for supported operating-system credential vaults."""

from __future__ import annotations

import math
import sys
from typing import Any


def _backend_type_for_platform(platform: str) -> type[Any]:
    """Return the explicitly approved keyring backend for a platform."""
    try:
        if platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring

            return WinVaultKeyring
        if platform == "darwin":
            from keyring.backends.macOS import Keyring as MacOSKeyring

            return MacOSKeyring
        if platform.startswith("linux"):
            from keyring.backends.SecretService import Keyring as SecretServiceKeyring

            return SecretServiceKeyring
    except (ImportError, AttributeError) as exc:
        raise RuntimeError(
            "No supported operating-system keyring backend is available."
        ) from exc

    raise RuntimeError(
        f"No approved operating-system keyring backend is configured for {platform!r}."
    )


def require_supported_os_keyring_backend(
    backend: Any, *, platform: str | None = None
) -> None:
    """Reject fallback, plaintext, unknown, or unavailable keyring backends."""
    selected_platform = sys.platform if platform is None else platform
    expected_type = _backend_type_for_platform(selected_platform)

    if type(backend) is not expected_type:
        raise RuntimeError(
            "The active keyring backend is not an approved OS credential vault."
        )

    try:
        priority = backend.priority
    except Exception as exc:
        raise RuntimeError("No usable operating-system keyring is active.") from exc

    try:
        valid_priority = (
            not isinstance(priority, bool)
            and isinstance(priority, (int, float))
            and math.isfinite(priority)
            and priority > 0
        )
    except (OverflowError, TypeError, ValueError):
        valid_priority = False

    if not valid_priority:
        raise RuntimeError("No usable operating-system keyring is active.")
