from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

import pytest

from sentinel.execution.constants import TaskStatus
from sentinel.execution.executor import (
    DefaultExecutor,
    TaskAdmissionError,
    TaskCapacityExceededError,
    TaskExecutionError,
    TaskOutcomeAuditError,
    TaskResultDisclosureError,
)
from sentinel.execution.task import Task, TaskInput
from sentinel.execution.task_invocation import (
    TaskInvocation,
    TaskOperation,
    TaskResultPolicy,
)
from sentinel.security.action_policy import (
    ActionApproval,
    ActionAuditEvent,
    ActionPolicy,
    ActionPolicyError,
    ActionRisk,
    ActionRule,
    ActionType,
    ExecutionAdmissionReceipt,
    ProposedAction,
)
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager


class Recorder:
    def __init__(self, *, fail_phase: str | None = None) -> None:
        self.events: list[ActionAuditEvent] = []
        self.fail_phase = fail_phase
        self.phase_seen = threading.Event()
        self.denied_seen = threading.Event()
        self.expired_seen = threading.Event()
        self.completed_seen = threading.Event()
        self.failed_seen = threading.Event()
        self._lock = threading.Lock()

    def record(self, event: ActionAuditEvent) -> None:
        with self._lock:
            self.events.append(event)
        if event.phase == self.fail_phase:
            self.phase_seen.set()
            raise OSError("controlled audit failure")
        if event.phase in {"denied", "admitted"} or event.detail in {
            "cancelled",
            "expired",
        }:
            self.phase_seen.set()
        if event.phase == "denied":
            self.denied_seen.set()
        if event.detail == "authorization_revoked_before_admission":
            self.denied_seen.set()
        if event.detail == "expired":
            self.expired_seen.set()
        if event.phase == "completed":
            self.completed_seen.set()
        if event.phase == "failed" and event.detail == "task_failed":
            self.failed_seen.set()


def make_executor(
    callbacks: tuple[tuple[str, Callable[..., Any]], ...],
    *,
    risk: ActionRisk = ActionRisk.LOW,
    recorder: Recorder | None = None,
    max_workers: int = 2,
    queue_ttl_seconds: float = 30.0,
    clock: Callable[[], float] | None = None,
    approval_verifier: Any = None,
    terminal_record_limit: int = 1024,
    max_active_tasks: int = 1024,
    result_policy: TaskResultPolicy = TaskResultPolicy.OWNER_JSON,
) -> tuple[DefaultExecutor, ActionPolicy, SecurityIdentity, SecurityManager]:
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    identity = SecurityIdentity("task-owner", "Task Owner", {Role.USER})
    security.register_identity(
        identity,
        SecurityCredentials("task-owner", "test-only"),
    )
    operations = tuple(
        TaskOperation(
            operation_id,
            callback,
            result_policy=result_policy,
        )
        for operation_id, callback in callbacks
    )
    audit = recorder or Recorder()
    rules = tuple(
        ActionRule(
            action_type=ActionType.TASK,
            operation=f"task:{operation.operation_id}@{operation.version}",
            risk=risk,
            resource_prefix=f"task:{operation.operation_id}:",
        )
        for operation in operations
    )
    policy = ActionPolicy(
        security,
        rules,
        audit_recorder=audit,
        approval_verifier=approval_verifier,
    )
    options: dict[str, Any] = {
        "max_workers": max_workers,
        "action_policy": policy,
        "task_operations": operations,
        "queue_ttl_seconds": queue_ttl_seconds,
        "terminal_record_limit": terminal_record_limit,
        "max_active_tasks": max_active_tasks,
    }
    if clock is not None:
        options["clock"] = clock
    return DefaultExecutor(**options), policy, identity, security


def wait_for_task(executor: DefaultExecutor, task_id: str) -> None:
    with executor._lock:
        record = executor._records[task_id]
        future = record.future
    if future is None:
        return
    try:
        future.result(timeout=3)
    except BaseException:
        pass


def test_direct_task_execute_and_direct_worker_call_cannot_run_callback() -> None:
    calls: list[str] = []

    def callback() -> None:
        calls.append("called")

    task = Task(callback=callback)
    with pytest.raises(PermissionError, match="admitted executor"):
        task.execute()

    executor, _, identity, _ = make_executor((("direct.callback", callback),))
    try:
        with pytest.raises(PermissionError, match="invalid or already claimed"):
            executor._run_task(task.task_id, object())
        assert calls == []
    finally:
        executor.shutdown()


def test_service_facades_do_not_expose_dispatch_state() -> None:
    from sentinel.execution.runtime import ExecutionRuntimeService
    from sentinel.execution.service import ExecutionService
    from sentinel.kernel.lifecycle import LifecycleAuthority

    def callback() -> None:
        completed.set()

    executor, policy, identity, _ = make_executor((("facade.callback", callback),))
    authority = LifecycleAuthority()
    service = ExecutionService(
        executor=executor,
        action_policy=policy,
        lifecycle_authority=authority,
    )
    runtime = ExecutionRuntimeService(execution=service)
    completed = threading.Event()
    try:
        task_id = service.submit(callback, identity=identity)
        assert completed.wait(timeout=3)
        assert service.executor.get_context(task_id, identity=identity) is not None
        assert not hasattr(service.executor, "_records")
        assert not hasattr(service.executor, "_run_task")
        assert not hasattr(runtime.execution.executor, "_records")
        assert not hasattr(runtime.execution.executor, "_run_task")
        assert not hasattr(service.executor, "shutdown")
        assert not hasattr(runtime.execution.executor, "shutdown")
        assert not hasattr(runtime.execution.process_manager, "shutdown")
        with pytest.raises(PermissionError, match="lifecycle authority"):
            service.shutdown()
        with pytest.raises(PermissionError, match="lifecycle-controlled"):
            runtime.shutdown()
        with pytest.raises(TypeError):
            vars(service.executor)
    finally:
        service.shutdown(authority=authority)


