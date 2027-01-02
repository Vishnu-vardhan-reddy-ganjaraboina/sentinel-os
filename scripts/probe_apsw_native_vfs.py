"""Prove native loadable-VFS registration in APSW's SQLite runtime.

The shared library is diagnostic-only: its VFS delegates all file operations
to SQLite's default VFS. This script must never be used as a security control.
"""
from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

import apsw

VFS_NAME = "sentinel_handle_v1_probe"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("extension", type=Path)
    args = parser.parse_args()
    extension = args.extension.resolve(strict=True)

    with tempfile.TemporaryDirectory(prefix="sentinel-native-vfs-") as folder:
        bootstrap_path = Path(folder) / "bootstrap.sqlite3"
        bootstrap = apsw.Connection(str(bootstrap_path))
        connection: apsw.Connection | None = None
        try:
            # Keep this connection alive while the registered VFS is in use.
            # SQLite may unload an extension when its loading connection closes;
            # unloading would leave the process-global VFS callbacks dangling.
            previous = bootstrap.config(
                apsw.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, -1
            )
            bootstrap.config(
                apsw.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, 1
            )
            try:
                bootstrap.load_extension(
                    str(extension),
                    entrypoint="sqlite3_sentinelvfs_init",
                )
            finally:
                bootstrap.config(
                    apsw.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, previous
                )

            names = apsw.vfs_names()
            if VFS_NAME not in names:
                raise RuntimeError(f"Native extension did not register {VFS_NAME!r}")

            database = Path(folder) / "selected.sqlite3"
            connection = apsw.Connection(str(database), vfs=VFS_NAME)
            selected = connection.vfsname("main")
            if selected != VFS_NAME:
                raise RuntimeError(
                    f"Connection selected {selected!r}, expected {VFS_NAME!r}"
                )
            connection.execute("CREATE TABLE probe (value TEXT NOT NULL)")
            connection.execute(
                "INSERT INTO probe VALUES (?)", ("runtime-proof",)
            )
            rows = list(connection.execute("SELECT value FROM probe"))
            if rows != [("runtime-proof",)]:
                raise RuntimeError("SQLite read-back failed")

            print(json.dumps({
                "apsw_version": apsw.apswversion(),
                "sqlite_version": apsw.sqlitelibversion(),
                "registered_vfs": VFS_NAME in names,
                "connection_vfs": selected,
                "connection_selected_expected_vfs": selected == VFS_NAME,
                "native_extension": str(extension),
                "handle_bound_io": False,
                "secure_path_protection": False,
                "warning": (
                    "Registration/runtime proof only. This VFS delegates to "
                    "the default VFS and is not safe against path replacement."
                ),
            }, indent=2))
        finally:
            if connection is not None:
                connection.close()
            # Close only after all connections using this extension's VFS.
            bootstrap.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
