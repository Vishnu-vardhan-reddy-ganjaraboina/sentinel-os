# Native SQLite VFS implementation decision record

## Current repository findings

- `sentinel/storage/backends/sqlite.py` uses Python's standard `sqlite3.connect(path)`.
- `scripts/probe_apsw_vfs.py` registers an APSW VFS but delegates every file open to APSW's default VFS. Its own report correctly sets `secure_path_protection` to false.
- `scripts/probe_posix_sqlite_handles.py` proves retained-descriptor behavior for a POSIX leaf file, but it explicitly does not implement SQLite locking, WAL shared memory, or a VFS.
- `scripts/native/ofd_lock_probe.c` and its tests validate a Linux locking primitive only. They do not implement SQLite's complete Unix VFS locking protocol.
- APSW is currently listed only in the `dev` optional dependency group, not as a production runtime dependency.

## Architecture decision

**Selected prototype route: APSW connection + native SQLite loadable-extension VFS.**

The first implementation spike will use APSW as the SQLite binding and load a separately compiled native VFS extension through an APSW connection. The extension will be built as a SQLite loadable extension using `sqlite3ext.h` and the `sqlite3_api_routines` thunk, then register a uniquely named VFS (initially `sentinel_handle_v1`) without silently replacing the process default. The production connection must explicitly select that VFS by name.

This route is selected for a bounded prototype because SQLite's documented loadable-extension entry point receives the API thunk from the SQLite connection that loads it. Loading through the actual APSW connection therefore provides a testable route to register into the SQLite runtime used by that connection, rather than assuming a separately linked extension and Python's stdlib `sqlite3` share a library instance. This runtime identity still must be demonstrated in an integration test and recorded in build evidence.

References:
- SQLite loadable extensions and VFS registration: https://www.sqlite.org/loadext.html
- SQLite VFS interface: https://www.sqlite.org/vfs.html
- APSW VFS selection: https://rogerbinns.github.io/apsw/vfs.html

This is a prototype route, not yet an approval to ship APSW or a secure VFS in production. If APSW cannot load the extension into the exact connection runtime on all supported builds, stop and reassess before backend migration.

## Native VFS implementation constraints

- The native VFS must own each validated OS handle for the full `sqlite3_file` lifetime and implement all required `sqlite3_io_methods`; it must not delegate security-sensitive opens to the default VFS.
- The main database, WAL, and SHM must be treated as separate security objects. Their open, read, write, truncate, sync, lock, shared-memory and close paths must remain inside the native boundary.
- Preserve SQLite's platform locking and durability semantics. The Linux OFD-lock probe is not a substitute for SQLite's Unix locking protocol.
- Linux, Windows and macOS need separate platform implementations or explicitly unsupported fail-closed behavior. macOS physical validation remains required.
- The extension must expose a narrow diagnostic proving its registered VFS name, build identity, SQLite runtime version and that each connection actually selected it.
- The extension must not become default implicitly. Production configuration must pass the VFS name explicitly and reject missing, mismatched or unknown VFS registrations.
- Pin APSW and the SQLite runtime used to build and test the extension. Build headers, runtime version, compiler flags and extension hash must be recorded together.
- Include the native component and its build provenance in the desktop SBOM and release evidence.

## Required proof before backend migration

- A native integration test loads the extension through APSW, verifies the expected runtime/version and opens a connection explicitly with `vfs="sentinel_handle_v1"`.
- A VFS-specific marker/diagnostic proves the real connection is using the custom VFS, not merely that registration succeeded.
- The VFS retains the validated OS handle and performs all database I/O through it.
- WAL and SHM opens are observed and validated through the same native security boundary.
- A synchronized path-replacement test proves that an attacker-selected replacement is untouched, or that the operation fails closed.
- Cross-process locking, WAL checkpointing and crash recovery pass against the custom VFS.
- Windows and Linux builds compile against their platform headers. macOS requires its own runner and physical-device validation before release.
- Native memory-safety checks and adversarial tests run in CI; tests record OS, filesystem, SQLite/APSW versions, extension hash and artifact hashes.

## Migration constraint

Do not replace `SQLiteBackend` with APSW or a native binding until compatibility tests cover transaction nesting, rollback-only behavior, busy timeout, foreign keys, WAL, maintenance identity, backup/restore, migrations, atomic transactions and all current storage callers. APSW is not presumed to be a drop-in replacement. Keep the existing backend as the default until the compatibility gate passes.

## Prototype milestones

1. **Runtime proof:** build a minimal loadable extension that registers a uniquely named diagnostic VFS; load it through APSW and prove the selected connection reports that VFS.
2. **POSIX proof:** implement descriptor-relative opens and retained-handle I/O for the main database, then WAL/SHM, preserving SQLite locking semantics.
3. **Windows proof:** implement reparse-aware handle opens, handle-based I/O and Windows locking semantics.
4. **Integration proof:** run the full SQLite backend compatibility and adversarial suites.
5. **Release gate:** add macOS implementation/device evidence, signed native artifacts, SBOM and reviewed security sign-off.

Each milestone is independently reviewable. Passing the runtime proof does not imply that handle-bound file I/O or the production blocker is complete.

## Status

Architecture decision and prototype route only. No secure VFS implementation or production guarantee is claimed by this document.