def test_nested_arguments_and_metadata_are_snapshotted_at_submission() -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    received: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def blocker() -> None:
        started.set()
        assert release.wait(timeout=5)

    def capture(
        payload: dict[str, Any], *, options: dict[str, Any]
    ) -> dict[str, Any]:
        received.append((payload, options))
        finished.set()
        return payload

    recorder = Recorder()
    executor, _, identity, _ = make_executor(
        (("mutation.blocker", blocker), ("mutation.capture", capture)),
        max_workers=1,
        recorder=recorder,
    )
    payload = {"nested": ["before"]}
    options = {"mode": ["original"]}
    snapshot = TaskInput(
        json.dumps(
            {"args": [payload], "kwargs": {"options": options}, "metadata": {}},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    try:
        executor.submit(blocker, identity=identity)
        assert started.wait(timeout=2)
        task_id = executor.submit_input(
            "mutation.capture", snapshot, identity=identity
        )
        payload["nested"].append("after")
        options["mode"].append("changed")
        release.set()
        assert finished.wait(timeout=3)
        assert recorder.completed_seen.wait(timeout=3)
        wait_for_task(executor, task_id)

        context = executor.get_context(task_id, identity=identity)
        assert context is not None
        assert received == [({"nested": ["before"]}, {"mode": ["original"]})]
    finally:
        release.set()
        executor.shutdown()


def test_task_is_immutable_during_concurrent_invocation_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered_capture = threading.Event()
    resume_capture = threading.Event()
    calls: list[tuple[str, Any]] = []
    errors: list[BaseException] = []

    def allowed(value: list[int]) -> list[int]:
        calls.append(("allowed", value))
        return value

    def replacement(value: list[int]) -> None:
        calls.append(("replacement", value))

    executor, _, identity, _ = make_executor(
        (("snapshot.allowed", allowed),),
    )
    original_capture = TaskInvocation.capture.__func__

    def pause_capture(
        cls: type[TaskInvocation], *args: Any, **kwargs: Any
    ) -> TaskInvocation:
        entered_capture.set()
        assert resume_capture.wait(timeout=5)
        return original_capture(cls, *args, **kwargs)

    monkeypatch.setattr(TaskInvocation, "capture", classmethod(pause_capture))
    original_list = [1]
    original_metadata = {"nested": ["initial"]}
    snapshot = TaskInput(
        json.dumps(
            {
                "args": [original_list],
                "kwargs": {},
                "metadata": original_metadata,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    task = Task(
        callback=allowed,
        input_snapshot=snapshot,
        operation_id="snapshot.allowed",
    )

    def execute() -> None:
        try:
            executor.execute(task, identity=identity)
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=execute)
    worker.start()
    try:
        assert entered_capture.wait(timeout=2)
        with pytest.raises((AttributeError, TypeError)):
            task.callback = replacement
        with pytest.raises((AttributeError, TypeError)):
            task.task_id = "replacement-id"
        original_list.append(2)
        with pytest.raises((AttributeError, TypeError)):
            task.input_snapshot.canonical_json = b"{}"  # type: ignore[misc,union-attr]
        with pytest.raises((AttributeError, TypeError)):
            task.metadata["nested"]["initial"] = "changed"  # type: ignore[index]
        original_metadata["nested"].append("source-change")
    finally:
        resume_capture.set()
        worker.join(timeout=5)
        executor.shutdown()

    assert not worker.is_alive()
    assert errors == []
    assert len(calls) == 1
    assert calls[0] == ("allowed", [1])
    view = executor.get_context(task.task_id, identity=identity)
    assert view is not None
    assert view.metadata["nested"] == ("initial",)


def test_task_rejects_mutable_inputs_during_concurrent_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def callback(value: Any) -> Any:
        return value

    mutable = {"nested": [1]}
    entered = threading.Event()
    resume = threading.Event()
    errors: list[BaseException] = []
    import sentinel.execution.task as task_module

    original_freeze = task_module._freeze_json

    def pause_then_reject(value: Any, *, path: str) -> Any:
        entered.set()
        assert resume.wait(timeout=3)
        return original_freeze(value, path=path)

    monkeypatch.setattr(task_module, "_freeze_json", pause_then_reject)

    def construct() -> None:
        try:
            Task(callback=callback, args=(mutable,))
        except BaseException as exc:
            errors.append(exc)

    constructor = threading.Thread(target=construct)
    constructor.start()
    assert entered.wait(timeout=2)
    mutable["nested"].append(2)
    resume.set()
    constructor.join(timeout=3)
    assert not constructor.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], ValueError)
    assert "TaskInput" in str(errors[0])
    with pytest.raises(ValueError, match="TaskInput"):
        Task(callback=callback, kwargs={})
    with pytest.raises(TypeError, match="immutable bytes"):
        TaskInput(bytearray(b'{"args":[],"kwargs":{},"metadata":{}}'))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="valid canonical JSON"):
        TaskInput(b'{"args":[],"args":[],"kwargs":{},"metadata":{}}')


def test_task_input_canonical_bytes_are_a_stable_snapshot() -> None:
    source = {"nested": [1]}
    encoded = json.dumps(
        {"args": [source], "kwargs": {}, "metadata": {}},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    snapshot = TaskInput(encoded)
    source["nested"].append(2)
    assert snapshot.args == ({"nested": (1,)},)
    with pytest.raises(ValueError, match="canonical"):
        TaskInput(b'{ "args": [], "kwargs": {}, "metadata": {} }')


def test_active_task_capacity_is_atomic_under_concurrent_submissions() -> None:
    started = threading.Event()
    release = threading.Event()
    accepted: list[str] = []
    rejected: list[BaseException] = []

    def callback() -> None:
        started.set()
        assert release.wait(timeout=5)

    executor, _, identity, _ = make_executor(
        (("capacity.callback", callback),),
        max_workers=1,
        max_active_tasks=3,
    )
    barrier = threading.Barrier(13)

    def submit_one() -> None:
        barrier.wait(timeout=3)
        try:
            accepted.append(executor.submit(callback, identity=identity))
        except TaskCapacityExceededError as exc:
            rejected.append(exc)

    threads = [threading.Thread(target=submit_one) for _ in range(12)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=3)
    try:
        for thread in threads:
            thread.join(timeout=5)
        assert all(not thread.is_alive() for thread in threads)
        assert started.wait(timeout=2)
        assert len(accepted) == 3
        assert len(rejected) == 9
        assert sum(
            record.status in {TaskStatus.PENDING, TaskStatus.RUNNING}
            for record in executor._records.values()
        ) == 3
    finally:
        release.set()
    for task_id in accepted:
        wait_for_task(executor, task_id)
    assert executor.stats()["running"] == 0
    assert executor.submit(callback, identity=identity)
    executor.shutdown()


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    (("timeout", 0), ("priority", True), ("retries", -1), ("task_id", "")),
)
def test_invalid_task_fields_are_rejected_at_construction(
    field: str, invalid_value: Any
) -> None:
    calls: list[str] = []

    def callback() -> str:
        calls.append("called")
        return "ok"

    fields = {"callback": callback, "operation_id": "capture.id", field: invalid_value}
    with pytest.raises((TypeError, ValueError)):
        Task(**fields)
    assert calls == []


def test_submitted_task_id_is_consistent_through_audit_and_cleanup() -> None:
    entered = threading.Event()
    release = threading.Event()

    def callback() -> str:
        entered.set()
        assert release.wait(timeout=5)
        return "done"

    recorder = Recorder()
    executor, _, identity, _ = make_executor(
        (("task.id.consistency", callback),), recorder=recorder
    )
    task_id = executor.submit(callback, identity=identity)
    try:
        assert entered.wait(timeout=2)
        record = executor._records[task_id]
        assert record.invocation is not None
        assert record.invocation.task_id == task_id
        expected_resource = f"task:task.id.consistency:{task_id}"
        assert record.invocation.action.resource == expected_resource
        assert any(
            event.resource == expected_resource and event.phase == "queued"
            for event in recorder.events
        )

        release.set()
        wait_for_task(executor, task_id)
        context = executor.get_context(task_id, identity=identity)
        assert context is not None and context.task_id == task_id
        assert context.status is TaskStatus.COMPLETED
        assert any(
            event.resource == expected_resource and event.phase == "completed"
            for event in recorder.events
        )
        assert record.invocation is None
        assert record.approval is None
    finally:
        release.set()
        executor.shutdown()


def test_unsupported_python_argument_is_rejected_before_policy() -> None:
    def callback(value: Any) -> Any:
        return value
    executor, policy, identity, _ = make_executor((("codec.json", callback),))
    called = False
    original = policy.authorize_queued_intent

    def record_call(identity_arg: SecurityIdentity, action: Any) -> Any:
        nonlocal called
        called = True
        return original(identity_arg, action)

    policy.authorize_queued_intent = record_call  # type: ignore[method-assign]
    try:
        with pytest.raises(ValueError, match="unsupported argument type"):
            Task(callback=callback, args=((1, 2),))
        assert called is False
    finally:
        executor.shutdown()


def test_callback_must_match_explicit_registration() -> None:
    def registered() -> None:
        raise AssertionError("should not run")

    def replacement() -> None:
        raise AssertionError("should not run")

    executor, _, identity, _ = make_executor((("registered.operation", registered),))
    try:
        task = Task(
            callback=replacement,
            operation_id="registered.operation",
        )
        with pytest.raises(PermissionError, match="exact registered operation"):
            executor.execute(task, identity=identity)
    finally:
        executor.shutdown()


def test_operation_version_must_match_the_policy_rule() -> None:
    calls: list[str] = []

    def callback() -> None:
        calls.append("called")

    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    identity = SecurityIdentity("version-owner", "Version Owner", {Role.USER})
    security.register_identity(
        identity,
        SecurityCredentials("version-owner", "test-only"),
    )
    policy = ActionPolicy(
        security,
        (
            ActionRule(
                action_type=ActionType.TASK,
                operation="task:versioned.operation@1",
                resource_prefix="task:versioned.operation:",
                risk=ActionRisk.LOW,
            ),
        ),
        audit_recorder=Recorder(),
    )
    operation = TaskOperation("versioned.operation", callback, version="2")
    wrong_version_executor = DefaultExecutor(
        action_policy=policy,
        task_operations=(operation,),
    )
    task = Task(callback=callback, operation_id="versioned.operation")
    try:
        with pytest.raises(ActionPolicyError, match="action rule"):
            wrong_version_executor.execute(task, identity=identity)
        assert calls == []
    finally:
        wrong_version_executor.shutdown()


def _task_action(identity: SecurityIdentity, *, resource: str = "task:receipt.op:one"):
    return ProposedAction(
        principal_id=identity.id,
        action_type=ActionType.TASK,
        operation="task:receipt.op@1",
        resource=resource,
        arguments={"args": [], "kwargs": {}, "metadata": {}},
    )


def _task_policy(
    *,
    recorder: Recorder | None = None,
    risk: ActionRisk = ActionRisk.LOW,
    ttl: float = 30.0,
) -> tuple[ActionPolicy, SecurityIdentity, SecurityManager]:
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    identity = SecurityIdentity("receipt-owner", "Receipt Owner", {Role.USER})
    security.register_identity(identity, SecurityCredentials("receipt-owner", "test"))
    rule = ActionRule(
        action_type=ActionType.TASK,
        operation="task:receipt.op@1",
        resource_prefix="task:receipt.op:",
        risk=risk,
    )
    return (
        ActionPolicy(
            security,
            (rule,),
            audit_recorder=recorder or Recorder(),
            receipt_ttl_seconds=ttl,
        ),
        identity,
        security,
    )


def test_task_receipt_is_unforgeable_one_use_and_action_bound() -> None:
    policy, identity, security = _task_policy()
    action = _task_action(identity)
    with pytest.raises(TypeError, match="only be issued"):
        ExecutionAdmissionReceipt()
    forged = object.__new__(ExecutionAdmissionReceipt)
    with pytest.raises(PermissionError, match="invalid"):
        policy.consume_receipt(forged, identity, action)

    receipt = policy.authorize_and_issue_receipt(identity, action)
    policy.consume_receipt(receipt, identity, action)
    with pytest.raises(PermissionError, match="invalid"):
        policy.consume_receipt(receipt, identity, action)

    changed = _task_action(identity, resource="task:receipt.op:two")
    other = SecurityIdentity("receipt-other", "Other", {Role.USER})
    security.register_identity(other, SecurityCredentials("receipt-other", "test"))
    other_receipt = policy.authorize_and_issue_receipt(identity, action)
    with pytest.raises(PermissionError, match="invalid"):
        policy.consume_receipt(other_receipt, other, action)
    with pytest.raises(PermissionError, match="invalid"):
        policy.consume_receipt(
            policy.authorize_and_issue_receipt(identity, action), identity, changed
        )


def test_task_receipt_expiry_is_enforced() -> None:
    policy, identity, _ = _task_policy(ttl=10)
    action = _task_action(identity)
    receipt = policy.authorize_and_issue_receipt(identity, action)
    policy._clock = lambda: 10**12
    with pytest.raises(PermissionError, match="expired"):
        policy.consume_receipt(receipt, identity, action)


def test_concurrent_task_receipt_consumption_admits_once() -> None:
    policy, identity, _ = _task_policy()
    action = _task_action(identity)
    receipt = policy.authorize_and_issue_receipt(identity, action)
    barrier = threading.Barrier(3)
    outcomes: list[bool] = []

    def consume() -> None:
        barrier.wait(timeout=3)
        try:
            policy.consume_receipt(receipt, identity, action)
            outcomes.append(True)
        except PermissionError:
            outcomes.append(False)

    threads = [threading.Thread(target=consume) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=3)
    for thread in threads:
        thread.join(timeout=3)
    assert all(not thread.is_alive() for thread in threads)
    assert sorted(outcomes) == [False, True]


def test_admission_audit_failure_prevents_callback_and_burns_receipt() -> None:
    recorder = Recorder(fail_phase="admission_authorized")
    calls: list[str] = []

    def callback() -> None:
        calls.append("called")

    executor, _, identity, _ = make_executor(
        (("audit.callback", callback),), recorder=recorder
    )
    task = Task(callback=callback, operation_id="audit.callback")
    try:
        with pytest.raises(TaskAdmissionError):
            executor.execute(task, identity=identity)
        assert calls == []
        assert executor._action_policy is not None
        assert executor._action_policy._receipts == {}
        context = executor.get_context(task.task_id, identity=identity)
        assert context is not None
        assert context.status == TaskStatus.FAILED
    finally:
        executor.shutdown()


def test_execution_start_audit_failure_prevents_task_callback() -> None:
    recorder = Recorder(fail_phase="execution_started")
    calls: list[str] = []

    def callback() -> None:
        calls.append("called")

    executor, _, identity, _ = make_executor(
        (("audit.start", callback),), recorder=recorder
    )
    try:
        with pytest.raises(TaskExecutionError):
            executor.execute(
                Task(callback=callback, operation_id="audit.start"),
                identity=identity,
            )
        assert calls == []
        assert any(event.phase == "execution_started" for event in recorder.events)
    finally:
        executor.shutdown()


def test_approval_failure_prevents_callback() -> None:
    recorder = Recorder()
    calls: list[str] = []

    def callback() -> None:
        calls.append("called")

    executor, _, identity, _ = make_executor(
        (("approval.callback", callback),),
        risk=ActionRisk.HIGH,
        recorder=recorder,
    )
    task = Task(callback=callback, operation_id="approval.callback")
    try:
        with pytest.raises(TaskAdmissionError):
            executor.execute(task, identity=identity)
        assert calls == []
        context = executor.get_context(task.task_id, identity=identity)
        assert context is not None
        assert context.status == TaskStatus.FAILED
    finally:
        executor.shutdown()


def test_exact_one_use_approval_is_consumed_at_task_admission() -> None:
    class ExactApprovalVerifier:
        def __init__(self, audit: Recorder) -> None:
            self.used: set[str] = set()
            self.calls = 0
            self.audit = audit
            self.expected_fingerprint: str | None = None
            self.expected_rule_fingerprint: str | None = None

        def consume(
            self,
            approval: ActionApproval,
            *,
            principal_id: str,
            action_fingerprint: str,
            rule_fingerprint: str,
        ) -> bool:
            self.calls += 1
            queued_events = [
                event for event in self.audit.events if event.phase == "queued"
            ]
            if self.expected_fingerprint is None and queued_events:
                self.expected_fingerprint = queued_events[-1].action_fingerprint
                self.expected_rule_fingerprint = queued_events[-1].rule_fingerprint
            if (
                approval.approval_id != "approved-task-1"
                or principal_id != "task-owner"
                or action_fingerprint != self.expected_fingerprint
                or rule_fingerprint != self.expected_rule_fingerprint
                or approval.approval_id in self.used
            ):
                return False
            self.used.add(approval.approval_id)
            return True

    audit = Recorder()
    verifier = ExactApprovalVerifier(audit)
    calls: list[str] = []

    def callback() -> None:
        calls.append("called")

    executor, _, identity, _ = make_executor(
        (("approved.callback", callback),),
        risk=ActionRisk.HIGH,
        recorder=audit,
        approval_verifier=verifier,
    )
    try:
        result = executor.execute(
            Task(callback=callback, operation_id="approved.callback"),
            identity=identity,
            approval=ActionApproval("approved-task-1"),
        )
        assert result is None
        assert calls == ["called"]
        assert verifier.calls == 1
        with pytest.raises(TaskAdmissionError):
            executor.execute(
                Task(callback=callback, operation_id="approved.callback"),
                identity=identity,
                approval=ActionApproval("approved-task-1"),
            )
        assert calls == ["called"]
        assert verifier.calls == 2
    finally:
        executor.shutdown()


def test_permission_revocation_before_worker_admission_denies_callback() -> None:
    started = threading.Event()
    release = threading.Event()
    recorder = Recorder()
    calls: list[str] = []

    def blocker() -> None:
        started.set()
        assert release.wait(timeout=5)

    def queued() -> None:
        calls.append("called")

    executor, policy, identity, _ = make_executor(
        (("revocation.blocker", blocker), ("revocation.queued", queued)),
        recorder=recorder,
        max_workers=1,
    )
    try:
        executor.submit(blocker, identity=identity)
        assert started.wait(timeout=2)
        task_id = executor.submit(queued, identity=identity)
        policy.security.revoke(Role.USER, Permission.EXECUTE)
        release.set()
        assert recorder.denied_seen.wait(timeout=3)
        wait_for_task(executor, task_id)
        context = executor.get_context(task_id, identity=identity)
        assert context is not None
        assert context.status == TaskStatus.FAILED
        assert calls == []
    finally:
        release.set()
        policy.security.grant(Role.USER, Permission.EXECUTE)
        executor.shutdown()


def test_cancellation_while_queued_prevents_callback() -> None:
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def blocker() -> None:
        started.set()
        assert release.wait(timeout=5)

    def queued() -> None:
        calls.append("called")

    executor, _, identity, _ = make_executor(
        (("cancel.blocker", blocker), ("cancel.queued", queued)), max_workers=1
    )
    try:
        executor.submit(blocker, identity=identity)
        assert started.wait(timeout=2)
        task_id = executor.submit(queued, identity=identity)
        assert executor.cancel(task_id, identity=identity) is True
        release.set()
        context = executor.get_context(task_id, identity=identity)
        assert context is not None
        assert context.status == TaskStatus.CANCELLED
        assert calls == []
    finally:
        release.set()
        executor.shutdown()


def test_cancellation_racing_receipt_consumption_wins_before_admission() -> None:
    recorder = Recorder()
    calls: list[str] = []
    consume_entered = threading.Event()
    continue_consume = threading.Event()

    def callback() -> None:
        calls.append("called")

    executor, policy, identity, _ = make_executor(
        (("race.callback", callback),), recorder=recorder
    )
    original_consume = policy.consume_receipt

    def pause_consume(
        receipt: Any,
        owner: Any,
        action: Any,
        *,
        on_admitted: Any,
    ) -> bool:
        consume_entered.set()
        assert continue_consume.wait(timeout=5)
        return original_consume(receipt, owner, action, on_admitted=on_admitted)

    policy.consume_receipt = pause_consume  # type: ignore[method-assign]
    task_id = executor.submit(callback, identity=identity)
    try:
        assert consume_entered.wait(timeout=3)
        assert executor.cancel(task_id, identity=identity) is True
        continue_consume.set()
        assert recorder.phase_seen.wait(timeout=3)
        wait_for_task(executor, task_id)
        assert calls == []
        context = executor.get_context(task_id, identity=identity)
        assert context is not None
        assert context.status == TaskStatus.CANCELLED
    finally:
        continue_consume.set()
        executor.shutdown()


def test_reentrant_admission_audit_cancellation_burns_receipt() -> None:
    blocker_started = threading.Event()
    release_blocker = threading.Event()
    target_calls: list[str] = []
    cancellation_results: list[bool] = []
    target_task_id: str | None = None
    target_receipts: list[tuple[ExecutionAdmissionReceipt, ProposedAction]] = []

    class ReentrantRecorder(Recorder):
        executor: DefaultExecutor
        owner: SecurityIdentity

        def record(self, event: ActionAuditEvent) -> None:
            super().record(event)
            if (
                event.phase == "admission_authorized"
                and target_task_id is not None
                and event.resource == f"task:admission.reentrant:{target_task_id}"
            ):
                cancellation_results.append(
                    self.executor.cancel(target_task_id, identity=self.owner)
                )

    recorder = ReentrantRecorder()

    def blocker() -> None:
        blocker_started.set()
        assert release_blocker.wait(timeout=5)

    def target() -> None:
        target_calls.append("called")

    executor, policy, identity, _ = make_executor(
        (("admission.blocker", blocker), ("admission.reentrant", target)),
        recorder=recorder,
        max_workers=1,
    )
    recorder.executor = executor
    recorder.owner = identity
    issue = policy.authorize_and_issue_receipt

    def capture_receipt(
        owner: SecurityIdentity | None,
        action: ProposedAction,
        *,
        approval: ActionApproval | None = None,
    ) -> ExecutionAdmissionReceipt:
        receipt = issue(owner, action, approval=approval)
        if (
            target_task_id is not None
            and action.resource == f"task:admission.reentrant:{target_task_id}"
        ):
            target_receipts.append((receipt, action))
        return receipt

    policy.authorize_and_issue_receipt = capture_receipt  # type: ignore[method-assign]
    try:
        executor.submit(blocker, identity=identity)
        assert blocker_started.wait(timeout=2)
        target_task_id = executor.submit(target, identity=identity)
        release_blocker.set()
        wait_for_task(executor, target_task_id)

        context = executor.get_context(target_task_id, identity=identity)
        assert cancellation_results == [True]
        assert context is not None and context.status is TaskStatus.CANCELLED
        assert target_calls == []
        assert executor.stats() == {
            "submitted": 2,
            "running": 0,
            "completed": 1,
            "failed": 0,
            "cancelled": 1,
            "expired": 0,
        }
        assert executor._records[target_task_id].status is TaskStatus.CANCELLED
        assert not any(
            event.resource == f"task:admission.reentrant:{target_task_id}"
            and event.phase == "admitted"
            for event in recorder.events
        )
        assert not any(
            event.resource == f"task:admission.reentrant:{target_task_id}"
            and event.phase == "completed"
            for event in recorder.events
        )
        assert target_receipts
        receipt, action = target_receipts[0]
        with pytest.raises(ActionPolicyError, match="invalid"):
            policy.consume_receipt(receipt, identity, action)
    finally:
        release_blocker.set()
        executor.shutdown()


def test_concurrent_cancel_during_admission_audit_prevents_callback() -> None:
    blocker_started = threading.Event()
    release_blocker = threading.Event()
    audit_entered = threading.Event()
    release_audit = threading.Event()
    target_calls: list[str] = []
    cancel_results: list[bool] = []
    target_task_id: str | None = None

    class BlockingRecorder(Recorder):
        def record(self, event: ActionAuditEvent) -> None:
            super().record(event)
            if (
                event.phase == "admission_authorized"
                and target_task_id is not None
                and event.resource == f"task:admission.concurrent:{target_task_id}"
            ):
                audit_entered.set()
                assert release_audit.wait(timeout=5)

    recorder = BlockingRecorder()

    def blocker() -> None:
        blocker_started.set()
        assert release_blocker.wait(timeout=5)

    def target() -> None:
        target_calls.append("called")

    executor, _, identity, _ = make_executor(
        (("admission.concurrent.blocker", blocker), ("admission.concurrent", target)),
        recorder=recorder,
        max_workers=1,
    )
    try:
        executor.submit(blocker, identity=identity)
        assert blocker_started.wait(timeout=2)
        target_task_id = executor.submit(target, identity=identity)
        release_blocker.set()
        assert audit_entered.wait(timeout=3)

        canceller = threading.Thread(
            target=lambda: cancel_results.append(
                executor.cancel(target_task_id, identity=identity)
            )
        )
        canceller.start()
        canceller.join(timeout=3)
        assert not canceller.is_alive()
        assert cancel_results == [True]
        release_audit.set()
        wait_for_task(executor, target_task_id)

        context = executor.get_context(target_task_id, identity=identity)
        assert context is not None and context.status is TaskStatus.CANCELLED
        assert target_calls == []
        assert executor.stats() == {
            "submitted": 2,
            "running": 0,
            "completed": 1,
            "failed": 0,
            "cancelled": 1,
            "expired": 0,
        }
    finally:
        release_blocker.set()
        release_audit.set()
        executor.shutdown()


def test_shutdown_during_admission_audit_burns_receipt_and_cancels() -> None:
    audit_entered = threading.Event()
    release_audit = threading.Event()
    shutdown_entered_pool = threading.Event()
    target_task_id: str | None = None
    receipts: list[tuple[ExecutionAdmissionReceipt, ProposedAction]] = []
    calls: list[str] = []

    class BlockingRecorder(Recorder):
        def record(self, event: ActionAuditEvent) -> None:
            super().record(event)
            if (
                event.phase == "admission_authorized"
                and target_task_id is not None
                and event.resource == f"task:shutdown.audit:{target_task_id}"
            ):
                audit_entered.set()
                assert release_audit.wait(timeout=5)

    def target() -> None:
        calls.append("called")

    recorder = BlockingRecorder()
    executor, policy, identity, _ = make_executor(
        (("shutdown.audit", target),), recorder=recorder
    )
    issue = policy.authorize_and_issue_receipt

    def capture_issue(owner: Any, action: Any, *, approval: Any = None) -> Any:
        receipt = issue(owner, action, approval=approval)
        if action.operation == "task:shutdown.audit@1":
            receipts.append((receipt, action))
        return receipt

    policy.authorize_and_issue_receipt = capture_issue  # type: ignore[method-assign]
    pool_shutdown = executor._pool.shutdown

    def observe_pool_shutdown(*args: Any, **kwargs: Any) -> Any:
        shutdown_entered_pool.set()
        return pool_shutdown(*args, **kwargs)

    executor._pool.shutdown = observe_pool_shutdown  # type: ignore[method-assign]
    task_id = executor.submit(target, identity=identity)
    target_task_id = task_id
    try:
        assert audit_entered.wait(timeout=3)
        shutdown_thread = threading.Thread(target=executor.shutdown)
        shutdown_thread.start()
        assert shutdown_entered_pool.wait(timeout=3)
        release_audit.set()
        shutdown_thread.join(timeout=5)
        assert not shutdown_thread.is_alive()
        wait_for_task(executor, task_id)
        context = executor.get_context(task_id, identity=identity)
        assert context is not None and context.status is TaskStatus.CANCELLED
        assert calls == []
        assert executor.stats()["running"] == 0
        assert receipts
        receipt, action = receipts[0]
        with pytest.raises(ActionPolicyError, match="invalid"):
            policy.consume_receipt(receipt, identity, action)
        record = executor._records[task_id]
        assert record.invocation is None
        assert record.approval is None
    finally:
        release_audit.set()
        executor.shutdown()


def test_admission_audit_can_wait_for_security_operation_on_another_thread() -> None:
    audit_thread_completed = threading.Event()
    security: SecurityManager
    recorder: Recorder

    class CrossThreadRecorder(Recorder):
        def record(self, event: ActionAuditEvent) -> None:
            super().record(event)
            if event.phase != "admission_authorized":
                return

            def inspect_security() -> None:
                security.get_identity(event.principal_id)
                audit_thread_completed.set()

            helper = threading.Thread(target=inspect_security)
            helper.start()
            assert audit_thread_completed.wait(timeout=2)
            helper.join(timeout=2)
            assert not helper.is_alive()

    def callback() -> str:
        return "done"

    recorder = CrossThreadRecorder()
    executor, _, identity, security = make_executor(
        (("audit.cross-thread", callback),), recorder=recorder
    )
    try:
        task_id = executor.submit(callback, identity=identity)
        wait_for_task(executor, task_id)
        assert audit_thread_completed.is_set()
    finally:
        executor.shutdown()


def test_permission_revocation_during_admission_audit_prevents_commit() -> None:
    calls: list[str] = []
    revoked = threading.Event()

    def callback() -> None:
        calls.append("called")

    class RevokingRecorder(Recorder):
        def record(self, event: ActionAuditEvent) -> None:
            super().record(event)
            if event.phase == "admission_authorized":
                policy.security.revoke(Role.USER, Permission.EXECUTE)
                revoked.set()

    recorder = RevokingRecorder()
    executor, policy, identity, _ = make_executor(
        (("audit.revoke", callback),), recorder=recorder
    )
    try:
        task_id = executor.submit(callback, identity=identity)
        assert revoked.wait(timeout=3)
        wait_for_task(executor, task_id)
        context = executor.get_context(task_id, identity=identity)
        assert context is not None and context.status is TaskStatus.FAILED
        assert calls == []
    finally:
        policy.security.grant(Role.USER, Permission.EXECUTE)
        executor.shutdown()


def test_permission_revocation_while_admission_audit_is_blocked() -> None:
    audit_entered = threading.Event()
    release_audit = threading.Event()
    revocation_completed = threading.Event()
    calls: list[str] = []

    class BlockingRecorder(Recorder):
        def record(self, event: ActionAuditEvent) -> None:
            super().record(event)
            if event.phase == "admission_authorized":
                audit_entered.set()
                assert release_audit.wait(timeout=5)

    def callback() -> None:
        calls.append("called")

    recorder = BlockingRecorder()
    executor, policy, identity, _ = make_executor(
        (("audit.blocked-revoke", callback),), recorder=recorder
    )
    task_id = executor.submit(callback, identity=identity)

    def revoke_permission() -> None:
        policy.security.revoke(Role.USER, Permission.EXECUTE)
        revocation_completed.set()

    revoker = threading.Thread(target=revoke_permission)
    try:
        assert audit_entered.wait(timeout=3)
        revoker.start()
        assert revocation_completed.wait(timeout=2)
        revoker.join(timeout=2)
        assert not revoker.is_alive()
        release_audit.set()
        wait_for_task(executor, task_id)
        context = executor.get_context(task_id, identity=identity)
        assert context is not None and context.status is TaskStatus.FAILED
        assert calls == []
    finally:
        release_audit.set()
        policy.security.grant(Role.USER, Permission.EXECUTE)
        executor.shutdown()


def test_permission_revocation_racing_receipt_consumption_denies() -> None:
    calls: list[str] = []
    consume_entered = threading.Event()
    continue_consume = threading.Event()
    recorder = Recorder()

    def callback() -> None:
        calls.append("called")

    executor, policy, identity, _ = make_executor(
        (("revoke.race", callback),), recorder=recorder
    )
    original_consume = policy.consume_receipt

    def pause_consume(
        receipt: Any,
        owner: Any,
        action: Any,
        *,
        on_admitted: Any,
    ) -> bool:
        consume_entered.set()
        assert continue_consume.wait(timeout=5)
        return original_consume(receipt, owner, action, on_admitted=on_admitted)

    policy.consume_receipt = pause_consume  # type: ignore[method-assign]
    task_id = executor.submit(callback, identity=identity)
    try:
        assert consume_entered.wait(timeout=3)
        policy.security.revoke(Role.USER, Permission.EXECUTE)
        continue_consume.set()
        assert recorder.denied_seen.wait(timeout=3)
        wait_for_task(executor, task_id)
        assert calls == []
        context = executor.get_context(task_id, identity=identity)
        assert context is not None and context.status is TaskStatus.FAILED
    finally:
        continue_consume.set()
        policy.security.grant(Role.USER, Permission.EXECUTE)
        executor.shutdown()


def test_permission_revocation_after_admission_does_not_cancel_callback() -> None:
    calls: list[str] = []
    admitted = threading.Event()
    continue_callback = threading.Event()

    def callback() -> None:
        calls.append("called")

    executor, policy, identity, _ = make_executor((("revoke.after", callback),))
    original_consume = policy.consume_receipt

    def pause_after_admission(
        receipt: Any, owner: Any, action: Any, *, on_admitted: Any
    ) -> bool:
        committed = original_consume(
            receipt, owner, action, on_admitted=on_admitted
        )
        admitted.set()
        assert continue_callback.wait(timeout=5)
        return committed

    policy.consume_receipt = pause_after_admission  # type: ignore[method-assign]
    task_id = executor.submit(callback, identity=identity)
    try:
        assert admitted.wait(timeout=3)
        policy.security.revoke(Role.USER, Permission.EXECUTE)
        continue_callback.set()
        wait_for_task(executor, task_id)
        assert calls == ["called"]
        context = executor.get_context(task_id, identity=identity)
        assert context is not None and context.status is TaskStatus.COMPLETED
    finally:
        continue_callback.set()
        policy.security.grant(Role.USER, Permission.EXECUTE)
        executor.shutdown()


def test_duplicate_worker_dispatch_cannot_invoke_callback_twice() -> None:
    issue_entered = threading.Event()
    continue_issue = threading.Event()
    calls: list[str] = []

    def callback() -> None:
        calls.append("called")

    executor, policy, identity, _ = make_executor((("dispatch.once", callback),))
    original_issue = policy.authorize_and_issue_receipt

    def pause_issue(*args: Any, **kwargs: Any) -> Any:
        issue_entered.set()
        assert continue_issue.wait(timeout=5)
        return original_issue(*args, **kwargs)

    policy.authorize_and_issue_receipt = pause_issue  # type: ignore[method-assign]
    task_id = executor.submit(callback, identity=identity)
    try:
        assert issue_entered.wait(timeout=3)
        token = executor._records[task_id].token
        with pytest.raises(PermissionError, match="invalid or already claimed"):
            executor._run_task(task_id, token)
        continue_issue.set()
        wait_for_task(executor, task_id)
        assert calls == ["called"]
    finally:
        continue_issue.set()
        executor.shutdown()


def test_task_timeout_is_reported_as_soft_and_does_not_claim_termination() -> None:
    started = threading.Event()
    release = threading.Event()
    clock = [0.0]

    def callback() -> str:
        started.set()
        assert release.wait(timeout=5)
        return "finished"

    executor, _, identity, _ = make_executor(
        (("timeout.soft", callback),),
        clock=lambda: clock[0],
    )
    task = Task(callback=callback, timeout=1)
    result: list[Any] = []
    errors: list[BaseException] = []

    def execute() -> None:
        try:
            result.append(executor.execute(task, identity=identity))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=execute)
    worker.start()
    try:
        assert started.wait(timeout=3)
        clock[0] = 2.0
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert errors == []
        assert result == ["finished"]
        view = executor.get_context(task.task_id, identity=identity)
        assert view is not None
        assert view.status is TaskStatus.COMPLETED
        assert view.timeout_exceeded is True
    finally:
        release.set()
        executor.shutdown()


