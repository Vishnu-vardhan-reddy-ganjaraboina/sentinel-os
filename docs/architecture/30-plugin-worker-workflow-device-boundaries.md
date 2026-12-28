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
`execution.worker.bubblewrap` are validated at composition. Bubblewrap additionally
requires `execution.worker.workspace_parent`, an existing directory writable only
by the Sentinel service account. Bubblewrap rejects `execution.worker.cwd`; each
execution receives a new empty private child directory under `workspace_parent`.
The generated directory is included in the policy-bound working-directory
snapshot and is removed after execution. If process termination cannot be
confirmed, the directory is retained and its location is reported for operator
investigation. Process-only workers retain the existing `cwd` behavior.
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
view, a writable per-execution empty workspace, a private `/tmp`, and an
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
In-process plugin implementations still execute with host process privileges
and remain trusted-code interfaces. The secure isolated registration path
requires an out-of-band host trust record binding plugin ID, version, exact
lifecycle callable references, and SHA-256 source digests. The worker verifies
the entry module bytes and executes those exact bytes after policy admission.
Optional host `dependency_hashes` are policy-bound and checked against the
Python source bytes loaded by the worker. This does not cover arbitrary dynamic
imports, unpinned imports, package resources, native extensions, or external
executables, nor package data selected at runtime; these remain part of the
trusted host environment. Filesystem replacement outside the verified source
loader is also outside this integrity boundary. A digest does not establish
publisher identity. Permission
declarations do not grant permissions. A separate SQLite plugin state store
persists data-only registration metadata and revocations. Startup revalidates
records against host trust and restores accepted plugins inactive without
replaying hooks. Revocation blocks new admissions; an already admitted
synchronous lifecycle hook or typed operation may finish. Typed operations are separately
host-pinned and dispatched through ActionPolicy, one-use worker permits, and
input/output JSON schemas. Workflow steps and scheduler occurrences carry only
registered plugin operation references and use that same dispatcher with
fresh admission. Workflow cancellation is propagated to the worker process;
since side effects may already have occurred, cancellation after launch is
recorded as uncertain. The secure isolated path remains process separation,
not complete OS containment.

## Workflow, scheduler, and device status

Secure workflow and scheduler services admit declarative steps through
ActionPolicy and route plugin steps through the typed plugin dispatcher. This
does not secure the legacy callback-based AutomationService. Device discovery
is not authenticated enrollment, and no cross-device synchronization protocol
is implemented here. Model-originated operation submission is not exposed by
the plugin service. External plugin side effects cannot be rolled back, and a
running operation can only be stopped by terminating its worker process; the
runtime reports that outcome as uncertain when launch may have occurred.
