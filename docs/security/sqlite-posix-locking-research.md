# SQLite POSIX Locking Research

## Status

Research only. The repository's POSIX byte-range lock helpers are diagnostic
primitives, not an implementation of SQLite's Unix VFS locking protocol.
They must not be wired into a production SQLite connection.

## SQLite lock protocol facts

SQLite's Unix VFS uses five logical database lock levels:

- `NONE` / `UNLOCKED`
- `SHARED`
- `RESERVED`
- `PENDING`
- `EXCLUSIVE`

The normal upward transitions are:

- `UNLOCKED -> SHARED`
- `SHARED -> RESERVED`
- `SHARED -> PENDING -> EXCLUSIVE`
- `RESERVED -> PENDING -> EXCLUSIVE`
- `PENDING -> EXCLUSIVE`

The Unix implementation uses byte-range locks at the conventional offsets:
`PENDING_BYTE = 0x40000000`, `RESERVED_BYTE = PENDING_BYTE + 1`,
`SHARED_FIRST = PENDING_BYTE + 2`, and a 510-byte shared range. A shared
lock is coordinated through the pending byte and a read lock in the shared
range. A reserved lock takes an exclusive lock on the reserved byte. A pending
lock prevents new shared-lock acquisition while existing readers drain.
Exclusive locking requires the shared range to become exclusively lockable.

These are implementation details of SQLite's Unix locking method, not a
portable cross-platform locking ABI. Before implementing a VFS, verify the
exact constants and algorithms against the SQLite source version shipped by
the selected binding, and account for compile-time and platform-specific
locking variants.

## Source-level algorithm details verified

A review of SQLite's Unix VFS `unixLock()`, `unixUnlock()`,
`unixCheckReservedLock()`, and `unixFileLock()` in the cited
`src/os_unix.c` source adds important detail to the summary above:

- To acquire `SHARED`, the implementation first obtains a read lock on the
  pending byte. It then read-locks one randomly selected byte in the shared
  byte range and releases the pending-byte lock. It does not simply hold a
  read lock across the entire 510-byte range for each reader.
- To acquire `RESERVED`, it takes a write lock on the reserved byte.
- Before an exclusive upgrade, it takes a write lock on the pending byte.
  That blocks new shared-lock attempts while existing readers may continue.
  It then requests a write lock over the complete shared byte range.
- SQLite's in-process inode bookkeeping tracks aggregate lock state and the
  number of shared users. It rejects an exclusive upgrade while another
  connection in the same process still has a shared lock.
- The unlock path only releases the process-level shared lock when the
  in-process shared-user count reaches zero. It also defers closing some file
  descriptors while locks remain, because closing an arbitrary descriptor for
  the inode can drop process-associated POSIX record locks.
- `unixCheckReservedLock()` first checks SQLite's in-process inode lock state.
  If no local reserved-or-higher lock is known and process-lock optimization
  does not apply, it uses `fcntl(F_GETLK)` against the reserved byte to detect
  a conflicting lock held by another process.

This confirms that a correct implementation is more than a per-connection
state enum plus `lockf`: it requires inode-wide process bookkeeping, careful
descriptor lifecycle management, and OS-level lock probing. The exact
implementation also contains platform and compile-time variants, so these
observations must not be generalized to every Unix-like VFS.

## POSIX record-lock ownership hazard

The current probe uses `fcntl.lockf` (POSIX record locks). These locks are
process-associated, not independent per file descriptor. In particular,
closing *any* descriptor for a file can release process-associated record
locks held by that process on that file. Consequently:

- Two SQLite connections in one process cannot be modeled as independent
  lock owners by issuing unrelated `lockf` calls on their descriptors.
- A naïve descriptor-per-connection implementation can release another
  connection's locks when one descriptor closes.
- Cross-process contention tests alone do not establish correct
  same-process multi-connection behavior.
- A correct Unix implementation needs per-file/inode bookkeeping and
  coordinated lock transitions, not merely a wrapper around `lockf`.

The repository test
`tests/storage/test_posix_sqlite_handles.py::test_record_locks_are_not_per_descriptor_within_one_process`
captures this behavior: a second descriptor opened by the same process can
change the process's lock state, and closing that descriptor releases the
process-associated lock. This is a deliberate guard against treating the
primitive as a per-connection lock.

## Required coordinator responsibilities

Any future Unix VFS lock layer must prove all of the following before
integration:

1. Identify the underlying file consistently across connections, including
   hard-link and path-replacement cases covered by the threat model.