def test_worker_startup_failure_is_sanitized_and_cleans_pending_invocation() -> None:
    calls: list[str] = []

    def callback() -> None:
        calls.append("called")

    executor, _, identity, _ = make_executor((("worker.failure", callback),))

    def fail_worker(task_id: str, dispatch_token: object) -> None:
        raise RuntimeError("worker startup secret")

    executor._run_task = fail_worker  # type: ignore[method-assign]
    task_id = executor.submit(callback, identity=identity)
    try:
        wait_for_task(executor, task_id)
        context = executor.get_context(task_id, identity=identity)
        assert context is not None
        assert context.status is TaskStatus.FAILED
        assert context.error is not None
        assert context.error.exception_type == "RuntimeError"
        assert "worker startup secret" not in repr(context)
        assert calls == []
    finally:
        executor.shutdown()


def test_expired_queued_task_does_not_run() -> None:
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    clock = [0.0]

    def blocker() -> None:
        started.set()
        assert release.wait(timeout=5)

    def queued() -> None:
        calls.append("called")

    recorder = Recorder()
    executor, _, identity, _ = make_executor(
        (("expiry.blocker", blocker), ("expiry.queued", queued)),
        max_workers=1,
        queue_ttl_seconds=2,
        clock=lambda: clock[0],
        recorder=recorder,
    )
    try:
        executor.submit(blocker, identity=identity)
        assert started.wait(timeout=2)
        task_id = executor.submit(queued, identity=identity)
        clock[0] = 3.0
        release.set()
        assert recorder.expired_seen.wait(timeout=3)
        wait_for_task(executor, task_id)
        context = executor.get_context(task_id, identity=identity)
        assert context is not None and context.status is TaskStatus.EXPIRED
        assert calls == []
        assert executor.stats()["expired"] == 1
    finally:
        release.set()
        executor.shutdown()


