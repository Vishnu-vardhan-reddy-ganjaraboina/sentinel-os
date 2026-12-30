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

## VFS correctness and review references

The SQLite VFS is not merely an alternate pathname validator. Its `xOpen`
method creates an `sqlite3_file` object, and the associated
`sqlite3_io_methods` implement reads, writes, truncation, synchronization,
locking, shared-memory access, and close behavior. A wrapper that validates a
path and then delegates the open to the default VFS retains the original race
and does not meet the required property.

The implementation review must use the SQLite API documentation for:

- [VFS interface](https://www.sqlite.org/c3ref/vfs.html)
- [VFS architecture and implementation](https://www.sqlite.org/vfs.html)
- [File I/O methods](https://www.sqlite.org/c3ref/io_methods.html)
- [Database file corresponding to a journal](https://www.sqlite.org/c3ref/database_file_object.html)

The Python runtime integration must be checked against the
[Python sqlite3 extension-loading documentation](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.enable_load_extension).
That documentation explicitly warns that loadable-extension support is not
available in every build, including some platform SQLite builds.

For Windows, the VFS review must reason about directory-component replacement
as well as the final file component. Opening a final path with a reparse-point
flag does not by itself establish that all parent components were traversed
without redirection. The implementation must use a defensible handle-relative
or ACL-protected traversal strategy and demonstrate it in native race tests.

## Runtime probe execution

CI invokes `python -m scripts.probe_sqlite_vfs_runtime` on each native
operating-system runner before the platform-specific test steps. The probe
prints the Python/SQLite runtime versions, SQLite compile options, and whether
the Python connection can enable extension loading. It explicitly reports that
no secure VFS is registered or verified.

The probe is diagnostic only. A successful extension-loading capability result
is not an acceptance criterion for the VFS itself; the native extension still
needs to be built, loaded from a trusted package location, selected by the
connection, and validated under adversarial tests.

## CI runtime probe results (2026-12-30)

The cross-platform CI run for commit `3c5589c0d9a954feef469ccc21ecec8effcb3bac`
completed successfully on Ubuntu, Windows, and macOS. The captured runtime
reports showed:

| Runner | Python | SQLite | Extension loading |
|---|---:|---:|---|
| Ubuntu | 3.13.18 | 3.46.1 | Available |
| Windows | 3.13.17 | 3.50.4 | Available |
| macOS arm64 | 3.13.17 | 3.50.4 | Unavailable |

The macOS result is concrete evidence that a runtime-loadable extension cannot
be the only supported integration strategy for the current CI Python build.
The implementation must either package a supported native binding that owns
the SQLite instance and its VFS on macOS, or provide a separately validated
Python/SQLite distribution with extension support. Do not assume the system
SQLite library can register a VFS for the SQLite instance embedded in Python.

All three reports correctly state that no secure VFS is registered or verified.
The probe results are capability data, not proof of TOCTOU protection.

## Native integration decision gate

The 2026-12-30 CI evidence rules out relying exclusively on
`sqlite3.Connection.enable_load_extension()` for the current three-platform
matrix. Before writing the VFS, evaluate these implementation shapes:

| Option | Advantage | Blocking proof required |
|---|---|---|
| Replace stdlib `sqlite3` with a maintained native SQLite binding that exposes VFS registration | Binding and VFS can share one SQLite instance on every platform | Confirm supported Python 3.13 wheels/builds, VFS API coverage, encryption compatibility, and safe handle-relative file operations |
| Ship a custom CPython extension that owns the SQLite connection and VFS | Full control over SQLite instance and file I/O | Build/ABI matrix, Python packaging, SQLite updates, concurrency, WAL, backup and recovery tests |
| Keep stdlib `sqlite3` and load a VFS extension | Smallest migration on builds with extension loading | Not sufficient as the sole strategy: current macOS CI build lacks the extension-loading API |

Do not register a VFS with a separately loaded system SQLite and assume it
affects Python's stdlib connection. Do not use a wrapper VFS whose `xOpen`
delegates the untrusted path to the default VFS after validation.

The decision must include the encrypted SQLite memory path: the selected
binding must preserve the existing encryption-at-rest guarantees and must not
silently create an unencrypted fallback database. The control-plane audit store
and general storage backend must use one reviewed connection factory.

No option is selected by this document. The next implementation task is a
minimal native proof-of-concept that opens a temporary database, confirms the
custom VFS is the one selected by the same SQLite instance executing SQL, and
exercises create/read/write/lock/WAL/checkpoint/close. Only after that proof
should either production backend be migrated.

## APSW prototype findings

APSW is a viable cross-platform VFS integration candidate because it bundles
SQLite and exposes VFS registration through the same SQLite instance used by
its connections. Its documented extension points include overriding
`VFS.xOpen()` and returning a custom `VFSFile`; a VFS can also inherit from
the platform default implementation.

The current `scripts/probe_apsw_vfs.py` is deliberately only a routing probe:
it returns `apsw.VFSFile("", name, flags)`, which delegates actual file access
to the default OS VFS. It proves registration and routing, not secure opening.

A secure APSW implementation must replace that delegation with a file object
whose OS handles and all SQLite I/O methods implement the required security
properties. In particular, it must not override only `xOpen` to validate the
path and then instantiate the default `VFSFile`; that would reopen the path
through the vulnerable default VFS.

The implementation must preserve the full VFS file contract, including
locking, shared-memory methods used by WAL, sync, truncation, delete, access,
temporary files, and crash recovery. A Python-level VFS may be suitable for a
prototype, but OS handle lifecycle, race-free directory traversal, and Windows
reparse-point behavior require a reviewed implementation with native tests.
If APSW's Python extension points cannot expose the required handle-relative
semantics safely, implement the secure VFS in a native APSW-compatible C/C++
extension or use a maintained native binding that provides those guarantees.

References:
- APSW VFS interface: https://rogerbinns.github.io/apsw/vfs.html
- APSW VFS example: https://rogerbinns.github.io/apsw/example.html

## APSW implementation feasibility review (2026-12-30)

The APSW API review confirms that a Python subclass can return a custom file
object from `VFS.xOpen()`; the returned object can override the file operations
rather than inheriting the default VFS file implementation. APSW documents the
relevant `VFSFile` operations, including read, write, truncate, sync, size,
locking, unlock, reserved-lock checks, and close. The inherited default
implementation also supplies WAL shared-memory support, but a fully custom
file object must explicitly account for the shared-memory contract rather than
assuming that it is inherited.

This makes a Python-level implementation technically possible as an
experimental prototype. It does not establish that Python's standard file
APIs can provide the required cross-platform security property. In particular,
the implementation still needs to demonstrate:

- Race-resistant traversal of every parent directory component on Windows,
  including replacement/reparse-point attacks, with handles retained for the
  complete file lifetime.
- Equivalent secure creation and opening for WAL, SHM, journal, temporary, and
  delete-on-close files.
- Correct cross-process SQLite locking and WAL shared-memory behavior when
  file operations are backed by retained OS handles.
- Full-write/full-read, durability, crash-recovery, and error semantics for
  every custom file operation.
- A fail-closed behavior when any required handle-relative primitive or
  identity check is unavailable.

No native C/C++ extension or native build/package infrastructure currently
exists in the repository tree. Therefore, do not introduce a partial native
extension or a Python wrapper that delegates any untrusted open to the default
VFS. The next safe implementation step is a narrowly scoped APSW file-object
prototype that uses retained OS handles and is tested independently of the
production backends. It must begin with POSIX directory-descriptor-relative
open semantics and a Windows handle-relative design review; it must not be
promoted to production until the Windows parent-component threat is solved and
the complete SQLite file contract passes adversarial tests.

The API review used the APSW VFS and example documentation:
- https://rogerbinns.github.io/apsw/vfs.html
- https://rogerbinns.github.io/apsw/example.html

These documents establish the extension points, not the security of any
implementation built on them.

## APSW API contract review (2026-12-30)

The current APSW documentation clarifies an important implementation detail:
a custom file object can either be independent or inherit from an existing
`apsw.VFSFile`. Inheriting from the default VFS file preserves its WAL
shared-memory methods, but also preserves the default file-open path and is
therefore not acceptable for the secure implementation. An independent file
object avoids that delegation, but must implement the complete required file
contract itself, including shared-memory mapping/locking for WAL. This is a
substantial correctness requirement, not an optional optimization.

The first prototype must therefore be deliberately limited to a capability
test, not a production backend:

1. Use a dedicated, private temporary directory and a directory descriptor
   opened before any database operation.
2. Resolve each relative path component from the retained directory descriptor;
   reject absolute paths, parent traversal, symlinks, and unexpected file types.
3. Open the final file relative to the retained parent descriptor with
   no-follow and exclusive-creation semantics where requested; verify the
   opened descriptor with `fstat` and retain it until `xClose`.
4. Implement complete offset-based reads and writes, truncation, file-size,
   sync, and close using the retained descriptor. Handle partial system calls
   and interruptions; never reopen the pathname during an operation.
5. Do not enable WAL until the file object has a reviewed shared-memory
   implementation with cross-process locking. A temporary rollback-journal
   mode probe may validate basic descriptor-backed I/O, but cannot be used as
   evidence for WAL security.
6. Test replacement of the database leaf and parent entries during open and
   write attempts. Assert that operations either continue on the original
   opened object or fail closed, and never touch the substituted target.

On POSIX, `openat`-style operations (exposed by Python through `dir_fd` on
supported platforms) can form part of this experiment. They do not solve the
Windows parent-component problem, and a Python prototype must report the
platform capability it actually used. Do not claim equivalent protection on
Windows until a handle-relative traversal design is implemented and tested.

The APSW API reference documents that `VFSFile` inheritance from the base VFS
also inherits WAL shared-memory support, while the SQLite I/O contract defines
the operations that a fully independent file object must provide. References:
- https://rogerbinns.github.io/apsw/vfs.html
- https://www.sqlite.org/c3ref/io_methods.html

This review narrows the prototype sequence: first prove descriptor-retained
rollback-journal I/O without pathname reopen; then design and test WAL shared
memory and locking; finally address Windows. The existing passthrough probe
remains instrumentation only.


## POSIX byte-range lock primitive probe (2026-12-30)

The research helper now exposes non-blocking POSIX byte-range lock and unlock
operations against an already-open descriptor. A cross-process test verifies
that an exclusive lock blocks a second process's shared lock, that shared locks
are compatible, and that a shared lock blocks a competing exclusive lock.

This is deliberately a primitive-level experiment. It does not implement
SQLite's rollback-journal lock-byte layout, SHARED/RESERVED/PENDING/EXCLUSIVE
state transitions, pending-byte coordination, process-wide lock bookkeeping,
or SQLite's required lock downgrade and error behavior. It must not be used as
an APSW xLock/xUnlock implementation. POSIX record-lock behavior also has
process and descriptor lifetime semantics that must be accounted for before
any production design is selected.

The next review must map the exact SQLite locking contract from the SQLite
VFS documentation and source for the pinned SQLite version, then compare
platform-specific implementations (including Windows byte-range locks) before
building a cross-process state-machine test. WAL remains explicitly out of
scope until shared-memory mapping and locking are implemented and validated.


## Rollback-journal lock contract research (2026-12-30)

The SQLite VFS contract defines five database lock levels: NONE, SHARED,
RESERVED, PENDING, and EXCLUSIVE. `xLock` only upgrades toward EXCLUSIVE;
`xUnlock` downgrades to SHARED or NONE; `xCheckReservedLock` must detect a
RESERVED, PENDING, or EXCLUSIVE lock held by any connection, including another
process. A request at or below the current lock level is a no-op. These are
observable VFS semantics, not merely advisory-lock convenience wrappers.

The standard Unix locking scheme coordinates readers and writers with three
well-known regions in the database file: PENDING_BYTE, RESERVED_BYTE, and a
510-byte SHARED range beginning at SHARED_FIRST. A shared lock is acquired by
temporarily coordinating on PENDING_BYTE and then locking a selected byte in
the shared range; RESERVED uses the reserved byte; PENDING prevents new shared
locks while existing readers drain; EXCLUSIVE requires the shared range to be
held exclusively. The standard offsets are rooted at 0x40000000, with
RESERVED_BYTE one byte later and SHARED_FIRST two bytes later. These offsets
must be verified against the exact SQLite source/version selected for the
prototype before implementation.

Critical implementation constraints:

- POSIX `fcntl` record locks are process-associated. A correct VFS must model
  multiple SQLite file objects/connections in one process, not just competing
  processes. Closing another descriptor for the same file can affect process
  locks, so descriptor lifetime and lock bookkeeping require explicit design.
- A per-file lock state machine must handle upgrade contention, pending-lock
  acquisition, exclusive-lock retry, downgrade, reserved-lock probing, and
  close cleanup without accidentally releasing another connection's lock.
- Lock failures must be translated into the correct SQLite result codes; do not
  treat every contention or OS error as the same outcome.
- The current byte-range helper proves only basic OS contention. It is not a
  SQLite lock implementation and must not be connected to APSW xLock/xUnlock.
- WAL remains out of scope: its shared-memory lock and mapping contract is a
  separate requirement.

References used for this contract review:
- SQLite I/O methods: https://www.sqlite.org/c3ref/io_methods.html
- SQLite Unix VFS overview: https://www2.sqlite.org/matrix/vfs.html
- SQLite database lock-byte page: https://www.sqlite.org/fileformat2.html
- SQLite Unix locking implementation notes: https://sqlite.org/tea/artifact/3004f917bada4274

Next prototype gate: pin APSW's bundled SQLite version, obtain the matching
SQLite source, and design process-local shared-lock bookkeeping plus the
cross-process byte-range state machine. Add tests for multiple independent
connections in one process as well as multiple processes before implementing
any APSW lock callbacks.
