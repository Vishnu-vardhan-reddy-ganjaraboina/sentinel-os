from sentinel.execution.constants import DEFAULT_PRIORITY
from sentinel.execution.task import Task


def add(a: int, b: int) -> int:
    return a + b


def test_task_creation():
    task = Task(
        callback=add,
        args=(2, 3),
    )

    assert task.name == "add"
    assert task.priority == DEFAULT_PRIORITY
    import pytest

    with pytest.raises(PermissionError, match="admitted executor"):
        task.execute()


def test_custom_name():
    task = Task(
        callback=add,
        name="addition",
    )

    assert task.name == "addition"


def test_invalid_priority():
    import pytest

    with pytest.raises(ValueError):
        Task(
            callback=add,
            priority=100,
        )


def test_invalid_timeout():
    import pytest

    with pytest.raises(ValueError):
        Task(
            callback=add,
            timeout=0,
        )


def test_invalid_callback():
    import pytest

    with pytest.raises(TypeError):
        Task(callback=123)  # type: ignore


def test_to_dict():
    task = Task(callback=add)

    data = task.to_dict()

    assert data["name"] == "add"
    assert "task_id" in data
    assert "created_at" in data


def test_str():
    task = Task(callback=add)

    assert "Task(" in str(task)

def test_retries_can_be_configured() -> None:
    task = Task(
        callback=add,
        retries=3,
    )

    assert task.retries == 3


def test_negative_retries_are_rejected() -> None:
    import pytest

    with pytest.raises(ValueError):
        Task(
            callback=add,
            retries=-1,
        )


def test_timeout_can_be_configured() -> None:
    task = Task(
        callback=add,
        timeout=10,
    )

    assert task.timeout == 10