def test_shutdown_cancels_pending_tasks_but_waits_for_running_callback() -> None:
    started = threading.Event()
    release = threading.Event()
    callback_done = threading.Event()
    calls: list[str] = []

    def blocker() -> None:
        started.set()
        assert release.wait(timeout=5)

    def queued() -> None:
        calls.append("called")
        callback_done.set()

    executor, _, identity, _ = make_executor(
        (("shutdown.blocker", blocker), ("shutdown.queued", queued)), max_workers=1
    )
    executor.submit(blocker, identity=identity)
    assert started.wait(timeout=2)
    queued_id = executor.submit(queued, identity=identity)
    shutdown_started = threading.Event()
    pool_shutdown = executor._pool.shutdown

    def signal_pool_shutdown(*args: Any, **kwargs: Any) -> Any:
        shutdown_started.set()
        return pool_shutdown(*args, **kwargs)

    executor._pool.shutdown = signal_pool_shutdown  # type: ignore[method-assign]
    shutdown_thread = threading.Thread(target=executor.shutdown)
    shutdown_thread.start()
    try:
        assert shutdown_started.wait(timeout=3)
        queued_context = executor.get_context(queued_id, identity=identity)
        release.set()
        shutdown_thread.join(timeout=5)
        assert not shutdown_thread.is_alive()
        assert queued_context is not None
        assert queued_context.status is TaskStatus.CANCELLED
        assert callback_done.is_set() is False
        assert calls == []
    finally:
        release.set()
        if shutdown_thread.is_alive():
            shutdown_thread.join(timeout=5)


