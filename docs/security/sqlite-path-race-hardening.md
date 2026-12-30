# SQLite Path-Race Hardening Design

## Status

Design investigation only. No native VFS is implemented by this document.

The Python SQLite backends currently perform path and file-identity checks, then
open the database again through `sqlite3.connect(path)`. A same-account process
that can mutate the containing directory may replace a path between those steps.
A post-connect identity mismatch detects some replacements but cannot prove that
SQLite did not already open or initialize the replacement target.

This applies to both:

- `sentinel.storage.backends.sqlite.SQLiteBackend`
- `sentinel.control_plane.sqlite_audit_store.SQLiteControlAuditStore`

## Required security property

For a database path inside a directory writable by an attacker in the threat
model, the SQLite I/O layer must not follow a substituted reparse point or
silently switch to a different file between validation and use. The guarantee
must cover the main database and every SQLite-created sidecar, including WAL,
shared-memory, rollback-journal, temporary, and super-journal files as applicable.

A check performed only before or after `sqlite3.connect(path)` is not sufficient.

## Candidate implementation

Investigate a native SQLite VFS or a maintained native extension that integrates
with the exact SQLite library used by the Python runtime.

The VFS must:

1. Implement and test the complete `sqlite3_vfs`, `sqlite3_file`, and
   `sqlite3_io_methods` contract required by the selected SQLite version.
2. Open Windows files with explicit reparse-point handling, inspect the opened
   handle's file type and identity, and retain the handle for the lifetime of
   the SQLite file object.
3. Define safe directory traversal and file-creation semantics; validating a
   final component alone does not protect a replaced parent directory.
4. Apply equivalent policy to SQLite sidecar files, not only the main DB.
5. Preserve SQLite locking, shared-memory, WAL, durability, delete, and crash
   recovery semantics. Do not disable locking as a shortcut.
6. Fail closed when the secure open/identity guarantees cannot be established.
7. Be loaded by the same SQLite library instance used by Python's sqlite3 module;
   a separately loaded SQLite DLL with a separately registered VFS is not proof
   that Python's connection uses that VFS.
8. Have native Windows race tests that repeatedly replace parent components and
   final components while opening, initializing, checkpointing, and writing.
9. Have regression tests for Linux and macOS to ensure platform-specific VFS
   behavior does not weaken existing protections.

## Deployment decision

Until the native implementation and its tests exist, retain the current
preflight and identity checks as defense-in-depth, but do not describe them as
hostile same-account TOCTOU prevention. Production deployments must place
database directories under an OS-protected directory whose ACLs prevent
untrusted processes from replacing database files or parent components.

## Acceptance criteria

- The VFS implementation and its SQLite version/build provenance are reviewed.
- Tests prove that the connection continues using the originally opened file
  identity under adversarial path replacement.
- Tests prove that WAL/journal sidecars cannot be redirected through reparse
  points or substituted parent directories.
- Both the general storage backend and control-plane audit store use the secure
  connection factory.
- CI runs native Windows integration tests plus Linux and macOS regression tests.
- The threat model and production storage guide describe only guarantees
  demonstrated by those tests.

## Python integration constraint

A runtime-loadable VFS extension is a candidate integration path, not an assumed
capability. SQLite documents that loadable extensions can register VFSes and
that the extension entry point receives SQLite's API table. Python documents
that extension loading is not enabled in every `sqlite3` build by default;
notably, some macOS SQLite builds omit it. Therefore:

- Probe extension-loading support in the actual Python runtime used by each
  supported wheel and platform; do not infer support from the system SQLite
  command-line executable.
- Build the VFS extension against the SQLite extension ABI and register it
  through the active Python connection's extension-loading API, so the VFS is
  registered with the SQLite instance serving that connection.
- Use a bootstrap in-memory connection only to load/register the VFS, then open
  the file database with Python's URI support and an explicit `vfs=` selection.
  Verify at runtime that the intended VFS is selected; never silently fall back
  to the default OS VFS.
- If the deployed Python build cannot load the extension, the secure backend
  must fail closed in the security-required configuration or use a separately
  packaged, supported native binding that owns both SQLite and its VFS. It must
  not quietly downgrade to pathname preflight checks.
- Disable extension loading immediately after registration and never load a
  VFS library from a user-writable directory. Verify the library's package
  integrity before loading.

This constraint must be resolved in CI for Windows, macOS, and Linux before
selecting runtime-loadable VFS as the production integration.
