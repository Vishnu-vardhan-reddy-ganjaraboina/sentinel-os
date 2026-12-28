# Memory Maintenance Authorization Contracts

This increment introduces authorization contracts only. It does not execute
backup, restore, compaction, retention, migration, export, import, or clear
operations. Existing `MemoryLifecycle` static methods remain low-level trusted
primitives and must not be exposed directly to users or plugins.

## Operation identifiers

`MemoryMaintenanceOperation` defines stable policy operation names under the
`memory.maintenance.*` namespace.

- Database-wide operations: backup, restore, compaction, retention, migration,
  and system-memory clearing.
- Owner-scoped operations: export and import.

Database-wide operations require an active session whose exact registered
identity has the `ADMIN` or `SYSTEM` role. Owner export/import are restricted
to the authenticated identity's own owner namespace.

## Policy integration

`MemoryMaintenanceAuthorizer` requires an `ActionPolicy` backed by a
`SecurityManager`. The action is represented as a `WORKFLOW` action with a
stable operation name and a `memory:` resource. The configured `ActionRule`
controls the required permission and risk. High- and critical-risk rules use
the existing one-time approval verifier. Policy decisions are recorded by the
configured action audit recorder; arguments and memory contents are not
included in audit events.

A deployment must configure explicit rules for every operation it intends to
allow. No implicit rules are created by this module.

## Security boundary and remaining work

This authorizer is a trusted in-process contract, not an operating-system
sandbox. Do not pass it, the underlying memory manager, storage backends, or
lifecycle primitives to untrusted plugins. The next implementation increment
must route each maintenance side effect through this authorizer and record a
separate outcome event. Restore must use staging and refuse overwrite by
default; export/import must validate ownership at the serialized-record level.