def test_owner_binding_and_result_exception_views_are_immutable_and_sanitized() -> None:
    completed = threading.Event()

    def success() -> dict[str, Any]:
        completed.set()
        return {"nested": [1]}

    recorder = Recorder()
    executor, policy, identity, security = make_executor(
        (("owner.success", success),), recorder=recorder
    )
    other = SecurityIdentity("other-task-owner", "Other", {Role.USER})
    same_id_impostor = SecurityIdentity(identity.id, "Impostor", {Role.USER})
    security.register_identity(other, SecurityCredentials("other-task-owner", "test"))
    try:
        task_id = executor.submit(success, identity=identity)
        assert completed.wait(timeout=3)
        assert recorder.completed_seen.wait(timeout=3)
        wait_for_task(executor, task_id)
        view = executor.get_context(task_id, identity=identity)
        assert view is not None
        assert view.result["nested"] == (1,)
        assert executor.get_context(task_id, identity=other) is None
        assert executor.get_context(task_id, identity=same_id_impostor) is None
        assert executor.cancel(task_id, identity=other) is False
        assert executor.cancel(task_id, identity=same_id_impostor) is False
        with pytest.raises(TypeError):
            view.result["new"] = "value"
    finally:
        executor.shutdown()

    def fail() -> None:
        completed.set()
        raise RuntimeError("sensitive exception payload")

    recorder = Recorder()
    executor, _, identity, security = make_executor(
        (("owner.failure", fail),), recorder=recorder
    )
    other = SecurityIdentity("other-task-owner-2", "Other", {Role.USER})
    security.register_identity(other, SecurityCredentials("other-task-owner-2", "test"))
    try:
        task_id = executor.submit(fail, identity=identity)
        assert completed.wait(timeout=3)
        assert recorder.failed_seen.wait(timeout=3)
        wait_for_task(executor, task_id)
        view = executor.get_context(task_id, identity=identity)
        assert view is not None and view.error is not None
        assert view.error.exception_type == "RuntimeError"
        assert "sensitive exception payload" not in repr(view)
        assert executor.get_context(task_id, identity=other) is None
        assert executor.cancel(task_id, identity=other) is False
    finally:
        executor.shutdown()


