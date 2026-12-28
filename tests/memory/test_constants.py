from sentinel.memory.constants import (
    DEFAULT_IMPORTANCE,
    DEFAULT_MEMORY_VERSION,
    DEFAULT_TTL,
    MemoryStatus,
    MemoryType,
)


def test_memory_defaults_are_stable() -> None:
    assert DEFAULT_MEMORY_VERSION == "1.0.0"
    assert DEFAULT_IMPORTANCE == 1
    assert DEFAULT_TTL is None


def test_memory_type_values_are_stable() -> None:
    assert {item.value for item in MemoryType} == {
        "working", "short_term", "long_term", "episodic", "semantic"
    }


def test_memory_status_values_are_stable() -> None:
    assert {item.value for item in MemoryStatus} == {
        "active", "archived", "deleted"
    }