2. Maintain per-file shared state for every open SQLite connection in the
   process, with explicit connection membership and held lock level.
3. Coordinate the process's aggregate POSIX locks so that closing or
   downgrading one connection cannot release another connection's protection.
4. Serialize local lock-state transitions and correctly handle cross-process
   non-blocking lock conflicts.
5. Implement SQLite's upgrade, pending, exclusive retry, downgrade, and
   reserved-lock-check behavior with correct SQLite result-code mapping.
6. Clean up connection and inode state on close, failed opens, fork/process
   lifecycle changes, and exceptional paths.
7. Test multiple connections in one process as well as multiple processes;
   include descriptor close ordering and lock-upgrade races.

A process-local coordinator is necessary but not sufficient: it must be
combined with the exact cross-process locking algorithm used by the selected
SQLite platform VFS. The POSIX probe's random-access file helpers do not
provide this coordinator.

## WAL boundary

Rollback-journal locking is only part of the VFS contract. WAL additionally
requires correct shared-memory mapping and locking semantics. Do not claim
WAL support based on main-database byte-range lock tests. Validate the
selected SQLite version's shared-memory contract and cross-process behavior
separately.

## Current repository evidence

The research probe and tests establish only these facts:

- The platform accepts the tested POSIX byte-range lock operations.
- An exclusive lock in one process blocks an incompatible lock in another.
- Unlocking allows the competing process to proceed.
- POSIX record locks are process-associated and descriptor close behavior can
  affect locks held by the same process.

They do **not** establish a complete SQLite `xLock`, `xUnlock`, or
`xCheckReservedLock` implementation; WAL shared-memory support; Windows
locking; macOS-specific locking variants; or production path-race protection.

## References

