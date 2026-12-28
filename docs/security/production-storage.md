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
