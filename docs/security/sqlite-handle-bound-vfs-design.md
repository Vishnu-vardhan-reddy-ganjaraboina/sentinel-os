# SQLite handle-bound VFS design investigation

**Status:** design proposal; not an implementation or security claim  
**Priority:** P0 — tracked by [issue #26](https://github.com/Vishnu-vardhan-reddy-ganjaraboina/sentinel-os/issues/26)  
**Decision owner:** Sentinel OS maintainers  
**Last reviewed:** 2027-01-02

## 1. Problem statement

The current SQLite backends validate path components and compare file identity around a call to `sqlite3.connect(path)`. SQLite subsequently opens the pathname independently. A same-account process that can mutate a database directory may replace a final component or ancestor between validation and SQLite's open. A later identity mismatch is detection after the SQLite open; it is not proof that an unintended target was never opened, initialized, or modified.

The current checks must therefore not be described as preventing hostile same-account pathname races.

## 2. Non-goals

This proposal does not claim that:
- a pre-open `lstat` / `open` / `fstat` sequence alone closes the race;
- a process lock, file permission check, or post-connect identity comparison is a SQLite VFS;
- Linux OFD-lock probe results implement SQLite's complete locking protocol;
- a Python `sqlite3.connect(path)` call can be made handle-bound by passing an already-open file descriptor;
- WAL sidecars are protected merely because the main database file was validated.

## 3. Candidate architecture

### Preferred candidate for a prototype: native SQLite VFS

Prototype a small native VFS registered with the same SQLite library instance used by the application. The VFS owns the OS file-open operation and must not delegate the security-critical open to a second pathname-based open after validation.

The VFS must implement or correctly delegate the complete SQLite VFS contract, including:
- `xOpen`, `xDelete`, `xAccess`, `xFullPathname`;
- `xLock`, `xUnlock`, `xCheckReservedLock`;
- `xFileControl`, `xSectorSize`, `xDeviceCharacteristics`;
- `xShmMap`, `xShmLock`, `xShmBarrier`, `xShmUnmap` for WAL;
- dynamic loading, randomness, sleep, time and system-call hooks as required by the selected SQLite build.

The implementation must bind each opened SQLite file object to a validated OS handle/file identity and use that handle for subsequent reads, writes, syncs, size queries and locking. It must not validate one file and then ask SQLite's default VFS to reopen the original path.

### Alternative to evaluate: APSW VFS integration

APSW exposes the SQLite VFS callbacks to Python. Its VFS API permits overriding `xOpen`; its `VFSFile` helper can also inherit from a registered base VFS. That distinction is security-critical:

- A subclass that delegates file I/O to the default VFS or constructs the default `VFSFile` for the supplied pathname has not achieved handle-bound opening.
- A hardened implementation must open the target itself relative to a trusted directory handle, retain the resulting OS handle, and implement every file operation against that retained handle.
- It must also implement or securely provide SQLite locking, WAL shared-memory methods, sidecar creation/deletion, temporary-file handling and crash recovery. No callback may fall through to a path-based default implementation for protected files.
- Python-level callbacks add interpreter/runtime and packaging complexity; they do not make the OS handle safe by themselves. The complete implementation needs code review, stress testing and native adversarial tests.

APSW's VFS API may be a useful prototype route, but do not assume its base-VFS inheritance is safe for this threat model. A proof-of-concept must demonstrate, with OS file-identity tracing, that the default VFS is never asked to reopen a protected database or sidecar by pathname.

There is also a library-integration decision: APSW PyPI wheels bundle their own SQLite library, while CPython's `sqlite3` uses its linked SQLite runtime. The APSW and stdlib connections must not be casually mixed against the same live database in one process; APSW documents platform-specific hazards for multiple SQLite libraries. A production migration must route every connection, migration, backup, audit store, scheduler, workflow and test tool through one selected SQLite library/VFS boundary, or prove an explicitly supported interoperability model.

### Rejected shortcut

Do not replace `sqlite3.connect(path)` with an APSW or wrapper call and declare the issue fixed without proving that all database and sidecar opens are performed through the hardened VFS and that SQLite locking semantics remain correct.

## 4. Platform-specific path and handle requirements

### Linux

- Resolve beneath a trusted directory descriptor, preferably with `openat2` and suitable `RESOLVE_BENEATH`, `RESOLVE_NO_SYMLINKS`, and `RESOLVE_NO_MAGICLINKS` constraints where supported.
- Define a reviewed fallback using directory-FD-relative operations and `O_NOFOLLOW`; fail closed if the fallback cannot provide the configured security contract.
- Retain and use the opened descriptors; verify identities with `fstat`.
- Implement correct byte-range/advisory locking and WAL shared-memory semantics. OFD locks alone do not establish VFS correctness.

### macOS

- Resolve from trusted directory descriptors and reject symlink traversal at every relevant component.
- Retain file descriptors and use descriptor-based operations for database I/O.
- Implement and test SQLite locking and WAL shared-memory behavior using supported Darwin primitives.
- Do not assume Linux `openat2` semantics exist. Unsupported path guarantees must fail closed.

### Windows

- Open each component using handle-relative/reparse-aware logic where available; inspect reparse-point metadata and reject unexpected reparse traversal.
- Retain native handles and use handle-based I/O.
- Specify sharing modes and file identity checks for volume/file identifiers.
- Implement SQLite locking and WAL shared-memory coordination across processes.
- Do not treat a Windows Job Object or directory ACL alone as protection against a hostile process with the same service identity.

## 5. Sidecar and directory model

The VFS security boundary covers the trusted directory and all relevant names/handles, not just the main database:
- main database file;
- rollback journal and hot-journal recovery;
- WAL file;
- WAL shared-memory file;
- temporary files SQLite may create;
- deletion and cleanup paths;
- ancestor directory traversal and directory replacement.

Every sidecar open/create/delete must be performed relative to the validated directory identity and must reject symlink/reparse-point substitution. The VFS must not follow a sidecar name into an attacker-controlled directory.

## 6. Python integration

The application currently uses Python's standard `sqlite3` API. A native VFS must be registered with the exact SQLite library used by the connection. Before selecting an implementation, prove:
1. how the VFS is compiled and packaged for CPython 3.13 on Linux, Windows and macOS;
2. how the registration is linked to the SQLite library used by the Python connection;
3. how the application selects the VFS explicitly and refuses default-VFS fallback;
4. how wheel/installer provenance and ABI compatibility are verified;
5. how connection pooling, backup, migration and test tools use the same security boundary.

Do not rely on runtime extension loading unless it is explicitly enabled, signed/verified, and included in the threat model. Prefer a controlled build/link strategy with a reproducible artifact.

## 7. Required deterministic adversarial tests

Tests must coordinate attacker and victim processes with explicit barriers/hooks; probabilistic race loops are supplemental only.

1. Replace the final database component after directory validation but before SQLite open.
2. Rename/swap an ancestor directory at the same boundary.
3. Replace a component with a symlink (POSIX) or reparse point (Windows).
4. Attempt to pre-create or redirect journal, WAL and shared-memory sidecars.
5. Race database creation and first initialization.
6. Race `xDelete` and recovery cleanup.
7. Run rollback-journal and WAL modes.
8. Exercise multiple connections in one process and multiple processes.
9. Exercise fork behavior where supported and explicitly test unsupported fork use.
10. Kill the process during write, checkpoint, journal recovery and sidecar cleanup.
11. Verify the attacker's decoy target is never opened, initialized, modified or left with Sentinel artifacts.
12. Verify locks, crash recovery and database integrity after each adversarial run.

Tests must record OS file identities and relevant open/create/rename operations so the evidence demonstrates what was opened, not merely that an exception was eventually raised.

## 8. Acceptance gates

- [ ] Architecture review selects native VFS or a demonstrably equivalent handle-bound design.
- [ ] Prototype proves all database and sidecar operations use retained validated handles.
- [ ] SQLite VFS conformance and locking behavior reviewed against the SQLite version shipped.
- [ ] Linux native adversarial suite passes.
- [ ] Windows native adversarial suite passes, including reparse-point cases.
- [ ] macOS native adversarial suite passes.
- [ ] WAL, rollback journal, multi-process, crash and recovery matrix passes.
- [ ] Ruff, MyPy, full pytest, Bandit, dependency audit and CodeQL pass.
- [ ] Packaging tests prove production never silently falls back to the default pathname VFS.
- [ ] Threat model, production storage guide, support matrix and readiness audit updated with actual evidence.
- [ ] Independent security review signs off on the implementation and limitations.

## 9. Fail-closed rollout

Until the acceptance gates are met, Sentinel must not claim hostile same-account SQLite pathname-race resistance. Production deployments may use the documented dedicated service-account and protected-directory mitigations as defense-in-depth, but those mitigations do not satisfy the P0 same-account race requirement.

When the hardened VFS is unavailable, incompatible, cannot be loaded, or cannot validate its platform contract, the production storage backend must refuse to start rather than silently use the default pathname-based SQLite VFS.

## 10. Next engineering steps

1. Build a minimal native VFS proof-of-concept for one platform and one SQLite mode.
2. Demonstrate retained-handle I/O and deterministic final-component substitution resistance.
3. Add WAL and rollback-journal behavior before broadening platform support.
4. Validate the Python/SQLite linkage and packaging model.
5. Port the implementation to remaining platforms only after the first platform's VFS contract and tests are reviewed.
6. Keep issue #26 open until every applicable acceptance gate has evidence.
