from inspect import isabstract

from sentinel.memory.interfaces import Memory, MemoryEntry


def test_memory_contracts_are_abstract() -> None:
    assert isabstract(Memory)
    assert isabstract(MemoryEntry)


def test_memory_entry_declares_required_lifecycle_contract() -> None:
    required = {
        "id",
        "content",
        "importance",
        "memory_type",
        "status",
        "created_at",
        "last_accessed",
        "expired",
        "touch",
        "archive",
        "delete",
        "to_dict",
    }
    assert required.issubset(set(MemoryEntry.__abstractmethods__))
