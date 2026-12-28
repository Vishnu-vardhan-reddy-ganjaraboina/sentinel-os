# Privileged Memory Lifecycle Operations

`MemoryMaintenanceService` now provides audited, session-authorized entry points
for SQLite compaction, schema migration, and retention in addition to the
backup/restore entry points.

## Operations

- `compact_database(session, database, approval=...)` requires a system-scoped
  maintenance policy rule and an administrator/system identity. It compacts
  the SQLite database and verifies its integrity and Sentinel `storage` schema.
- `migrate_schema(session, store, approval=...)` runs the idempotent
  `MemoryLifecycle.migrate()` operation for a `PersistentMemoryStore`.
- `apply_retention(session, store, policy, now=..., approval=...)` runs the
  configured retention policy for a `PersistentMemoryStore`.

All three operations authorize through `MemoryMaintenanceAuthorizer` and record
success/failure outcomes through `ActionPolicy`. Policy rules must match the
operation identifier and a `memory:` resource. High/critical risk rules require
an explicit approval according to `ActionPolicy` configuration.

## Operational constraints

- These are privileged, system-scoped operations; they are not user-facing
  owner export/import APIs.
- Compaction should only run while the application has quiesced access to the
  target database. The service cannot prove that no other process or backend
  connection is using the file.
- Schema migration and retention operate through the supplied store. Callers
  must ensure it is the intended system-wide store and coordinate maintenance
  with application lifecycle operations.
- The existing low-level `MemoryLifecycle` methods remain available for trusted
  internal compatibility. They do not independently enforce authorization.
  Do not expose those methods directly to users or plugins.
- Startup migration/retention remains a trusted runtime-initialization path;
  these explicit service methods are for privileged, audited maintenance.

Audit events contain operation metadata and safe outcome labels, not memory
contents, raw database paths, or encryption keys.