- SQLite Unix VFS source, `src/os_unix.c`: [Chromium source mirror](https://chromium.googlesource.com/external/github.com/sqlite/sqlite/+/refs/heads/master-journal-temp-files/src/os_unix.c)
- SQLite lock-byte definitions in `src/os.h`: [Chromium source mirror](https://chromium.googlesource.com/external/github.com/sqlite/sqlite/+/refs/heads/changegroup-add-change/src/os.h)
- SQLite VFS interface: https://www.sqlite.org/c3ref/vfs.html
- SQLite file I/O methods: https://www.sqlite.org/c3ref/io_methods.html

The source mirrors above are explanatory references, not a substitute for
reviewing the exact SQLite source revision embedded by the selected APSW or
other native binding build.

## Scope of the process-local logical model

The separate `scripts/sqlite_lock_model.py` helper and its tests are an
abstract compatibility model for reasoning about connections that share one
database identity inside a process. They are not a direct implementation of
SQLite's VFS `xLock` callback contract. In particular, this model requires
the logical sequence `RESERVED -> PENDING -> EXCLUSIVE` (or
`SHARED -> PENDING -> EXCLUSIVE`) and exposes `PENDING` as an explicit
state. A Unix VFS may receive an `EXCLUSIVE` request and internally acquire
the pending-byte lock as part of that operation. Do not infer callback
sequencing, retry behavior, or result-code mapping from the model.

The model also has no inode key, file descriptor, OS lock, cross-process
coordination, fork handling, or WAL shared-memory implementation. Its tests
validate only the stated in-memory transition and compatibility rules. Any
production coordinator must be designed against the exact SQLite source and
platform VFS behavior, then validated independently at the OS boundary.

## Inode registry model boundary

The experimental `scripts/sqlite_inode_registry_model.py` adds a registry
keyed by a caller-supplied `(device, inode)` pair. Its tests verify that
connections assigned the same identity share one logical compatibility model,
while different identities remain isolated, and that attach/detach bookkeeping
does not silently discard another connection's logical state.

This is not evidence that the registry has identified a real file safely.
Production callers would have to derive identity from `fstat()` on a safely
opened descriptor, and would still need to retain and coordinate descriptors
according to the platform's locking rules. The model does not handle inode
reuse after the last descriptor closes, hard-link security policy, fork,
cross-process coordination, or actual lock syscalls. It must not be used as a
replacement for SQLite's Unix inode bookkeeping or connected to VFS callbacks.

## Descriptor-derived file identity experiment

`FileIdentity.from_descriptor()` now derives the registry key from
`os.fstat()` on an already-open descriptor and rejects descriptors that do
not identify regular files. Tests verify that two hard links to the same
regular file produce the same identity and therefore share one logical
registry entry.

This is intentionally narrow evidence. The method does not retain or duplicate
the descriptor, prevent the file from being unlinked, prevent inode reuse
after all references are closed, or secure the path used to obtain the
descriptor. The caller must still open the file through a separately reviewed
race-resistant path procedure and retain the descriptor for the lifetime
required by the eventual locking design. The hard-link test establishes
identity grouping on the test filesystem only; it does not define whether
hard links should be allowed by the production threat model.

## Registry concurrency experiment

The inode registry tests now exercise concurrent attach/acquire/detach operations
and concurrent RESERVED acquisition attempts from multiple logical
connections. These tests check the in-memory registry mutex and lock-model
exclusion invariants only. They do not simulate POSIX process-associated
record-lock semantics, descriptor close side effects, process crashes, or
cross-process contention. In particular, detaching the final logical
connection and reclaiming its entry is only safe for this model; a production
coordinator must tie registry reclamation to the actual OS lock and descriptor
lifetime, not merely to a connection count.

## POSIX unrelated-descriptor close regression test

A focused subprocess test now demonstrates the traditional POSIX record-lock
hazard directly: the parent process acquires an exclusive byte-range lock
through one descriptor; a child process cannot acquire the same range; then
the parent closes a second, otherwise unrelated descriptor for the same inode.
The child can then acquire the range even though the original locking
descriptor remains open.

This confirms that retaining only the descriptor that performed the lock is
not sufficient when any other code in the process may open and close the same
file. A production design must centralize descriptor ownership and prevent
uncoordinated opens/closes for the locked inode, or use a different locking
primitive with semantics appropriate to the platform. This test is specific
to traditional POSIX process-associated record locks and must not be
generalized to OFD locks, flock, Windows byte-range locks, or every filesystem.

## Linux OFD-lock assessment (research only)

Linux open-file-description (OFD) locks are a credible alternative to
traditional process-associated record locks for a Linux-specific experiment.
The Linux `F_OFD_SETLK`, `F_OFD_SETLKW`, and `F_OFD_GETLK` operations
associate locks with an open file description. They are available since Linux
3.15, are inherited across `fork()` through the shared open-file description,
and are released only when the last descriptor referring to that open-file
description is closed. This avoids the traditional rule where closing any
descriptor for the inode drops all of the process's traditional record locks.
See the Linux man-pages description of OFD locks:
https://man7.org/linux/man-pages/man2/F_OFD_SETLK.2const.html

Important constraints prevent treating OFD locks as a drop-in fix:

- OFD locks are Linux-specific in deployed kernels and are not a portable
  POSIX/macOS/Windows solution.
- Locks taken through the same open file description are compatible with
  themselves; therefore separate logical SQLite connections that need to
  conflict must not accidentally share one open file description for their
  independently owned lock state.
- Different open file descriptions can conflict, including within one process.
  The VFS must still aggregate local SQLite connection state and implement
  the SQLite lock protocol correctly.
- OFD locks conflict with traditional record locks, including those taken by
  the same process. Mixing lock families on SQLite lock bytes is unsafe.
- The Linux kernel does not perform deadlock detection for OFD locks.
- OFD locks do not solve pathname races, inode reuse, file replacement,
  SQLite result-code mapping, rollback-journal state transitions, or WAL
  shared-memory coordination.
- The `struct flock` ABI and `fcntl()` command constants must be handled by
  a native, architecture-correct implementation; do not guess binary packing
  in Python or assume one layout across 32-bit and 64-bit ABIs.

A Linux-only prototype should therefore be a separate experiment with
capability detection and explicit failure when OFD locks are unavailable. It
must test independent open descriptions, duplicated descriptors, fork
inheritance, last-close release, interactions with traditional locks, and
cross-process contention. It must not be used for macOS or Windows and must
not be mixed with the existing `lockf` probe on the same lock ranges.

This assessment does not authorize changing SQLite's production locking
backend. First validate the selected SQLite build's VFS assumptions and
whether a custom VFS can safely use OFD locks without violating its same-
process inode bookkeeping contract.

## Linux OFD probe and fork test status

The isolated `scripts/probe_linux_ofd_locks.py` research probe currently
issues `F_OFD_SETLK` through libc using a ctypes representation of the
64-bit Linux `struct flock` ABI. The implementation is intentionally
restricted to 64-bit Linux and is not a portable binding. Its companion
tests cover independently opened descriptions, duplicated descriptors,
last-close release, conflict with traditional record locks, and
cross-process contention. A fork test additionally checks that the inherited
descriptor refers to the same open file description while a separately
opened descriptor remains conflicting.

These tests validate only the tested Linux kernel/filesystem/ABI combination.
They do not establish behavior on every architecture, filesystem, container
runtime, or kernel version. The ctypes structure and numeric command constants
must be replaced or independently verified against native headers for each
supported ABI before production use. A production implementation should
prefer a compiled binding using the platform headers and explicit compile-time
checks, not infer ABI compatibility from pointer width alone.

## OFD ABI validation hardening

The ctypes probe now restricts execution to Linux `x86_64` and `aarch64`
and checks the expected 64-bit `struct flock` size and field offsets before
calling libc. This is a fail-closed guard against accidentally applying the
current layout to an unreviewed ABI. It is not a substitute for compiling
against the target system headers; the probe remains research-only.

Additional tests cover compatible shared OFD locks, refusal of an exclusive
lock while another open description holds a shared lock, successful exclusive
upgrade after the shared lock is released, and rejection of negative byte
ranges. These are protocol-level probe tests, not SQLite VFS conformance tests.

## Native OFD bridge lifecycle coverage

The C bridge is compiled at test time against the runner's native headers.
The tests exercise cross-process contention, duplicated-descriptor lifetime,
fork inheritance, invalid descriptors, and range validation through the
compiled bridge itself. This complements the earlier ctypes-only probe and
avoids relying on its hand-declared `struct flock` for these test paths.

The test fixture skips only when the host is not Linux, no C compiler exists,
or the headers do not expose `F_OFD_SETLK`. Other compilation errors fail
the test. The resulting shared library is created in pytest's temporary
directory and is not installed or packaged.

This remains a kernel/filesystem experiment. It does not establish behavior
on network filesystems or every Linux distribution, and it does not solve
SQLite's same-process connection aggregation, WAL shared-memory locks, or
secure database path opening.

## Inode registry boundary and lock-model coverage

The process-local inode registry keys logical lock state by the
`(st_dev, st_ino)` identity captured from an already-open regular-file
descriptor. Hard-link aliases therefore share one registry entry in the
model, while distinct inode identities remain independent. Detaching a
connection removes only that connection's logical state; the inode entry is
reclaimed when its final registered connection detaches.

New tests exercise competing writers attached through one identity: the
second connection cannot obtain RESERVED or PENDING while the first holds
RESERVED, and its existing SHARED state is preserved. A detach test verifies
that removing a reserved writer leaves another connection's SHARED state
intact.

This registry is still an abstract in-process model. It does not retain an
open descriptor, protect against inode reuse, coordinate across processes,
or implement SQLite's Unix VFS locking protocol. In particular, a production
registry must tie identity lifetime to retained descriptors and account for
fork, close, and process teardown before relying on `(st_dev, st_ino)`.

## Descriptor-retaining inode registry experiment

The experimental inode registry now has an opt-in `attach_descriptor()`
operation. It obtains identity with `fstat()`, duplicates the caller's
descriptor, verifies the duplicate's identity, and retains one duplicate per
inode entry. Additional logical connections sharing that identity reuse the
entry. The retained duplicate is closed when the final logical connection
detaches.

Tests cover caller descriptor closure, unlink while retained, final-detach
closure, duplicate connection rejection, non-regular descriptors, and invalid
connection identities. This demonstrates inode pinning for the registry
entry's lifetime, not secure path opening or a production lock protocol.

Critical limitation: the retained duplicate shares the same open file
description as the caller's descriptor. It prevents the inode from being
reclaimed while attached, but does not prevent unrelated descriptors from
being opened and closed for the inode. Therefore it does not cure the
traditional POSIX close-any-descriptor lock-release behavior. The registry
also has no cross-process state and must not be inherited as a valid
multi-process coordinator after `fork()`. Production use would require
explicit fork invalidation/reinitialization and native locking integration.

## Native OFD bridge validation notes

The native bridge is compiled by Linux CI against the runner's system headers.
Its tests exercise real kernel lock acquisition, independent-open contention,
cross-process contention, duplicate-descriptor lifetime, and fork inheritance.
The test fixture treats missing OFD declarations as a platform capability
skip locally, while the Linux CI step explicitly fails if any native test is
skipped. Compiler failures unrelated to missing OFD declarations are test
failures, not skips.

The C bridge also rejects values that cannot round-trip through `off_t` and
rejects lock modes other than the explicit shared/exclusive values. This
narrows the callable interface but does not make the bridge a SQLite VFS or
establish suitability for SQLite's lock-byte protocol.

## Registry fork ownership guard

The experimental process-local inode registry now records its creating PID
and rejects operations when called from a different PID after `fork()`.
The child must construct a fresh registry rather than reuse inherited logical
connection state or the inherited mutex. A POSIX fork test verifies the child
receives a clear runtime error while the parent registry remains usable.

This is a fail-closed guard for this model, not a complete fork-safe
descriptor lifecycle. The child still inherits kernel descriptors from the
parent until it closes or execs them, and this guard does not coordinate
parent/child OS locks or automatically close inherited descriptors. Production
integration must define at-fork behavior for native handles and SQLite
connections, not rely solely on a PID check.

### Fork guard ordering

The registry now checks its creating PID before acquiring its inherited
mutex. This ordering matters: if another thread held the mutex at the instant
of `fork()`, the child would inherit a locked mutex whose owning thread no
longer exists. Checking the PID only after entering the mutex could deadlock
instead of failing closed. A regression test forks while the parent holds the
registry mutex and verifies the child receives the ownership error. The
parent releases the mutex after `fork()` and remains usable.

This does not make arbitrary Python objects or native descriptors fork-safe;
it only prevents this model from entering its inherited lock state in the
child. The production design still needs an explicit at-fork and descriptor
ownership policy.

## Retained descriptor close failure semantics

The registry's final detach now attempts to close its retained descriptor
before removing the final logical connection or deleting the inode entry. If
the close operation raises, the connection and descriptor ownership remain
recorded so cleanup can be retried and the failure is observable. A regression
test injects a one-time close failure and verifies that a second detach closes
the descriptor and removes the entry.

This is a model-level exception-safety guarantee. Python's `os.close()`
behavior after an interrupted system call can be platform-sensitive; blindly
retrying close after an ambiguous EINTR can risk closing a descriptor that has
already been released and reused. The production native layer must define
close-error handling per platform and must not assume this Python test fully
models kernel close semantics.

## Inode registry fork and close-failure behavior

The registry now records its creating PID and rejects operations from a
different PID. On POSIX runtimes supporting `register_at_fork`, the child
callback closes registry-owned duplicated descriptors and clears those
descriptor fields without acquiring the inherited registry mutex. The child
must construct a fresh registry; inherited logical lock state is not reused.

Final detach now closes the retained descriptor before removing the final
connection or inode entry. If close raises, the connection and entry remain
registered so cleanup can be diagnosed or retried. Tests cover child-side
use rejection, child duplicate closure, parent descriptor survival, and
simulated close failure.

This is defensive lifecycle handling for the research model, not a complete
fork-safe VFS. The callback cannot make arbitrary application-level SQLite
connections safe after fork, and descriptor close behavior still needs
platform-specific validation. No OS lock is acquired by this registry.

## Registry shutdown lifecycle

The experimental inode registry exposes an explicit `close()` operation.
Shutdown marks the registry unavailable before attempting descriptor cleanup,
continues closing remaining descriptors after an individual close error, and
retains failed descriptor ownership so a later `close()` call can retry.
Successful shutdown clears registry entries and repeated shutdown is
idempotent.

All ordinary operations check process ownership before acquiring the mutex,
then recheck shutdown state while holding it. The second check prevents an
operation that raced with shutdown from passing an earlier active check and
mutating the registry after shutdown has started. The child-after-fork PID
check remains outside the mutex to avoid deadlock on an inherited locked
mutex.

This is an experimental Python lifecycle model. It does not guarantee
async-signal-safe fork cleanup or native OS lock correctness, and production
shutdown must coordinate outstanding SQLite connections before closing
handles.

## Fork-child registry cleanup

The registry's `register_at_fork(after_in_child=...)` callback now closes
its inherited retained descriptors without taking the inherited mutex, clears
the child's copied registry entries, and marks the child copy shut down.
This avoids retaining registry-owned duplicate descriptors in a child that
must not reuse the parent's logical state. The callback intentionally does
not alter the parent's descriptors: descriptor-table changes after fork are
process-local, and the parent continues to own its original entries.

A regression test verifies the child sees its retained descriptor closed and
cannot call registry shutdown, while the parent's retained descriptor remains
valid and can still be detached normally. This callback is Python-level
best-effort cleanup, not an async-signal-safe native at-fork primitive; it
does not close application-owned SQLite descriptors or reconcile kernel locks.
