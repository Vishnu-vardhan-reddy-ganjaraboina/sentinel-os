# Memory access mode hardening

## Decision

The composed Sentinel runtime is secure by default. `RuntimeComposer` defaults to
`MemoryAccessMode.SECURE`, which disables unscoped system-memory operations and
requires a validated `SecuritySession` for application-facing orchestration.

A single-user, offline installation can explicitly opt into
`MemoryAccessMode.LOCAL_ONLY`. This mode permits the legacy unscoped system-memory
API and sessionless orchestration. It is intended only for a trusted local process,
not a multi-user or remotely reachable deployment.

## API behavior

- `MemoryService` constructed directly remains `LOCAL_ONLY` by default for legacy
  low-level/test compatibility. Runtime composition upgrades injected services to
  the selected mode; secure services cannot be downgraded to local-only.
- In `SECURE` mode, unscoped CRUD/search/list/count operations and the raw manager
  accessor raise `PermissionError`.
- User data is accessed through `*_for_session` APIs, which validate the exact
  active session and derive the owner ID from its identity.
- `MemoryRuntimeService` exposes matching session-scoped wrappers.
- `OrchestrationManager(require_session=True)` rejects execution without a live
  session. `RuntimeComposer` enables this automatically in secure mode.
- Trusted lifecycle composition continues to use the private manager accessor.

## Explicit local-only configuration

```python
from sentinel.memory.access import MemoryAccessMode
from sentinel.runtime import RuntimeComposer

runtime = RuntimeComposer(
    memory_access_mode=MemoryAccessMode.LOCAL_ONLY,
).compose()
```

## Security limitations

This is an application API boundary, not a Python sandbox. Code executing inside
the same interpreter can introspect private attributes or call private methods.
Untrusted plugins must remain out-of-process and must not receive memory service,
manager, store, backend, or lifecycle objects.

Backup, restore, export, and compaction remain low-level maintenance utilities.
They must only be invoked by a trusted maintenance workflow with explicit
operator authorization and audit recording. This update does not claim to add
that maintenance authorization layer or production security certification.
