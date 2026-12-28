import pytest

from sentinel.orchestration.exceptions import (
    OrchestrationAuthorizationError,
    OrchestrationError,
    OrchestrationExecutionError,
    OrchestrationValidationError,
)


@pytest.mark.parametrize(
    "exception_type",
    [
        OrchestrationValidationError,
        OrchestrationAuthorizationError,
        OrchestrationExecutionError,
    ],
)
def test_orchestration_errors_share_base(exception_type: type[Exception]) -> None:
    assert issubclass(exception_type, OrchestrationError)
    assert issubclass(exception_type, Exception)


def test_orchestration_error_preserves_message() -> None:
    error = OrchestrationExecutionError("execution failed")
    assert str(error) == "execution failed"
