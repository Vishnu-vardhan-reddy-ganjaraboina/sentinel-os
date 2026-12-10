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

Production authentication requires explicit, non-empty
`security.action_policy.rules`. Startup fails if the rules are missing, TLS is
disabled, the durable audit database cannot be constructed, or a high-risk
policy does not use the composed approval service. There is no production
allow-all or in-memory fallback. The default audit path is
`data/action-audit.sqlite3`; set `security.action_policy.audit_database` to an
absolute path or a path rooted in the service's controlled working directory.
Restrict filesystem access to this database and its parent directory.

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

## Action audit

The normal authenticated `SystemFactory` composition connects one
`SQLiteActionAuditRecorder` to `SecurityService`, `ActionPolicy`, and
`SQLiteApprovalService`. Authentication, session, authorization, approval,
admission, execution-start, and outcome events use action/request correlation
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
uniformly integrated. The worker still inherits environment data unless its
explicit worker configuration restricts it, and process isolation does not
provide general filesystem, network, credential, or privilege confinement.
No desktop or cross-device approval experience is implemented. Do not treat
the current application as a general-purpose sandbox.

## TLS and filesystem path configuration

Configuration file paths are interpreted relative to the Sentinel process
working directory. They are not automatically resolved relative to the
directory containing the YAML configuration file. The configuration loader
uses the supplied path from the process working directory.

The same working-directory convention applies to relative paths configured
for the Control Plane TLS certificate (`control_plane.tls.certfile`) and
private key (`control_plane.tls.keyfile`). `SystemFactory` passes these paths
to Python's SSL certificate loader. The application does not currently
resolve them relative to the configuration file or enforce a dedicated
working directory.

The TLS configuration validator checks that enabled TLS has non-empty
certificate and key path strings. Actual certificate loading occurs during
system construction. Deployment operators must ensure that both files exist,
are readable by the Sentinel service account, contain a valid certificate
and corresponding private key, and are maintained securely.

Restrict access to the TLS private key to the Sentinel service account and
other explicitly authorized administrators. Do not commit production private
keys, passwords, or other deployment secrets to source control.

The action audit recorder and approval service expand user-directory
references and resolve their database paths to absolute paths during
construction. Relative database paths are still initially interpreted from
the process working directory. The approval service verifies that its
database path matches the action audit recorder's database path.

For production deployments:

- Prefer absolute paths for TLS certificates and private keys.
- Prefer absolute paths for the action audit database.
- Ensure the Sentinel service starts with an explicitly controlled working
  directory when any relative paths are used.
- Restrict filesystem permissions on TLS private keys, audit databases,
  approval data, and their parent directories.
- Back up the audit and approval database consistently as one SQLite
  database, using the supported backup procedure.

These are deployment requirements; the application does not currently
enforce a universal working-directory policy or validate private-key
filesystem permissions.