def test_outcome_audit_failure_reports_completed_side_effect_without_retry() -> None:
    recorder = Recorder(fail_phase="completed")
    calls: list[str] = []

    def callback() -> int:
        calls.append("called")
        return 7

    executor, _, identity, _ = make_executor(
        (("outcome.callback", callback),), recorder=recorder
    )
    task = Task(callback=callback, operation_id="outcome.callback")
    try:
        with pytest.raises(TaskOutcomeAuditError) as raised:
            executor.execute(task, identity=identity)
        assert raised.value.side_effect_completed is True
        assert calls == ["called"]
        context = executor.get_context(task.task_id, identity=identity)
        assert context is not None
        assert context.status is TaskStatus.COMPLETED
        assert context.outcome_audit_failed is True
    finally:
        executor.shutdown()


def test_result_disclosure_is_explicit_and_owner_scoped() -> None:
    secret_value = {"access_token": "looks-sensitive-123"}

    def disclose() -> dict[str, str]:
        return secret_value

    def no_result() -> dict[str, str]:
        return secret_value

    executor, _, identity, security = make_executor(
        (("result.disclose", disclose), ("result.none", no_result))
    )
    other = SecurityIdentity("result-other", "Other", {Role.USER})
    security.register_identity(other, SecurityCredentials("result-other", "test"))
    disclosed_task = Task(callback=disclose, operation_id="result.disclose")
    try:
        owner_result = executor.execute(
            disclosed_task,
            identity=identity,
        )
        assert owner_result == secret_value
        disclosed_context = executor.get_context(
            disclosed_task.task_id,
            identity=identity,
        )
        assert disclosed_context is not None
        assert disclosed_context.result == {"access_token": "looks-sensitive-123"}
        assert disclosed_context.result_disclosed is True
        assert executor.get_context(disclosed_context.task_id, identity=other) is None

        no_result_executor, _, no_result_identity, _ = make_executor(
            (("result.none.explicit", no_result),),
            result_policy=TaskResultPolicy.NONE,
        )
        no_result_task = Task(callback=no_result, operation_id="result.none.explicit")
        assert (
            no_result_executor.execute(
                no_result_task, identity=no_result_identity
            )
            is None
        )
        no_result_context = no_result_executor.get_context(
            no_result_task.task_id, identity=no_result_identity
        )
        assert no_result_context is not None
        assert no_result_context.result is None
        assert no_result_context.result_disclosed is False
        no_result_executor.shutdown()
    finally:
        executor.shutdown()


