# Legacy Operational Database Migration

## Purpose

This runbook describes how to move legacy workflow and scheduler tables
out of the action audit SQLite database.

The migration has four operations:

1. `inspect` — inspect the source database and report row counts.
2. `copy` — copy workflow and scheduler data into separate databases.
3. `verify` — verify destination data against the source.
4. `finalize` — create and verify a complete source backup, then remove
   the five legacy operational tables.

**Finalization is destructive.** Do not run it until both destinations
have been verified and removal has been explicitly approved.

## Tables and destinations

| Destination | Tables |
|---|---|
| Workflow database | `secure_workflows`, `workflow_runs`, `workflow_history` |
| Scheduler database | `secure_schedules`, `scheduled_occurrences` |

Only these five operational tables are migration targets.

The source database's `action_audit`, `control_audit_events`, and
unrelated tables must be retained.

## Requirements and preparation

Before starting:

- Schedule an appropriate maintenance window.
- Prevent application processes from changing the source and destination
  databases during migration.
- Confirm the exact source and destination paths with the database owner.
- Ensure sufficient permissions and disk space.
- Choose a backup path that does not already exist.
- Keep all database paths distinct; do not use symlinks or alternate
  paths resolving to the same database file.
- Preserve the backup in an access-controlled location.

Run the commands from the repository root.

## Command interface

Display available commands:

```powershell
python -m sentinel.migrations.legacy_operational --help
```

### 1. Inspect the source

```powershell
python -m sentinel.migrations.legacy_operational inspect --source "C:\path\to\action-audit.db"
```

Review the reported tables and row counts. Resolve unexpected conditions before continuing.

### 2. Copy operational data

```powershell
python -m sentinel.migrations.legacy_operational copy --source "C:\path\to\action-audit.db" --workflow-database "C:\path\to\workflow.db" --scheduler-database "C:\path\to\scheduler.db"
```

Existing destinations are verified rather than overwritten. Stop if verification fails.

### 3. Verify both destinations

```powershell
python -m sentinel.migrations.legacy_operational verify --source "C:\path\to\action-audit.db" --workflow-database "C:\path\to\workflow.db" --scheduler-database "C:\path\to\scheduler.db"
```

Proceed only when verification succeeds for both destinations.

### 4. Finalize removal of legacy tables

**WARNING: This operation removes the five legacy operational tables from the source database.**

Obtain explicit database-owner approval before running this command. Confirm that the copy and verify operations succeeded for both destinations.

Choose a new backup path that does not already exist. The utility creates the backup exclusively and refuses to overwrite an existing path.

```powershell
python -m sentinel.migrations.legacy_operational finalize --source "C:\path\to\action-audit.db" --workflow-database "C:\path\to\workflow.db" --scheduler-database "C:\path\to\scheduler.db" --backup "C:\path\to\action-audit-pre-migration-backup.db" --confirm-drop-legacy-tables
```

Finalization revalidates the backup, destination data and source dependencies before dropping only the five migration-target tables. It checks that no operational tables remain and, when action_audit exists, that its rows match the backup.

Destination databases are committed first; the source database is committed last. SQLite cannot provide one atomic commit across these independent database files. If a destination commit fails, an earlier destination may already contain a verified copy while the source transaction is rolled back and its legacy tables remain.

Retain the verified backup even after successful finalization.

## Recovery and failure handling

### Copy or verification failure

- The source database is opened read-only by inspect, copy and verify.
- Do not manually delete or overwrite destination databases after a failure.
- Inspect the error and destination state. Rerun verification before attempting another copy.
- A destination may already contain a committed copy if a later destination operation fails.

### Finalization failure

- Do not assume that every database is unchanged.
- Preserve the backup and both destination databases.
- Inspect the source and verify both destinations before deciding whether to retry.
- Confirm that the legacy source tables remain before retrying finalization.
- Use a new backup path for a retry; the utility does not overwrite an existing backup.
- Never manually drop the legacy tables as a recovery shortcut.

## Post-migration checks

After successful finalization:

- Confirm the five legacy operational tables are absent from the source.
- Confirm action_audit, control_audit_events and unrelated source tables remain.
- Confirm workflow and scheduler applications use their respective destination databases.
- Run the application's relevant workflow, scheduler and audit checks.
- Retain the verified source backup in its approved access-controlled location.
- Record the approval, database paths, backup location, execution result and any recovery actions.
