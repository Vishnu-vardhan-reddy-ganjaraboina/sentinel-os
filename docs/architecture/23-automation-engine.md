# Automation and workflow subsystem

## Legacy callback workflow API

`BaseWorkflow` defines an enabled/disabled workflow lifecycle and delegates work to a subclass's `run()` method. `WorkflowRegistry`, `WorkflowManager`, and `AutomationService` register, look up, enable, disable, execute, and clear these workflow objects. This is a trusted in-process extension API: workflow callbacks are Python code. It must not be treated as an authorization boundary by itself.

## Secure declarative runtime

`SecureWorkflowRuntimeService` accepts immutable `WorkflowSpec` and `WorkflowStep` data. Each step references a registered task operation ID and immutable `TaskInput`; a workflow definition does not embed a Python callback. The runtime integrates with `ExecutionRuntimeService`, `SecurityService`, and `ActionPolicy`. It tracks queued, running, waiting-for-approval, completed, failed, cancelled, uncertain, and expired run states.

The task execution layer performs operation registration, authorization, approval consumption, audit, expiry checks, and task admission. Workflow definitions cannot bypass those checks by naming an arbitrary Python function.

## Persistence and recovery

When configured with a database path, the secure runtime persists workflow definitions and run state in SQLite. On initialization, runs left queued or running are marked `UNCERTAIN`; the runtime does not assume that an interrupted external side effect did not occur.

## Limitations

The legacy callback API and secure declarative runtime have different trust models. Do not describe all workflow execution in the repository as uniformly protected by ActionPolicy. Use the secure runtime for production action workflows and keep callback registration under trusted application composition.
