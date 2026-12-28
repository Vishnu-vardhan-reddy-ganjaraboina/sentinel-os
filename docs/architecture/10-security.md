# Security architecture and operational configuration

## Authentication and identity

`SystemFactory` enables production authentication only when the Control Plane
uses TLS. It creates a `SecurityService` from `SENTINEL_ADMIN_USERNAME` and
`SENTINEL_ADMIN_SECRET` when a service is not injected. Credentials are stored
as salted PBKDF2-HMAC-SHA256 verifiers (600,000 iterations); plaintext secrets
are not retained by the authenticator. The current bootstrap creates one
administrator. Multi-user provisioning and credential rotation are not yet
provided by the Control Plane. The bootstrapped administrator receives the
`CONFIGURE` permission. Once production mode is enabled, identity registration,
permission changes, and security resets require that registered administrator
as an explicit actor; attempted changes are written to the durable audit log
before they are applied.

The transport accepts credentials or a bearer session token over the
configured TLS connection. It discards remote caller identity and caller type,
authenticates the credentials or resolves the session, then creates an
immutable `ControlContext` containing the registered identity, session ID,
and request correlation ID. Principal type is derived from protected roles;
trust level is authenticated only while the identity remains registered with
its owning manager. Identity objects are never serialized. Sessions
are random bearer tokens, stored as SHA-256 digests in memory, expire after a
bounded TTL, and are revoked on logout or identity removal. A restart
invalidates all sessions. Authentication and session events are written to the
configured durable action audit recorder; audit failure denies authentication
or session creation.

Direct in-process execution APIs require the caller to supply the registered
`SecurityIdentity`; they do not infer identity from model output or mutable
metadata. `ActionOrigin.MODEL` remains separate from user and system origins,
and model-originated host command, process, and task execution is rejected.
The authenticated Control Plane currently manages kernel services, sessions,
and approvals; it is not a remote task/capability submission API. Task and
capability execution are available through trusted in-process runtime services
and must receive the same registered identity and policy.

## Production policy and approval

Production authentication requires an explicit action-policy decision. The
normal mode requires non-empty `security.action_policy.rules`. A deliberately
read-only deployment may instead set `security.action_policy.deny_all: true`
and omit `rules`; this creates an empty, audited ActionPolicy that denies every
ActionPolicy-governed operation. It is not an allow-all or an implicit fallback.
The `control_plane.read_only: true` setting additionally restricts the Control
Plane to authenticated `system.status`, `system.health`, `service.list`, and
`service.status` requests; anonymous status access, service lifecycle, session
mutation, and approval commands are denied. This setting requires authentication
and the explicit deny-all policy. Startup also fails if TLS is disabled, the
durable audit database cannot be constructed, or a high-risk allow rule does
not use the composed approval service. The default ActionPolicy audit path is
`data/action-audit.sqlite3`; set
`security.action_policy.audit_database` to an absolute path or a path rooted in
the service's controlled working directory. Control Plane request auditing uses
a separate database, defaulting to `data/control-plane-audit.sqlite3`; set
`control_plane.audit_database` to override it. Both paths use the configured
production data-path resolver. Restrict filesystem access to both databases
and their parent directories.

Example rule shape (replace the operation, resource, schema, permission, and
risk with the exact actions the deployment intends to permit):

```yaml
security:
  action_policy:
    audit_database: data/action-audit.sqlite3
    rules:
      - action_type: capability
        operation: capability:messaging.send
        resource: capability:messaging@1
        risk: high
        permission: execute
        argument_schema:
          type: object
          properties:
            recipient:
              type: string
              maxLength: 254
            message:
              type: string
              maxLength: 2000
          required: [recipient, message]
          additionalProperties: false
          x-approval-display: [recipient]
```

`x-approval-display` is a trusted policy allowlist for scalar fields shown to
approvers. Other proposed arguments are represented as `[REDACTED]`. The full
canonical argument fingerprint is bound to the approval and later execution,
but raw arguments are not persisted in approval or audit rows. Approvers use
the authenticated TLS Control Plane commands `approval.list`, `approval.get`,
and `approval.decide`; only identities with `Permission.APPROVE` can list or
decide, and an action owner cannot approve their own request. The approval
view includes operation, resource, risk, expiry, status, fingerprint, and the
policy-approved argument preview. There is no desktop approval interface.

Approvals have bounded expiry and a durable pending/approved/denied/expired/
consumed/cancelled lifecycle. State transition and corresponding audit event
share one SQLite `BEGIN IMMEDIATE` transaction. Consumption checks principal,
action fingerprint, and policy-rule fingerprint, and only one concurrent
consumer can succeed. High-risk actions fail closed if approval or audit
services are unavailable.

## Process-level control endpoint

The legacy `ControlServer` is a separate loopback TCP endpoint from the
authenticated Kernel Control Plane. Its protocol provides process status,
health, and shutdown-request commands, and it does not provide TLS or caller
authentication. It remains enabled by default for development and existing
`ProcessHost` callers. The CLI disables this endpoint whenever
`runtime.environment` is `production`; production status and health are read
through the TLS-authenticated Kernel Control Plane instead. Remote process
shutdown is intentionally unavailable in this production profile. Stop the
foreground production process with `Ctrl+C` in the console that started it.

This is a local application boundary, not an OS security boundary: a user or
process already running with the same Windows account can generally inspect
or interfere with that account's process and files. Keep the production host
under a dedicated account when stronger local-user isolation is required.

## Control Plane request audit

