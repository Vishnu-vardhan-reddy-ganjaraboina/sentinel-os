from inspect import isabstract

from sentinel.orchestration.interfaces import (
    OrchestrationRequest,
    OrchestrationResult,
    Orchestrator,
)


def test_orchestration_contracts_are_abstract() -> None:
    assert isabstract(OrchestrationRequest)
    assert isabstract(OrchestrationResult)
    assert isabstract(Orchestrator)


def test_request_and_result_contracts_expose_expected_members() -> None:
    assert {"id", "input", "context", "intent"}.issubset(
        set(OrchestrationRequest.__abstractmethods__)
    )
    assert {"request_id", "success", "data", "error", "to_dict"}.issubset(
        set(OrchestrationResult.__abstractmethods__)
    )
    assert {"execute", "can_execute"}.issubset(
        set(Orchestrator.__abstractmethods__)
    )
