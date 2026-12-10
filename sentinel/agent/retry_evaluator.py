from dataclasses import dataclass
from enum import StrEnum

from sentinel.agent.contracts import (
    RetryClassification,
    RetryClassificationSource,
    RetryExecutionOutcome,
    RetryFailureCategory,
    RetrySafety,
)


class RetryDecisionStatus(StrEnum):
    REJECT = "reject"
    RETRY_CANDIDATE = "retry_candidate"


class RetryRejectionReason(StrEnum):
    INVALID_CLASSIFICATION = "invalid_classification"
    PROVENANCE_UNVERIFIED = "provenance_unverified"
    UNTRUSTED_SOURCE = "untrusted_source"
    NOT_ELIGIBLE = "not_eligible"
    CATEGORY_NOT_ALLOWED = "category_not_allowed"
    OUTCOME_NOT_SAFE = "outcome_not_safe"
    SAFETY_NOT_ACCEPTED = "safety_not_accepted"


@dataclass(frozen=True, slots=True)
class RetryDecision:
    status: RetryDecisionStatus
    reason: RetryRejectionReason | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, RetryDecisionStatus):
            raise ValueError("Invalid retry decision status")

        if self.status is RetryDecisionStatus.REJECT:
            if not isinstance(self.reason, RetryRejectionReason):
                raise ValueError("Rejected decisions require a rejection reason")
        elif self.reason is not None:
            raise ValueError("Candidate decisions must not have a rejection reason")


def _reject(reason: RetryRejectionReason) -> RetryDecision:
    return RetryDecision(
        status=RetryDecisionStatus.REJECT,
        reason=reason,
    )


def evaluate_retry(
    classification: RetryClassification | None,
    *,
    provenance_verified: bool,
) -> RetryDecision:
    """Evaluate retry candidacy without dispatching or consuming budgets."""

    if not isinstance(classification, RetryClassification):
        return _reject(RetryRejectionReason.INVALID_CLASSIFICATION)

    if type(provenance_verified) is not bool or not provenance_verified:
        return _reject(RetryRejectionReason.PROVENANCE_UNVERIFIED)

    if classification.source is RetryClassificationSource.UNTRUSTED:
        return _reject(RetryRejectionReason.UNTRUSTED_SOURCE)

    if classification.retry_eligible is not True:
        return _reject(RetryRejectionReason.NOT_ELIGIBLE)

    if classification.failure_category is not RetryFailureCategory.TRANSIENT:
        return _reject(RetryRejectionReason.CATEGORY_NOT_ALLOWED)

    if classification.execution_outcome is not RetryExecutionOutcome.NOT_STARTED:
        return _reject(RetryRejectionReason.OUTCOME_NOT_SAFE)

    if classification.retry_safety not in (
        RetrySafety.SAFE,
        RetrySafety.IDEMPOTENT,
    ):
        return _reject(RetryRejectionReason.SAFETY_NOT_ACCEPTED)

    return RetryDecision(
        status=RetryDecisionStatus.RETRY_CANDIDATE,
    )
