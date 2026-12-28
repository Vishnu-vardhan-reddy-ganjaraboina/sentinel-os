import pytest

from sentinel.core.exceptions import SentinelError
from sentinel.memory.exceptions import (
    InvalidMemoryError,
    MemoryAlreadyExistsError,
    MemoryArchivedError,
    MemoryError,
    MemoryExpiredError,
    MemoryNotFoundError,
)


@pytest.mark.parametrize(
    "exception_type",
    [
        MemoryError,
        MemoryNotFoundError,
        MemoryAlreadyExistsError,
        MemoryExpiredError,
        MemoryArchivedError,
        InvalidMemoryError,
    ],
)
def test_memory_exceptions_share_domain_base(exception_type: type[Exception]) -> None:
    assert issubclass(exception_type, MemoryError)
    assert issubclass(exception_type, SentinelError)


def test_memory_exception_preserves_message() -> None:
    error = MemoryNotFoundError("missing entry")
    assert str(error) == "missing entry"
