import pytest

from sentinel.agent.lifecycle import (
    AuditLifecycle,
    DispatchCorrelation,
    ExecutionLifecycle,
    LifecycleEvidence,
    classify_boundary_exception,
)


def correlation():
    return DispatchCorrelation("g", "p", "s", "a", "r", "c", "grant")


def test_correlation_rejects_empty_fields():
    with pytest.raises(ValueError):
        DispatchCorrelation("g", "p", "s", "a", "r", "", "grant")


def test_evidence_is_immutable_and_serializable():
    ev = LifecycleEvidence(correlation(), ExecutionLifecycle.AMBIGUOUS,
                          AuditLifecycle.FAILED, "audit unavailable")
    assert ev.to_dict()["execution"] == "ambiguous"
    assert ev.to_dict()["audit"] == "failed"
    with pytest.raises((AttributeError, TypeError)):
        ev.execution = ExecutionLifecycle.COMPLETED


def test_exception_before_callback_is_not_started():
    assert (
        classify_boundary_exception(
            callback_started=False, callback_returned=False
        )
        is ExecutionLifecycle.NOT_STARTED
    )


def test_exception_after_start_is_ambiguous_not_failed_or_retryable():
    assert (
        classify_boundary_exception(
            callback_started=True, callback_returned=False
        )
        is ExecutionLifecycle.AMBIGUOUS
    )


def test_returned_callback_is_completed_even_if_audit_fails_later():
    ev = LifecycleEvidence(
        correlation(), ExecutionLifecycle.COMPLETED, AuditLifecycle.FAILED
    )
    assert ev.execution is ExecutionLifecycle.COMPLETED
    assert ev.audit is AuditLifecycle.FAILED
