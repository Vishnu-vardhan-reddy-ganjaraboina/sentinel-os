# Secure Workflows and Scheduler

The production runtime exposes `SecureWorkflowRuntimeService` as the `workflows`
Kernel service and `SecureSchedulerRuntimeService` as `scheduler`. These services
are composed by `RuntimeComposer`, `Application`, and `SystemFactory`, sharing the
runtime's `SecurityService`, `ActionPolicy`, SQLite audit database, and
`ExecutionRuntimeService`.

## Workflow definition and execution

A `WorkflowSpec` contains only a stable ID, version, and immutable `WorkflowStep`
values. A step names a registered `TaskOperation`, captures its exact version, and
stores its input as canonical immutable `TaskInput` bytes. Definitions cannot carry
callbacks, import paths, or serialized executable code. The authenticated owner is
bound when the owner registers the definition.

The service resolves the session token for registration, submission, cancellation,
resume, and state access. Registration and workflow submission require explicit
`WORKFLOW` policy rules. Before each step, the service authorizes a
`workflow:step@1` action containing the workflow fingerprint, operation ID and
version, step resource, origin, and exact immutable input; it issues and consumes
one admission receipt. It then submits that same snapshot through the registered
Task operation. Task execution performs its own fresh `TASK` authorization,
permission recheck, receipt consumption, and audit. No step can call a workflow
callback directly.

High-risk workflow steps can use `request_step_approval()` and pass the returned
action-bound approval in `submit(..., approvals=...)` or `resume()`. If approval is
missing or expired, the run waits before that step and can resume from its saved
completed-step count. A separate high-risk `TASK` rule still requires a Task
approval; the Task boundary remains fail closed.

Run state, completed-step count, and metadata-only history are stored in tables in
the same SQLite file as the action audit recorder. Workflow arguments and results
are not copied into workflow storage. After restart, owners must register the exact
same workflow version and fingerprint again before resuming it. Queued or running
runs found during recovery become `uncertain`; they are never automatically
replayed.

## Scheduled execution

Schedules contain a workflow ID, version, fingerprint, owner ID, interval, expiry,
and next due time. They contain no callback and persist no session token or raw
workflow arguments. Schedule creation and mutations require explicit `SCHEDULE`
rules. At trigger time, the scheduler resolves the current owner session, checks
the schedule and workflow binding, obtains a fresh schedule admission, and starts
a prepared workflow run. Every workflow step then receives its own workflow and
Task policy decisions.

An occurrence ID is derived from the schedule ID and its scheduled due time and is
unique in SQLite. Workers first claim an occurrence, prepare a run without
dispatching it, and atomically bind that run to the still-active schedule before
dispatch. Cancellation marks claimed work cancelled and running work for
cancellation; it signals the bound workflow so later steps stop. A callback already
running cannot be forcibly interrupted by Python thread cancellation, so that
current step may finish. Shutdown waits for workflow service execution to stop
dispatching later steps.

Missed intervals are recorded as skipped occurrences; the scheduler does not
silently catch up by re-running them. An occurrence with an uncertain running
state is never retried after restart. Schedules are marked `needs_rebind` on
restart because bearer tokens are process-local. The owner must register the same
workflow definition and call `rebind()` with a fresh session. A changed workflow
fingerprint cannot be rebound to an existing schedule.

High-risk scheduled triggers can request approval for the exact occurrence using
`occurrence_action()`. A pending occurrence can resume with fresh schedule
approval and, where required, per-step workflow approvals. Approval references
are consumed once and are not stored in schedule records.

## Policy configuration

Production must configure exact rules for each registered Task operation and the
workflow/schedule operations it uses. There is no implicit allow rule. For
example, a deployment needs rules for `workflow:create@1`, `workflow:submit@1`,
`workflow:step@1`, `schedule:create@1`, `schedule:trigger@1`, and any schedule
management operations it exposes, plus `task:<operation-id>@<version>` for each
registered operation. Rules should use narrow resource matches, explicit
permissions and argument schemas. High-risk and critical rules require the
configured trusted approval provider; production boot already enforces durable
SQLite auditing and its approval-provider requirements.

The older `BaseWorkflow`/`WorkflowManager`/`AutomationService` and callback-based
`sentinel.infrastructure.scheduler.Scheduler` remain for trusted legacy and
in-process maintenance code. They are not composed into the normal Application or
SystemFactory runtime and are not substitutes for these authenticated services.
Code that registers or executes their callbacks must be treated as trusted host
code; do not expose those APIs to model output, plugins, or untrusted callers.