def test_invalid_json_result_is_not_disclosed_after_callback() -> None:
    calls: list[str] = []

    def invalid_result() -> object:
        calls.append("called")
        return object()

    executor, _, identity, _ = make_executor((("result.invalid", invalid_result),))
    task = Task(callback=invalid_result, operation_id="result.invalid")
    try:
        with pytest.raises(TaskResultDisclosureError) as raised:
            executor.execute(task, identity=identity)
        assert raised.value.side_effect_completed is True
        assert calls == ["called"]
        context = executor.get_context(task.task_id, identity=identity)
        assert context is not None
        assert context.status is TaskStatus.COMPLETED
        assert context.result is None
        assert context.result_unavailable is True
        assert context.result_disclosed is False
    finally:
        executor.shutdown()




def test_task_input_size_limit_accepts_boundary_and_rejects_over_limit() -> None:
    from sentinel.execution.constants import MAX_TASK_INPUT_BYTES

    prefix = b'{"args":["'
    suffix = b'"],"kwargs":{},"metadata":{}}'
    padding_size = MAX_TASK_INPUT_BYTES - len(prefix) - len(suffix)
    exact_payload = prefix + (b"x" * padding_size) + suffix

    assert len(exact_payload) == MAX_TASK_INPUT_BYTES
    TaskInput(exact_payload)

    oversized_payload = prefix + (b"x" * (padding_size + 1)) + suffix
    assert len(oversized_payload) == MAX_TASK_INPUT_BYTES + 1

    with pytest.raises(ValueError, match="size limit"):
        TaskInput(oversized_payload)