When production authentication or configured ActionPolicy rules require durable
security auditing, `SystemFactory` wires a SQLite-backed recorder into the
Kernel Control Plane controller. The default database is
`data/control-plane-audit.sqlite3`, independently resolved through the
production data-path resolver. It is intentionally separate from the
ActionPolicy hash-chain database.

Control Plane audit events include the caller, command, outcome, sanitized
request data, and a bounded error description. Sensitive request fields are
redacted before the recorder receives the event. Command response data is not
stored, so session tokens returned by session creation are not copied into
these audit records. The SQLite recorder opens and closes its connection for
each event, avoiding a database handle that must be retained across System
shutdown and restart.

If recording fails, the controller returns the original command outcome with
`audit_error` set. This is post-dispatch reporting and does not roll back a
command that already ran. Effectful operations must continue to rely on the
separate ActionPolicy audit admission checks; the Control Plane request audit
is supplementary evidence, not a transactional side-effect gate.

## Action audit

When authenticated `SystemFactory` composition creates its `ActionPolicy`
from configured rules or the explicit deny-all setting, it passes the same
`SQLiteActionAuditRecorder` instance to `SecurityService`, `ActionPolicy`, and
`SQLiteApprovalService`. A caller-injected `ActionPolicy` retains its supplied
recorder; the factory validates its durable audit database path.
Authentication, session, authorization, approval, admission, execution-start, and outcome events use action/request correlation
IDs where available. The execution boundaries record `execution_started`
before a command/process launch or task/capability callback; failure to write
that event prevents the side effect from starting. Action records contain
identity, operation, resource, action/rule fingerprints, decision, approval
reference, lifecycle phase, and a constrained failure detail. They exclude
passwords, tokens, arbitrary command arguments, and execution output.

Approval state and approval lifecycle events are atomic in the shared SQLite
database. The action audit is a SHA-256 hash chain with serialized SQLite
writes. It detects edits, middle deletion, and reordering. Verified backup and
restore are available. The chain cannot detect suffix truncation or complete
database replacement by an attacker who can rewrite the database and
recompute hashes; use an external trusted checkpoint or signing service for
that threat model. Local SQLite durability is not equivalent to remote,
tamper-proof or immutable storage.

Sessions are process-local, while approval and audit records are durable.
Concurrent processes sharing the same database are serialized by SQLite, but
production should use a single configured service owner and protect database
permissions. Backup and restore must be performed while preserving the
database as one consistent file; the audit recorder's backup API verifies
the copied chain.

## Scope and limits

Command, process, task, and capability execution have ActionPolicy admission
paths. Task and capability APIs bind registered operation identity and
immutable JSON invocation snapshots. Admission receipts are short-lived,
one-use in-process coordination mechanisms, not an operating-system sandbox.
Permission is checked at admission; revocation after that point does not
preempt an already admitted callback or process.

ActionPolicy coverage does not mean all system effects are protected. Plugins,
workflows, devices, scheduler, and arbitrary isolated-worker paths are not
uniformly integrated. The Control Plane read-only setting restricts commands
at that remote boundary; it does not make trusted in-process APIs read-only.
The worker still inherits environment data unless its explicit worker
configuration restricts it, and process isolation does not provide general
filesystem, network, credential, or privilege confinement. No desktop or
cross-device approval experience is implemented. Do not treat the current
application as a general-purpose sandbox.

## TLS and filesystem path configuration

Configuration file paths are interpreted relative to the Sentinel process
working directory. They are not automatically resolved relative to the
directory containing the YAML configuration file. The configuration loader
uses the supplied path from the process working directory.

The same working-directory convention applies to relative paths configured
for the Control Plane TLS certificate (`control_plane.tls.certfile`) and
private key (`control_plane.tls.keyfile`). `SystemFactory` passes the resolved
paths to Python's SSL certificate loader. These paths are not resolved
relative to the configuration file.

When TLS is enabled, `SystemFactory` supports the environment variables
`SENTINEL_CONTROL_PLANE_TLS_CERTFILE` and
`SENTINEL_CONTROL_PLANE_TLS_KEYFILE`. When both are set, they override the
corresponding YAML paths. They must be supplied together; setting only one
causes startup to fail. When neither is set, the YAML paths are used.

The production example uses relative placeholder paths so it is portable
across installations. Deployment operators should normally set both
environment variables to deployment-specific absolute paths. The TLS
configuration validator checks that enabled TLS has non-empty YAML
certificate and key path strings. Actual certificate loading occurs during
system construction. The SSL loader validates that the files can be loaded
and that the certificate and private key correspond. Startup fails if
certificate loading fails.

Both files must exist and be readable by the Sentinel service account.
Maintain the private key securely and never commit production private keys,
passwords, or other deployment secrets to source control.

Restrict access to the TLS private key to the Sentinel service account and
other explicitly authorized administrators. Do not commit production private
keys, passwords, or other deployment secrets to source control.

The action audit recorder and approval service expand user-directory
references and resolve their database paths to absolute paths during
construction. Relative database paths are still initially interpreted from
the process working directory. The approval service verifies that its
database path matches the action audit recorder's database path.

For production deployments:

- Set both TLS environment variables to absolute deployment-specific
  certificate and private-key paths; do not rely on the example relative paths
  for a production installation.
- Prefer absolute paths for the ActionPolicy and Control Plane audit databases.
- Ensure the Sentinel service starts with an explicitly controlled working
  directory when any relative paths are used.
- Restrict filesystem permissions on TLS private keys, audit databases,
  approval data, and their parent directories.
- Back up the audit and approval database consistently as one SQLite
  database, using the supported backup procedure.

These are deployment requirements; the application does not currently
enforce a universal working-directory policy or validate private-key
filesystem permissions.
