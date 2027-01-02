# Production Storage Configuration

Production composition requires `runtime.environment: production`.

Production memory must use encrypted SQLite and a key provisioned in the operating
system credential store. Example configuration:

```yaml
runtime:
  environment: production
  data_directory: /absolute/path/to/sentinel-data

memory:
  backend: encrypted_sqlite
  database_path: data/sentinel-memory.sqlite3
  keyring_service: sentinel-os-memory-v1
  keyring_username: default

workflow:
  database_path: data/sentinel-workflows.sqlite3

scheduler:
  database_path: data/sentinel-scheduler.sqlite3
```

The memory encryption key is not stored in YAML, environment variables, or the
SQLite database. Provision it with:

```powershell
python scripts/provision_memory_key.py
```

The provisioning script refuses to overwrite an existing key. Back up the
credential through an approved OS keyring recovery process before relying on the
memory database. If the key is lost, encrypted memory cannot be recovered.

Workflow and scheduler databases are separate from the security action-audit
store. If an older installation has workflow or scheduler tables inside the
security audit database, startup fails closed and requests a verified migration;
it does not silently ignore or delete those records. A migration utility is still
required before upgrading such an installation.

The default development profile remains non-production and can use in-memory
memory. Do not copy development configuration into a production deployment.

## Database directory protection

The current SQLite path checks are defense-in-depth; they do not prevent a
same-account process from replacing a database path between validation and
SQLite's own open. Until a secure VFS or equivalent handle-bound implementation
is deployed and tested, production database directories must be protected by
the operating system:

- Run Sentinel under a dedicated, non-administrator service account. Do not
  share that account with interactive users or plugin processes.
- On Windows, provision the data directory with an ACL granting modify access
  only to the Sentinel service identity and trusted administrators. Remove
  inherited write/modify grants for untrusted users and groups. Keep the
  directory outside user-writable locations such as Downloads, Desktop, or
  shared temporary directories.
- On Linux and macOS, use a dedicated service-owned directory with restrictive
  ownership and permissions (normally mode `0700`), and ensure untrusted
  principals cannot rename or replace any ancestor directory component.
- Keep backups, exports, and SQLite sidecar files under the same protection.
  Do not place WAL or journal files in a shared or temporary directory.
- Do not run untrusted plugins under the same OS identity as the Sentinel
  storage process. Application-level plugin permissions do not isolate files
  from processes sharing the same account.

These measures reduce exposure to other local accounts. They do not protect
against a malicious process already running with the Sentinel service identity
or an administrator/root-equivalent attacker. The native VFS acceptance tests
remain required before claiming resistance to hostile same-account path races.
