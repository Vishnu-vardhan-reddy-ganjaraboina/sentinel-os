# Memory maintenance: authorized SQLite backup and restore

This increment adds `MemoryMaintenanceService` as the session-authorized entry
point for SQLite backup and restore. It is constructed with a trusted
`MemoryMaintenanceAuthorizer`, which is itself configured with Sentinel's
`ActionPolicy`.

## Operations

- `backup_database(session, database, destination, approval=None)`
- `restore_database(session, backup, destination, approval=None)`

Both operations require an active registered session. The current policy
contract classifies database-wide maintenance as system-scoped and requires an
administrator/system identity. `ActionPolicy` must contain an exact rule for
the operation and `memory:` resource prefix. High/critical rules require an
explicit approval through the configured approval verifier.

## Safety properties

- Destination paths are canonicalized and included in the action fingerprint
  as a SHA-256 digest; raw paths are not written into audit event fields.
- Work is staged in the destination directory, then published with an atomic
  hard-link operation that fails if the destination already exists.
- Existing backup or restore destinations are never overwritten.
- SQLite integrity and the expected `storage(key, value)` table shape are
  checked before publication.
- The exact authorized action is correlated with a completion/failure outcome
  event. Audit outcome failure is surfaced to the caller.
- The restore operation creates a new database file. It does not replace an
  active database or perform an in-place rollback.

## Important boundary limitation

`MemoryLifecycle.backup()` and `MemoryLifecycle.restore()` remain low-level
compatibility primitives used internally by this service and existing trusted
code. They do not independently authenticate or authorize callers. They must
not be exposed directly through user-facing APIs, plugins, or untrusted
extensions. A later compatibility/removal increment should retire these
unscoped entry points after downstream callers have migrated to
`MemoryMaintenanceService`.

This increment does not implement in-place restore, pre-restore snapshots,
export/import, compaction authorization, retention authorization, or migration
authorization. Those operations remain separate work items.


## Owner-scoped memory export and import

The owner-scoped operations are available through `MemoryMaintenanceService`:

- `export_owner(session, store, destination, passphrase=None, approval=None)`
- `import_owner(session, store, source, passphrase=None, approval=None)`

Without a passphrase, the existing version-1 JSON export remains supported. When a
passphrase is supplied, the export is wrapped in a version-2 authenticated
encryption envelope using Fernet with a per-export random salt and
PBKDF2-HMAC-SHA256 (900,000 iterations). The encrypted envelope authenticates
its ciphertext; the inner owner export also retains its SHA-256 structural
integrity check and strict owner/record validation.

The import approval is bound to the exact on-disk encrypted bytes before
decryption. Import remains atomic: owner records and the idempotency receipt are
committed inside one storage transaction. Existing owner memory IDs are never
overwritten. Wrong passphrases, malformed envelopes, tampering, owner mismatch,
duplicate IDs, and failed validation must leave the destination unchanged.

Example:

```python
maintenance.export_owner(
    session, store, "owner-memory.smem", passphrase=export_passphrase
)
maintenance.import_owner(
    session, destination_store, "owner-memory.smem", passphrase=export_passphrase
)
```

Treat the passphrase like a recovery secret. Sentinel does not store it in the
database or export file, and cannot recover an encrypted export if it is lost.
