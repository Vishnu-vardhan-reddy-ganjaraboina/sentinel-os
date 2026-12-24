import pytest

from sentinel.agent.contracts import (
    RetryClassification,
    RetryClassificationSource,
    RetryExecutionOutcome,
    RetryFailureCategory,
    RetrySafety,
)
from sentinel.agent.retry_evaluator import (
    RetryDecisionStatus,
    RetryRejectionReason,
    evaluate_retry,
)


def make_classification(
    *,
    category=RetryFailureCategory.TRANSIENT,
    eligible=True,
    outcome=RetryExecutionOutcome.NOT_STARTED,
    safety=RetrySafety.SAFE,
    source=RetryClassificationSource.EXECUTION_BOUNDARY,
    attempt=1,
    correlation_id="corr-test",
):
    return RetryClassification(
        failure_category=category,
        retry_eligible=eligible,
        execution_outcome=outcome,
        retry_safety=safety,
        source=source,
        attempt=attempt,
        correlation_id=correlation_id,
    )


def test_missing_classification_rejected():
    decision = evaluate_retry(None, provenance_verified=True)

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.INVALID_CLASSIFICATION


def test_wrong_classification_type_rejected():
    decision = evaluate_retry(object(), provenance_verified=True)

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.INVALID_CLASSIFICATION


@pytest.mark.parametrize("value", [None, 0, 1, "true"])
def test_provenance_verification_must_be_strict_boolean(value):
    decision = evaluate_retry(
        make_classification(),
        provenance_verified=value,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.PROVENANCE_UNVERIFIED


def test_unverified_provenance_rejected():
    decision = evaluate_retry(
        make_classification(),
        provenance_verified=False,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.PROVENANCE_UNVERIFIED


def test_untrusted_source_rejected():
    decision = evaluate_retry(
        make_classification(source=RetryClassificationSource.UNTRUSTED),
        provenance_verified=True,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.UNTRUSTED_SOURCE


def test_retry_not_explicitly_eligible_rejected():
    decision = evaluate_retry(
        make_classification(eligible=False),
        provenance_verified=True,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.NOT_ELIGIBLE


@pytest.mark.parametrize(
    "category",
    [
        RetryFailureCategory.AUTHORIZATION,
        RetryFailureCategory.VALIDATION,
        RetryFailureCategory.POLICY,
        RetryFailureCategory.CAPABILITY_UNAVAILABLE,
        RetryFailureCategory.EXECUTION,
        RetryFailureCategory.UNKNOWN,
    ],
)
def test_non_transient_categories_rejected(category):
    decision = evaluate_retry(
        make_classification(category=category),
        provenance_verified=True,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.CATEGORY_NOT_ALLOWED


@pytest.mark.parametrize(
    "outcome",
    [
        RetryExecutionOutcome.COMPLETED,
        RetryExecutionOutcome.AMBIGUOUS,
    ],
)
def test_outcomes_other_than_not_started_rejected(outcome):
    decision = evaluate_retry(
        make_classification(outcome=outcome),
        provenance_verified=True,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.OUTCOME_NOT_SAFE


@pytest.mark.parametrize(
    "safety",
    [
        RetrySafety.UNSAFE,
        RetrySafety.UNKNOWN,
    ],
)
def test_unsafe_or_unknown_safety_rejected(safety):
    decision = evaluate_retry(
        make_classification(safety=safety),
        provenance_verified=True,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.SAFETY_NOT_ACCEPTED


@pytest.mark.parametrize(
    "safety",
    [
        RetrySafety.SAFE,
        RetrySafety.IDEMPOTENT,
    ],
)
def test_verified_transient_not_started_retry_is_candidate(safety):
    decision = evaluate_retry(
        make_classification(safety=safety),
        provenance_verified=True,
    )

    assert decision.status is RetryDecisionStatus.RETRY_CANDIDATE
    assert decision.reason is None


def test_rejection_precedence_provenance_before_source():
    decision = evaluate_retry(
        make_classification(source=RetryClassificationSource.UNTRUSTED),
        provenance_verified=False,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.PROVENANCE_UNVERIFIED


def test_rejection_precedence_source_before_eligibility():
    decision = evaluate_retry(
        make_classification(
            source=RetryClassificationSource.UNTRUSTED,
            eligible=False,
        ),
        provenance_verified=True,
    )

    assert decision.status is RetryDecisionStatus.REJECT
    assert decision.reason is RetryRejectionReason.UNTRUSTED_SOURCE


def test_evaluator_is_deterministic():
    classification = make_classification()

    first = evaluate_retry(classification, provenance_verified=True)
    second = evaluate_retry(classification, provenance_verified=True)

    assert first == second


def test_evaluator_does_not_mutate_classification():
    classification = make_classification()
    original = classification

    evaluate_retry(classification, provenance_verified=True)

    assert classification == original
