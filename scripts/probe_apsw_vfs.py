"""Exercise APSW custom-VFS registration and WAL routing.

This is a passthrough instrumentation prototype. It delegates file operations
to APSW's default VFS and provides NO path-race or reparse-point protection.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import apsw


class ObservingVFS(apsw.VFS):
    """Record VFS xOpen calls while delegating to the default VFS."""

    def __init__(self, name: str, opened_files: list[str]) -> None:
        self.opened_files = opened_files
        super().__init__(name, "")

    def xFullPathname(self, name: str) -> str:
        """Return an absolute pathname for SQLite's database open request."""
        return os.path.abspath(name)

    def xOpen(self, name: Any, flags: list[int]) -> apsw.VFSFile:
        if name is None:
            label = "<temporary>"
        elif isinstance(name, apsw.URIFilename):
            label = name.filename()
        else:
            label = str(name)
        self.opened_files.append(label)
        return apsw.VFSFile("", name, flags)


def exercise_vfs() -> dict[str, object]:
    """Register the observing VFS and exercise DB/WAL/checkpoint operations."""
    opened_files: list[str] = []
    vfs_name = "sentinel_vfs_probe"
    vfs = ObservingVFS(vfs_name, opened_files)
    try:
        with tempfile.TemporaryDirectory(prefix="sentinel-vfs-probe-") as folder:
            database = Path(folder) / "probe.sqlite3"
            connection = apsw.Connection(str(database), vfs=vfs_name)
            try:
                connection_vfs = connection.vfsname("main")
                if vfs_name not in connection_vfs:
                    raise RuntimeError(
                        "SQLite connection VFS chain does not include "
                        "the registered VFS: " + repr(connection_vfs)
                    )
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute(
                    "CREATE TABLE probe (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
                )
                connection.execute(
                    "INSERT INTO probe(value) VALUES (?)", ("vfs-routing-ok",)
                )
                rows = list(connection.execute("SELECT value FROM probe"))
                if rows != [("vfs-routing-ok",)]:
                    raise RuntimeError("SQLite VFS probe read-back mismatch")
                wal_file_opened = any(
                    filename.endswith("-wal")
                    for filename in opened_files
                )
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                connection.close()

        return {
            "apsw_version": apsw.apswversion(),
            "sqlite_version": apsw.sqlitelibversion(),
            "registered_vfs": vfs_name in apsw.vfs_names(),
            "connection_open_vfs": connection_vfs,
            "xopen_calls": len(opened_files),
            "opened_file_names": opened_files,
            "wal_file_opened_through_vfs": wal_file_opened,
            "wal_checkpoint_exercised": True,
            "secure_path_protection": False,
            "warning": (
                "Passthrough VFS delegates to the default VFS; this proves "
                "registration/routing only, not secure file opening."
            ),
        }
    finally:
        vfs.unregister()


def main() -> int:
    print(json.dumps(exercise_vfs(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
