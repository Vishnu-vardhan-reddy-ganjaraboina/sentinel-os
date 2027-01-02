"""Report SQLite runtime capabilities relevant to secure VFS integration.

This is a diagnostic probe only. It does not load a native extension, register a
VFS, or prove that a future VFS safely handles database and sidecar files.
"""

from __future__ import annotations

import json
import platform
import sqlite3
from collections.abc import Callable
from typing import Any


def _probe_extension_loading(
    connect: Callable[..., sqlite3.Connection] = sqlite3.connect,
) -> tuple[bool, str | None]:
    """Check whether this Python SQLite connection can enable extension loading."""
    connection: sqlite3.Connection | None = None
    enabled = False
    try:
        connection = connect(":memory:")
        connection.enable_load_extension(True)
        enabled = True
        return True, None
    except (AttributeError, sqlite3.Error, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if connection is not None:
            if enabled:
                try:
                    connection.enable_load_extension(False)
                except (AttributeError, sqlite3.Error, OSError):
                    pass
            connection.close()


def collect_runtime_report() -> dict[str, Any]:
    """Collect SQLite build metadata and extension-loading API availability."""
    connection = sqlite3.connect(":memory:")
    try:
        compile_options = sorted(
            str(row[0]) for row in connection.execute("PRAGMA compile_options")
        )
    finally:
        connection.close()

    extension_loading, extension_loading_error = _probe_extension_loading()
    return {
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "sqlite_runtime_version": sqlite3.sqlite_version,
        "sqlite_runtime_version_info": list(sqlite3.sqlite_version_info),
        "sqlite_threadsafety": sqlite3.threadsafety,
        "sqlite_compile_options": compile_options,
        "extension_loading_api_available": extension_loading,
        "extension_loading_error": extension_loading_error,
        "secure_vfs_registered": False,
        "secure_vfs_verified": False,
        "limitations": [
            "This probe does not load or register a VFS.",
            "Extension-loading API availability does not prove that a native "
            "extension can be loaded or that Python uses the intended VFS.",
            "A native VFS must separately validate main database and sidecar "
            "file operations under adversarial path replacement.",
        ],
    }


def main() -> int:
    print(json.dumps(collect_runtime_report(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
