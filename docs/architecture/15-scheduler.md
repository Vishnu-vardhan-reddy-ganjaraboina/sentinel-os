# Scheduler subsystem

## Legacy interval scheduler

`sentinel.infrastructure.scheduler.Scheduler` is a Kernel service that runs a daemon thread and invokes registered zero-argument Python callbacks at fixed intervals. Tasks can be added, removed, enabled, disabled, and inspected through snapshot methods. The loop uses a monotonic clock for interval measurement and isolates ordinary callback exceptions so one failing callback does not terminate the scheduler loop.

This callback scheduler is a trusted in-process API. Registering a callback is equivalent to granting that code execution in the Sentinel process. It is not independently authenticated, approval-gated, or an ActionPolicy enforcement boundary.

## Secure persistent scheduler

`SecureSchedulerRuntimeService` is the production-oriented path. It stores schedule records and occurrences in SQLite and refers to secured workflow IDs rather than storing Python callbacks. Each due occurrence is submitted through `SecureWorkflowRuntimeService`, which in turn submits task operations through the execution admission path. The scheduler integrates with identity, `SecurityService`, `ActionPolicy`, and approvals.

The secure scheduler persists schedule metadata and tracks occurrence state; it does not make an arbitrary callback safe. Effectful work must remain inside the registered operation and secure workflow contracts.

## Operational considerations

The legacy scheduler's callback execution occurs in the scheduler process and should be limited to trusted code. The secure scheduler is the appropriate basis for owner-bound persistent automation. Neither should be described as a separate OS security sandbox.
