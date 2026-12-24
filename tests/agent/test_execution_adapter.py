from sentinel.agent.contracts import AgentStep
from sentinel.agent.execution_adapter import AgentExecutionAdapter
from sentinel.orchestration.models import OrchestrationResult
from sentinel.orchestration.service import OrchestrationService
from sentinel.security.action_policy import ActionApproval


def test_adapter_builds_request_and_dispatches(monkeypatch) -> None:
    service = OrchestrationService()
    captured = {}

    def fake_execute(request, *, identity=None):
        captured["request"] = request
        captured["identity"] = identity
        return OrchestrationResult(
            request_id=request.id,
            success=True,
            data={"accepted": True},
        )

    monkeypatch.setattr(service, "execute", fake_execute)

    adapter = AgentExecutionAdapter(service)

    step = AgentStep(
        step_id="step.1",
        description="Echo a message",
        capability_id="system.echo",
        arguments={"message": "hello"},
    )

    result = adapter.execute_step(
        step,
        request_id="agent.goal1.iter1.step1",
        context={"source": "agent"},
    )

    request = captured["request"]

    assert request.id == "agent.goal1.iter1.step1"
    assert request.input == "Echo a message"
    assert request.context["capability_id"] == "system.echo"
    assert request.context["capability_arguments"] == {
        "message": "hello"
    }
    assert request.context["source"] == "agent"
    assert request.context["agent"]["step_id"] == "step.1"
    assert captured["identity"] is None
    assert result.success is True


def test_adapter_propagates_identity_and_approval(monkeypatch) -> None:
    service = OrchestrationService()
    captured = {}

    def fake_execute(request, *, identity=None):
        captured["request"] = request
        captured["identity"] = identity
        return OrchestrationResult(
            request_id=request.id,
            success=True,
        )

    monkeypatch.setattr(service, "execute", fake_execute)

    adapter = AgentExecutionAdapter(service)

    step = AgentStep(
        step_id="step.approval",
        description="Approved test step",
        capability_id="system.echo",
        arguments={"message": "approved"},
    )

    approval = ActionApproval("approval-1")
    identity = object()

    adapter.execute_step(
        step,
        request_id="agent.approval.test",
        identity=identity,
        action_approval=approval,
    )

    assert captured["identity"] is identity
    assert captured["request"].action_approval is approval


def test_adapter_rejects_invalid_step() -> None:
    adapter = AgentExecutionAdapter(OrchestrationService())

    try:
        adapter.execute_step(
            "invalid",
            request_id="agent.invalid",
        )
    except TypeError:
        pass
    else:
        raise AssertionError("Expected TypeError")


def test_adapter_rejects_empty_request_id() -> None:
    adapter = AgentExecutionAdapter(OrchestrationService())

    step = AgentStep(
        step_id="step.1",
        description="Test",
        capability_id="system.echo",
        arguments={},
    )

    try:
        adapter.execute_step(step, request_id=" ")
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError")

def test_adapter_rejects_mismatched_result_request_id(monkeypatch) -> None:
    service = OrchestrationService()

    def fake_execute(request, *, identity=None):
        return OrchestrationResult(
            request_id="different.request",
            success=True,
            data={"accepted": True},
        )

    monkeypatch.setattr(service, "execute", fake_execute)
    adapter = AgentExecutionAdapter(service)

    step = AgentStep(
        step_id="step.binding",
        description="Test binding",
        capability_id="system.echo",
        arguments={"message": "hello"},
    )

    try:
        adapter.execute_step(step, request_id="agent.expected")
    except ValueError:
        pass
    else:
        raise AssertionError("Expected mismatched request ID to be rejected")


def test_adapter_rejects_invalid_result_type(monkeypatch) -> None:
    service = OrchestrationService()

    def fake_execute(request, *, identity=None):
        return {"request_id": request.id, "success": True}

    monkeypatch.setattr(service, "execute", fake_execute)
    adapter = AgentExecutionAdapter(service)

    step = AgentStep(
        step_id="step.invalid-result",
        description="Test invalid result",
        capability_id="system.echo",
        arguments={},
    )

    try:
        adapter.execute_step(step, request_id="agent.invalid-result")
    except TypeError:
        pass
    else:
        raise AssertionError("Expected invalid result type to be rejected")

def test_adapter_propagates_pre_grant_correlation_without_context_leakage(
    monkeypatch,
) -> None:
    from sentinel.agent.lifecycle import PreGrantCorrelation

    service = OrchestrationService()
    captured = {}

    def fake_execute(request, *, identity=None):
        captured["request"] = request
        return OrchestrationResult(
            request_id=request.id,
            success=True,
        )

    monkeypatch.setattr(service, "execute", fake_execute)

    adapter = AgentExecutionAdapter(service)
    step = AgentStep(
        step_id="step.correlation",
        description="Correlation test",
        capability_id="system.echo",
        arguments={"message": "hello"},
    )

    correlation = PreGrantCorrelation(
        goal_id="goal-1",
        plan_id="plan-1",
        step_id="step.correlation",
        attempt_id="attempt-1",
        request_id="request-1",
        capability_id="system.echo",
    )

    adapter.execute_step(
        step,
        request_id="request-1",
        context={"source": "agent"},
        pre_grant_correlation=correlation,
    )

    request = captured["request"]

    assert request.metadata is correlation
    assert request.id == correlation.request_id
    assert request.context["source"] == "agent"
    assert request.context["capability_id"] == "system.echo"
    assert request.context["capability_arguments"] == {"message": "hello"}
    assert "goal_id" not in request.context
    assert "attempt_id" not in request.context
    assert request.input == "Correlation test"
