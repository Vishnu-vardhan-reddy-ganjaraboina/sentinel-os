# Native SQLite VFS implementation decision record

## Current repository findings

- `sentinel/storage/backends/sqlite.py` uses Python's standard `sqlite3.connect(path)`.
- `scripts/probe_apsw_vfs.py` registers an APSW VFS but delegates every file open to APSW's default VFS. Its own report correctly sets `secure_path_protection` to false.
- `scripts/probe_posix_sqlite_handles.py` proves retained-descriptor behavior for a POSIX leaf file, but it explicitly does not implement SQLite locking, WAL shared memory, or a VFS.
- `scripts/native/ofd_lock_probe.c` and its tests validate a Linux locking primitive only. They do not implement SQLite's complete Unix VFS locking protocol.
- APSW is currently listed only in the `dev` optional dependency group, not as a production runtime dependency.

## Architecture decision

No existing probe or helper is approved as the production secure VFS. In particular, combining the POSIX descriptor probe with the passthrough APSW VFS would not produce handle-bound SQLite I/O: the passthrough VFS still delegates the actual open to the default VFS.

The next implementation must choose and document one supported integration route before code is written:

1. A native SQLite VFS registered into the exact SQLite runtime used by the application, with a supported Python binding that selects it by VFS name; or
2. A production SQLite binding that supports selecting a separately compiled native VFS and exposes the complete existing backend behavior.

The implementation must not assume that a shared library loaded by Python's stdlib `sqlite3` registers into the same SQLite library instance. Runtime identity and VFS registration must be demonstrated by tests.

## Required proof before backend migration

- A native test must show that the custom VFS is the VFS used by the real connection.
- The VFS must retain the validated OS handle and perform all database I/O through it.
- WAL and SHM opens must be observed and validated through the same native security boundary.
- A path-replacement test must show that the attacker replacement remains untouched while the connection continues to reference the originally opened object, or that the operation fails closed.
- Cross-process SQLite locking and crash recovery must pass against the custom VFS.
- Windows and Linux builds must compile against their platform headers. macOS remains a required separate runner/device validation.

## Migration constraint

Do not replace `SQLiteBackend` with APSW or a native binding until compatibility tests cover transaction nesting, rollback-only behavior, busy timeout, foreign keys, WAL, maintenance identity, backup/restore, migrations, and all current storage callers. The current APSW probe is diagnostic, not a drop-in backend.

## Status

Architecture decision record only. No secure VFS implementation or production guarantee is claimed by this document.