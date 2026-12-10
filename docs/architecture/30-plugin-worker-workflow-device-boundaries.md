# Plugin, worker, workflow, and device execution status

## Isolated worker admission

`IsolatedWorker` now requires an injected `ActionPolicy` and an explicit
registered `SecurityIdentity` for every public launch. Its public operation is
fixed to `worker:execute@1`; a rule must match the exact allowlisted callable
resource and the normalized invocation. The action snapshot also binds the
timeout, canonical Python executable, working directory, resource limits,
containment mode, environment variable names, and a digest of the captured
environment values. Execution reconstructs the callback arguments from the
policy snapshot. A consumed receipt cannot be reused after denial, launch
failure, timeout, or execution.

The parent forwards only the configured environment allowlist (plus the
Windows startup variables Sentinel requires). It sanitizes callback errors,
limits worker protocol output, and records policy admission, start, and outcome
events. A plugin hook may use the private worker adapter for a versioned
operation; its ActionRule should constrain the callback resource and the
plugin name, version, and hook in the invocation schema. Approval remains
action-bound through the same ActionPolicy.

`RuntimeComposer` now places one worker on the normal `ExecutionRuntimeService`
path and injects the runtime's exact ActionPolicy. The worker starts with an
empty callable-module allowlist unless `execution.worker.allowed_modules` is
configured. `execution.worker.limits`, `execution.worker.cwd`,
`execution.worker.environment_allowlist`,
`execution.worker.terminate_grace_seconds`, and
`execution.worker.bubblewrap` are validated at composition. A worker ActionRule
must still be explicitly included in `security.action_policy.rules`; there is
no production default rule. `Application` and `System.runtime` expose the same
policy, durable audit recorder, approval verifier, and session-backed identity
resolver. The resolver accepts an authenticated session token and returns no
identity for invalid, expired, or revoked sessions. It never creates a default
principal.

This worker is not a complete sandbox. On Windows, Job Objects enforce
memory/time and active-process limits, but do not provide filesystem, network,
or credential isolation. On POSIX, the worker applies resource limits and
process-group cleanup. Optional Linux Bubblewrap mode uses a read-only root
view, a writable configured working directory, a private `/tmp`, and an
unshared network namespace; it does not hide all host filesystem contents or
change the worker's user credentials. Filesystem, credential, and process
privilege containment require an external OS policy when these boundaries are
required. Process isolation alone is not a security sandbox.

## Plugin status

`IsolatedPlugin` can route lifecycle hooks through the worker. Construction
requires the shared ActionPolicy and an explicit owner identity; lifecycle
calls must present that exact identity. `PluginManager`, `PluginService`, and
the loader pass `ActionOrigin` through the lifecycle call; model-origin worker
operations are denied by ActionPolicy even if a matching worker rule exists.
Hook policy operation names include plugin name, hook, and version. A trusted
rule must narrow the callback and arguments. Existing callers default to
`ActionOrigin.USER`; integrations handling model-proposed lifecycle actions
must explicitly pass `ActionOrigin.MODEL` so the boundary can reject them.
In-process plugin implementations still execute with host process privileges.
Plugin registration does not yet verify package signatures or source
integrity, declare a permission manifest, or enforce ActionPolicy for all
in-process plugin callbacks. Plugin isolation and registration are not
complete.

## Workflow, scheduler, and device status

The existing workflow, scheduler, and device APIs do not yet share the
ActionPolicy admission contract. Their managers and direct callback surfaces
remain outside this stage's verified worker boundary. Device discovery is not
authenticated enrollment, and no cross-device synchronization protocol is
implemented here. Do not use these APIs for protected effects until their
identity, ownership, approval, replay, and persistent audit paths are wired.
