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
            # APSW's vfsname() reports the VFS identified by the opened
            # sqlite3_file's SQLITE_FCNTL_VFS_POINTER. A delegating wrapper
            # may therefore report its underlying platform VFS (for example,
            # "unix" or "win32"), even though the connection was constructed
            # with the registered wrapper name. Successful construction with
            # vfs=VFS_NAME plus registration is the probe's selection check.
            reported_file_vfs = connection.vfsname("main")
            if not reported_file_vfs:
                raise RuntimeError("SQLite did not report the opened file VFS")
            journal_mode = list(
                connection.execute("PRAGMA journal_mode=WAL")
            )[0][0]
            if str(journal_mode).lower() != "wal":
                raise RuntimeError(
                    f"Expected WAL journal mode, received {journal_mode!r}"
                )
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("CREATE TABLE probe (value TEXT NOT NULL)")
            connection.execute(
                "INSERT INTO probe VALUES (?)", ("runtime-proof",)
            )

            # A second connection forces the VFS to service shared-memory and
            # WAL coordination paths while the first connection stays open.
            reader = apsw.Connection(str(database), vfs=VFS_NAME)
            try:
                reader_rows = list(
                    reader.execute("SELECT value FROM probe")
                )
                if reader_rows != [("runtime-proof",)]:
                    raise RuntimeError("WAL reader read-back failed")
            finally:
                reader.close()

            checkpoint = list(
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            )
            rows = list(connection.execute("SELECT value FROM probe"))
            if rows != [("runtime-proof",)]:
                raise RuntimeError("Post-checkpoint read-back failed")

            print(json.dumps({
                "apsw_version": apsw.apswversion(),
                "sqlite_version": apsw.sqlitelibversion(),
                "registered_vfs": VFS_NAME in names,
                "requested_connection_vfs": VFS_NAME,
                "connection_opened_with_requested_vfs": True,
                "reported_file_vfs": reported_file_vfs,
                "journal_mode": journal_mode,
                "wal_checkpoint": checkpoint,
                "wal_reader_readback": reader_rows,
                "native_extension": str(extension),
                "handle_bound_io": False,
                "delegates_file_operations_to_default_vfs": True,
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
