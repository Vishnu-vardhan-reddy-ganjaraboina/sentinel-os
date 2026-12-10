import pytest

from sentinel.agent.contracts import (
    RetryClassification,
    RetryClassificationSource,
    RetryExecutionOutcome,
    RetryFailureCategory,
    RetrySafety,
)


def test_retry_classification_accepts_valid_data():
    classification = RetryClassification(
        failure_category=RetryFailureCategory.TRANSIENT,
        retry_eligible=True,
        execution_outcome=RetryExecutionOutcome.NOT_STARTED,
        retry_safety=RetrySafety.SAFE,
        source=RetryClassificationSource.EXECUTION_BOUNDARY,
        attempt=1,
        correlation_id="corr-1",
    )

    assert classification.failure_category is RetryFailureCategory.TRANSIENT
    assert classification.retry_eligible is True
    assert classification.execution_outcome is RetryExecutionOutcome.NOT_STARTED
    assert classification.retry_safety is RetrySafety.SAFE
    assert classification.source is RetryClassificationSource.EXECUTION_BOUNDARY
    assert classification.attempt == 1
    assert classification.correlation_id == "corr-1"


def test_retry_classification_is_immutable():
    classification = RetryClassification(
        failure_category=RetryFailureCategory.TRANSIENT,
        retry_eligible=True,
        execution_outcome=RetryExecutionOutcome.NOT_STARTED,
        retry_safety=RetrySafety.SAFE,
        source=RetryClassificationSource.EXECUTION_BOUNDARY,
        attempt=1,
        correlation_id="corr-1",
    )

    with pytest.raises((AttributeError, TypeError)):
        classification.retry_eligible = False


@pytest.mark.parametrize(
    "field",
    [
        "failure_category",
        "execution_outcome",
        "retry_safety",
        "source",
    ],
)
def test_retry_classification_rejects_invalid_enum_values(field):
    data = {
        "failure_category": RetryFailureCategory.TRANSIENT,
        "retry_eligible": True,
        "execution_outcome": RetryExecutionOutcome.NOT_STARTED,
        "retry_safety": RetrySafety.SAFE,
        "source": RetryClassificationSource.EXECUTION_BOUNDARY,
        "attempt": 1,
        "correlation_id": "corr-1",
    }
    data[field] = "invalid"

    with pytest.raises(ValueError):
        RetryClassification(**data)


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_retry_classification_rejects_invalid_attempt(value):
    with pytest.raises(ValueError):
        RetryClassification(
            failure_category=RetryFailureCategory.TRANSIENT,
            retry_eligible=True,
            execution_outcome=RetryExecutionOutcome.NOT_STARTED,
            retry_safety=RetrySafety.SAFE,
            source=RetryClassificationSource.EXECUTION_BOUNDARY,
            attempt=value,
            correlation_id="corr-1",
        )


@pytest.mark.parametrize("value", ["", " ", None, 123])
def test_retry_classification_rejects_invalid_correlation_id(value):
    with pytest.raises(ValueError):
        RetryClassification(
            failure_category=RetryFailureCategory.TRANSIENT,
            retry_eligible=True,
            execution_outcome=RetryExecutionOutcome.NOT_STARTED,
            retry_safety=RetrySafety.SAFE,
            source=RetryClassificationSource.EXECUTION_BOUNDARY,
            attempt=1,
            correlation_id=value,
        )


@pytest.mark.parametrize("value", [0, 1, "true", None])
def test_retry_classification_rejects_non_boolean_eligibility(value):
    with pytest.raises(ValueError):
        RetryClassification(
            failure_category=RetryFailureCategory.TRANSIENT,
            retry_eligible=value,
            execution_outcome=RetryExecutionOutcome.NOT_STARTED,
            retry_safety=RetrySafety.SAFE,
            source=RetryClassificationSource.EXECUTION_BOUNDARY,
            attempt=1,
            correlation_id="corr-1",
        )


def test_authorization_failure_can_be_represented_without_retry_eligibility():
    classification = RetryClassification(
        failure_category=RetryFailureCategory.AUTHORIZATION,
        retry_eligible=False,
        execution_outcome=RetryExecutionOutcome.NOT_STARTED,
        retry_safety=RetrySafety.UNKNOWN,
        source=RetryClassificationSource.ORCHESTRATION,
        attempt=1,
        correlation_id="corr-auth",
    )

    assert classification.retry_eligible is False


def test_ambiguous_outcome_can_be_represented_conservatively():
    classification = RetryClassification(
        failure_category=RetryFailureCategory.EXECUTION,
        retry_eligible=False,
        execution_outcome=RetryExecutionOutcome.AMBIGUOUS,
        retry_safety=RetrySafety.UNKNOWN,
        source=RetryClassificationSource.EXECUTION_BOUNDARY,
        attempt=1,
        correlation_id="corr-ambiguous",
    )

    assert classification.execution_outcome is RetryExecutionOutcome.AMBIGUOUS
    assert classification.retry_eligible is False