def test_task_input_depth_limit_accepts_and_rejects_boundary() -> None:
    from sentinel.execution.constants import MAX_TASK_INPUT_DEPTH

    # Root object is depth 1. Each nested array increases container depth.
    def make_payload(nested_arrays: int) -> bytes:
        nested: object = 0
        for _ in range(nested_arrays):
            nested = [nested]
        value = {
            "args": [nested],
            "kwargs": {},
            "metadata": {},
        }
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    # The root object, args array, and nested arrays count as containers.
    accepted_nested_arrays = MAX_TASK_INPUT_DEPTH - 2
    TaskInput(make_payload(accepted_nested_arrays))

    with pytest.raises(ValueError, match="nesting"):
        TaskInput(make_payload(accepted_nested_arrays + 1))


def test_oversized_json_result_is_not_disclosed_after_callback() -> None:
    from sentinel.execution.constants import MAX_TASK_RESULT_BYTES

    calls: list[str] = []

    def large_result() -> dict[str, str]:
        calls.append("called")
        return {"payload": "x" * MAX_TASK_RESULT_BYTES}

    executor, _, identity, _ = make_executor(
        (("result.large", large_result),)
    )
    task = Task(callback=large_result, operation_id="result.large")
    try:
        with pytest.raises(TaskResultDisclosureError) as raised:
            executor.execute(task, identity=identity)

        assert raised.value.side_effect_completed is True
        assert calls == ["called"]

        context = executor.get_context(task.task_id, identity=identity)
        assert context is not None
        assert context.status is TaskStatus.COMPLETED
        assert context.result is None
        assert context.result_unavailable is True
        assert context.result_disclosed is False
    finally:
        executor.shutdown()


def test_terminal_record_retention_is_bounded_and_scrubs_evicted_values() -> None:
    def callback(value: str) -> dict[str, str]:
        return {"payload": value}

    executor, _, identity, _ = make_executor(
        (("retention.callback", callback),), terminal_record_limit=1
    )
    first = Task(
        callback=callback,
        args=("sensitive-one",),
        operation_id="retention.callback",
    )
    second = Task(
        callback=callback,
        args=("sensitive-two",),
        operation_id="retention.callback",
    )
    try:
        assert executor.execute(first, identity=identity) == {
            "payload": "sensitive-one"
        }
        first_record = executor._records[first.task_id]
        assert executor.execute(second, identity=identity) == {
            "payload": "sensitive-two"
        }
        assert executor.get_context(first.task_id, identity=identity) is None
        assert len(executor._records) == 1
        assert first_record.identity is None
        assert first_record.result is None
        assert first_record.metadata is None
        assert first_record.invocation is None
    finally:
        executor.shutdown()


def test_retention_never_evicts_queued_or_running_work() -> None:
    started = threading.Event()
    release = threading.Event()

    def blocker() -> None:
        started.set()
        assert release.wait(timeout=5)

    def quick() -> None:
        return None

    executor, _, identity, _ = make_executor(
        (("retention.blocker", blocker), ("retention.quick", quick)),
        max_workers=2,
        terminal_record_limit=1,
    )
    try:
        active_id = executor.submit(blocker, identity=identity)
        assert started.wait(timeout=2)
        first = executor.submit(quick, identity=identity)
        second = executor.submit(quick, identity=identity)
        wait_for_task(executor, first)
        wait_for_task(executor, second)
        assert executor.is_running(active_id, identity=identity)
        assert executor.get_context(active_id, identity=identity) is not None
    finally:
        release.set()
        executor.shutdown()
