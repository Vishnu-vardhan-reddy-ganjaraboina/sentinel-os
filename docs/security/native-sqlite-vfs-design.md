# Native SQLite VFS hardening design

## Status

Design/acceptance specification only. This document does not claim that a
native VFS has been implemented or that the current Python SQLite backend is
race-free.

## Security objective

Bind SQLite's database, WAL, and shared-memory I/O to validated operating
system file handles. A successful path preflight followed by a later
`sqlite3.connect(path)` is not sufficient: the path can be replaced between
the preflight and SQLite's own open.

The existing `SQLiteBackend._precreate_database_file()` opens a descriptor,
compares its identity with the pathname, closes that descriptor, and then
`connect()` calls `sqlite3.connect()` using the pathname. The identity check
is useful defense-in-depth, but it does not bind SQLite's connection to the
validated descriptor.

## Required architecture

1. Implement a native SQLite VFS adapter (C or Rust with a reviewed FFI
   boundary) that owns the OS handles for the lifetime of each SQLite file.
2. Open files relative to a trusted parent-directory handle where the
   platform supports it. Reject symlinks/reparse points and unexpected file
   types at the actual open operation, not only in a prior pathname check.
3. Keep the validated handle open and route SQLite read, write, truncate,
   sync, file-size, lock, and close operations through that handle.
4. Treat the main database, `-wal`, and `-shm` files as separate security
   objects. Apply equivalent path and handle validation to each.
5. Preserve SQLite locking and durability semantics. Do not silently weaken
   locking, atomicity, fsync, or directory-entry durability to obtain
   handle binding.
6. Fail closed if a platform cannot provide the required guarantees. Do not
   silently fall back to the default pathname-based VFS in production mode.
7. Expose a narrow Python API. Python code selects the database and policy;
   native code performs the security-sensitive open and I/O operations.
8. Pin and record the SQLite runtime/VFS version used in builds and include
   the native component in the SBOM.

## Platform requirements

### Linux

- Use directory file descriptors and descriptor-relative opens where
  available; use `openat2` resolution restrictions when supported, with a
  carefully reviewed fallback.
- Reject symlink traversal and verify file type and identity with `fstat`.
- Ensure WAL/SHM sidecars cannot escape the trusted directory.
- Test rename, unlink/recreate, bind-mount and permission-change races.

### Windows

- Open with reparse-point-aware flags and inspect the resulting handle,
  including file type and reparse metadata.
- Keep handles open and use handle-based I/O rather than reopening by path.
- Define and test sharing modes, delete/rename behavior, and file identity
  checks using volume/file IDs.
- Test junctions, symbolic links, hard links, rename replacement and
  concurrent handle opens.

### macOS

- Use handle-based file operations and no-follow semantics at the actual
  open. Verify file identity and parent-directory assumptions.
- Test symlink and rename races, WAL/SHM sidecars and filesystem behavior on
  supported APFS configurations.
- macOS physical validation remains required before release.

## Adversarial acceptance tests

Each test must assert both the operation result and that no read/write occurs
against an attacker-selected replacement target.

- Replace the database path with a symlink between preflight and open.
- Replace the database path with a different regular file between checks.
- Rename/unlink the database while a connection is opening.
- Race creation of the database file from a second process.
- Replace or redirect the WAL path during WAL creation and checkpoint.
- Replace or redirect the SHM path during lock acquisition.
- Attempt parent-directory symlink/junction substitution.
- Attempt hard-link aliasing and verify the documented policy.
- Force process termination during writes, WAL checkpoint and recovery.
- Verify concurrent processes preserve SQLite locking and transaction
  isolation.
- Verify restrictive permissions on newly created database and sidecar files.
- Verify a failed native open leaves no leaked descriptors/handles or partial
  trusted state.

Run stress tests repeatedly with deterministic synchronization barriers where
possible; probabilistic loops alone are not adequate race evidence.

## Integration acceptance

- The Python backend must explicitly select the hardened VFS by name.
- Production configuration must reject an unavailable or unrecognized VFS.
- Tests must prove the selected VFS is active, not merely that a wrapper
  object was constructed.
- Run the full existing SQLite backend suite against the native VFS.
- Run crash-recovery, migration, backup/restore, atomic transaction and
  concurrent-access suites.
- Run static analysis, native memory-safety checks and platform CI.
- Record OS, filesystem, SQLite version, native build hash and test artifact
  hashes in the release evidence.

## Completion rule

Do not mark the SQLite native-VFS blocker complete until the native adapter is
implemented, all platform-specific tests are passing, the default-VFS
fallback is demonstrably disabled in production mode, and the evidence is
reviewed. Python pathname checks alone do not satisfy this milestone.