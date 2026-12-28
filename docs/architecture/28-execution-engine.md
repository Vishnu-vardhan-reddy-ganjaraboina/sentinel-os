# Task execution security

Task callbacks must be explicitly registered as `TaskOperation` values when an
`ExecutionService`, `ExecutionRuntimeService`, `RuntimeComposer`, or
`Application` is composed. Each registration supplies a stable operation ID,
version, and exact callback object. A matching `ActionRule` must authorize the
operation and its task resource prefix. There is no callback-name fallback.

`DefaultExecutor.submit()` accepts only callbacks that match exactly one
registered operation. Use `submit_operation(operation_id, ...)` when one
callback has multiple registrations. `Task.execute()` is retained as a
fail-closed compatibility method and raises `PermissionError`; callers must
use `ExecutionService.execute_task()` or the executor's protected dispatch.

`Task` is a frozen task-definition value. Direct construction accepts immutable
scalar positional arguments. Structured JSON arguments, keyword arguments and
metadata must be supplied through `TaskInput`, backed by immutable canonical
JSON bytes. The strict data model supports null, booleans, finite numbers,
strings, lists, and string-keyed dictionaries; arbitrary Python objects and
caller-owned mutable containers are rejected at the Task boundary. An
operation's `ActionRule.argument_schema` can further restrict the data. The
callback receives fresh values rebuilt from the immutable,
policy-fingerprinted snapshot. No pickle or implicit object serialization is
used.

Queued submission is only a pending intent. The worker checks expiry and
current permission, consumes any required approval, issues and consumes a
one-use receipt, records admission audit, and atomically changes the task from
pending to running before invoking the registered callback. Admission auditing
runs outside the executor state lock and records `admission_authorized`; the
task is reported as admitted only after the synchronized pending-to-running
transition commits. Cancellation accepted before that transition prevents the
callback. Once running, cancellation returns false; arbitrary Python threads
cannot be safely force-stopped. Shutdown cancels pending work and waits for
already-running callbacks.

`Task.timeout` is a soft elapsed-time limit. The executor reports
`timeout_exceeded` after a callback returns; it cannot stop side effects while
the callback is still running. Queued work has a separate finite TTL.

Task operations declare a result policy. `TaskResultPolicy.NONE` is the
default and discards callback return values; synchronous execution returns
`None`, and no result is retained in task context. An operation may opt into
`TaskResultPolicy.OWNER_JSON`, which validates the callback result with the
strict JSON codec, returns a reconstructed JSON value to the invoking
identity, and retains the same immutable JSON snapshot for owner-only context
retrieval. A non-JSON result is never returned or retained and raises
`TaskResultDisclosureError` after the callback has completed. JSON validation
does not detect credentials or other sensitive values. Operation owners must
decide whether their output is safe for the invoking identity and context.

Migration: operations whose callers rely on synchronous results or stored
context results must register with
`result_policy=TaskResultPolicy.OWNER_JSON`. All other operations should use
the default `NONE` policy. This changes registrations that previously
returned arbitrary Python objects implicitly. Strict `ActionRule`
argument schemas must also account for the fingerprinted `created_at` and
`result_policy` fields added to task proposals.

The service exposes task-management and execution facades rather than the
worker executor or raw process manager. They support execution, submission,
owner-scoped context access, cancellation, process operations, and stats, but
do not expose worker dispatch or subsystem-wide shutdown through supported
APIs. Only the owning Kernel lifecycle path supplies the opaque lifecycle
authority required to stop shared execution; `Application.shutdown()` retains
this owner role. The in-memory executor retains at most 1,024
terminal task records by default; older terminal IDs return `None` from
context lookup. Active queued or running records are never evicted. Eviction
clears retained results, metadata, identity, approval, and invocation
references. This policy does not provide durable task history.

`IsolatedWorker` starts with a restricted environment rather than copying all
parent variables. On Windows it forwards only the process variables needed
for child startup (`SYSTEMROOT`, `WINDIR`, `TEMP`, and `TMP`) plus names
explicitly listed by the trusted worker configuration. On POSIX it forwards
no ambient variables; Sentinel's resource-limit settings are added separately.
The allowlist controls environment disclosure only. Worker code still runs
with the same user account and may access that account's filesystem, network,
and process privileges unless an external OS policy such as the opt-in Linux
Bubblewrap profile constrains those resources.

The facades protect ordinary callers through supported APIs. Python object
privacy does not contain hostile code with unrestricted access in the same
process; registered callbacks, application composition, and callers holding
the administrative Kernel remain trusted. Directly constructed
`ExecutionService` instances have no lifecycle authority by default and cannot
be shut down through the ordinary service API unless an owner explicitly
supplies one. `Application.start()` and `Application.kernel` now return a
read-only Kernel inspection view; `Application.bootstrap` exposes service
metadata only. Application lifecycle remains controlled by
`Application.shutdown()`, while system composition retains its internal
Kernel creation path. Consumers that previously called Kernel or Bootstrap
mutation methods through these application accessors must use the owning
application lifecycle API or compose their own Kernel/Bootstrap. `Task`
mutability is intentionally removed; callers must build a new value to change
an invocation.

Task lookup, status, result, exception, and cancellation operations require
the owning `SecurityIdentity`. Context results are immutable snapshots allowed
by the operation's result policy. Exception views contain
only the exception type and a generic message, without traceback or original
message data. Synchronous `execute_task()` returns only a validated JSON value
when the operation explicitly permits owner disclosure; otherwise it returns
`None`.

The default audit recorder remains an injected policy dependency. This task
hardening does not establish durable audit storage or secure other Sentinel
execution subsystems.
# Task input and admission lifecycle

Structured task arguments and metadata use `TaskInput`, an immutable canonical
UTF-8 JSON byte representation with the shape `{"args": [], "kwargs": {},
"metadata": {}}`. Direct `Task` construction continues to support immutable
scalar positional arguments. Mutable containers and direct keyword/metadata
maps are rejected; queued structured calls should use
`submit_input(operation_id, TaskInput(...))`. This is a migration from the
older API that accepted arbitrary nested Python containers. Task callbacks
receive freshly reconstructed values from the authorized snapshot.

The executor bounds queued plus running work using `max_active_tasks` (default
1024). It raises `TaskCapacityExceededError` when full and never silently
drops pending tasks. Terminal record retention remains a separate limit and
does not bound total history or external result storage.

Task admission consumes the receipt before calling the configured audit
recorder. The recorder runs without the SecurityManager and executor state
locks; audit failure burns the receipt and prevents callback execution. The
linearization point is the final permission check under SecurityManager's
lock together with the executor's atomic `PENDING` to `RUNNING` transition.
Permission revocation that wins before this point prevents execution; a
revocation after it does not cancel an already admitted callback.

Kernel shutdown releases lifecycle bindings only for services that have
successfully stopped or completed startup rollback. Kernel registration rolls
back the registry entry if binding fails. The stopped service graph can then
be registered under a new Kernel authority.
