from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from sentinel.control_plane.audit import (
    ControlAuditEvent,
    InMemoryControlAuditRecorder,
    PersistentControlAuditRecorder,
    SQLiteControlAuditRecorder,
)
from sentinel.control_plane.audit_query import ControlAuditQuery
from sentinel.control_plane.audit_store import ControlAuditStore


def test_sqlite_control_audit_recorder_persists_and_closes_connections(
    tmp_path: Path,
) -> None:
    from sentinel.control_plane.sqlite_audit_store import SQLiteControlAuditStore

    database = tmp_path / "control-audit.sqlite3"
    recorder = SQLiteControlAuditRecorder(database)
    event = ControlAuditEvent(
        caller_id="user-1",
        caller_type="user",
        command="system.health",
        success=True,
        data={"metadata": {"resource": "runtime"}},
    )

    recorder.record(event)

    store = SQLiteControlAuditStore(database)
    try:
        persisted = store.events()
    finally:
        store.close()

    assert persisted == (event,)
    assert recorder.database == database.resolve()
    assert persisted[0].data == {"metadata": {"resource": "runtime"}}


def test_sqlite_control_audit_recorder_rejects_invalid_event(
    tmp_path: Path,
) -> None:
    recorder = SQLiteControlAuditRecorder(tmp_path / "control-audit.sqlite3")

    with pytest.raises(TypeError, match="ControlAuditEvent"):
        recorder.record(object())  # type: ignore[arg-type]


def test_audit_event_defaults() -> None:
    event = ControlAuditEvent(
        caller_id="test-user",
        caller_type="user",
        command="service.status",
        success=True,
    )

    assert event.caller_id == "test-user"
    assert event.caller_type == "user"
    assert event.command == "service.status"
    assert event.success is True
    assert event.error is None
    assert event.data == {}
    assert event.timestamp.tzinfo is not None


def test_audit_event_accepts_data() -> None:
    event = ControlAuditEvent(
        caller_id="agent-1",
        caller_type="agent",
        command="service.restart",
        success=True,
        data={"service": "execution"},
    )

    assert event.data == {
        "service": "execution",
    }


def test_audit_event_data_is_isolated() -> None:
    data = {
        "service": "execution",
    }

    event = ControlAuditEvent(
        caller_id="agent-1",
        caller_type="agent",
        command="service.restart",
        success=True,
        data=data,
    )

    data["service"] = "memory"

    assert event.data["service"] == "execution"


@pytest.mark.parametrize(
    "field,value",
    [
        ("caller_id", ""),
        ("caller_id", "   "),
        ("caller_type", ""),
        ("caller_type", "   "),
        ("command", ""),
        ("command", "   "),
    ],
)
def test_audit_event_rejects_empty_required_fields(
    field: str,
    value: str,
) -> None:
    kwargs = {
        "caller_id": "caller",
        "caller_type": "user",
        "command": "service.status",
        "success": True,
        field: value,
    }

    with pytest.raises(ValueError):
        ControlAuditEvent(**kwargs)  # type: ignore[arg-type]


def test_audit_event_rejects_success_with_error() -> None:
    with pytest.raises(ValueError):
        ControlAuditEvent(
            caller_id="user",
            caller_type="user",
            command="service.status",
            success=True,
            error="unexpected",
        )


def test_audit_event_rejects_failure_without_error() -> None:
    with pytest.raises(ValueError):
        ControlAuditEvent(
            caller_id="user",
            caller_type="user",
            command="service.status",
            success=False,
        )


def test_audit_event_requires_timezone_aware_timestamp() -> None:
    with pytest.raises(ValueError):
        ControlAuditEvent(
            caller_id="user",
            caller_type="user",
            command="service.status",
            success=True,
            timestamp=datetime.now(),
        )


def test_audit_event_accepts_timezone_aware_timestamp() -> None:
    timestamp = datetime.now(UTC)

    event = ControlAuditEvent(
        caller_id="user",
        caller_type="user",
        command="service.status",
        success=True,
        timestamp=timestamp,
    )

    assert event.timestamp == timestamp


def test_in_memory_recorder_stores_events() -> None:
    recorder = InMemoryControlAuditRecorder()

    event = ControlAuditEvent(
        caller_id="user",
        caller_type="user",
        command="service.status",
        success=True,
    )

    recorder.record(event)

    assert recorder.events == (event,)


def test_in_memory_recorder_preserves_order() -> None:
    recorder = InMemoryControlAuditRecorder()

    first = ControlAuditEvent(
        caller_id="user",
        caller_type="user",
        command="service.status",
        success=True,
    )

    second = ControlAuditEvent(
        caller_id="user",
        caller_type="user",
        command="service.health",
        success=True,
    )

    recorder.record(first)
    recorder.record(second)

    assert recorder.events == (
        first,
        second,
    )


def test_in_memory_recorder_rejects_invalid_event() -> None:
    recorder = InMemoryControlAuditRecorder()

    with pytest.raises(TypeError):
        recorder.record(object())  # type: ignore[arg-type]


def test_in_memory_recorder_clear() -> None:
    recorder = InMemoryControlAuditRecorder()

    recorder.record(
        ControlAuditEvent(
            caller_id="user",
            caller_type="user",
            command="service.status",
            success=True,
        )
    )

    recorder.clear()

    assert recorder.events == ()


def test_persistent_recorder_uses_store() -> None:
    class StubStore(ControlAuditStore):
        def __init__(self) -> None:
            self._events: list[ControlAuditEvent] = []

        def events(self) -> tuple[ControlAuditEvent, ...]:
            return tuple(self._events)

        def append(self, event: ControlAuditEvent) -> None:
            self._events.append(event)

        def query(
            self,
            query: ControlAuditQuery,
        ) -> tuple[ControlAuditEvent, ...]:
            return tuple(
                event
                for event in self._events
                if query.command is None or event.command == query.command
            )

    store = StubStore()

    recorder = PersistentControlAuditRecorder(store)

    event = ControlAuditEvent(
        caller_id="user-1",
        caller_type="user",
        command="system.status",
        success=True,
    )

    recorder.record(event)

    assert store.events() == (event,)


def test_persistent_recorder_rejects_invalid_event() -> None:
    class StubStore(ControlAuditStore):
        def append(self, event: ControlAuditEvent) -> None:
            pass

        def events(self) -> tuple[ControlAuditEvent, ...]:
            return ()

        def query(
            self,
            query: ControlAuditQuery,
        ) -> tuple[ControlAuditEvent, ...]:
            return ()

    recorder = PersistentControlAuditRecorder(StubStore())

    with pytest.raises(TypeError):
        recorder.record("invalid")  # type: ignore[arg-type]


def test_audit_event_data_cannot_be_mutated() -> None:
    event = ControlAuditEvent(
        caller_id="user",
        caller_type="user",
        command="service.status",
        success=True,
        data={"service": "execution"},
    )

    with pytest.raises(TypeError):
        cast(dict[str, Any], event.data)["service"] = "memory"


def test_audit_event_nested_data_cannot_be_mutated() -> None:
    event = ControlAuditEvent(
        caller_id="user",
        caller_type="user",
        command="service.status",
        success=True,
        data={"metadata": {"role": "user"}, "tags": ["safe"]},
    )

    with pytest.raises(TypeError):
        cast(dict[str, Any], event.data["metadata"])["role"] = "admin"

    with pytest.raises(AttributeError):
        cast(list[str], event.data["tags"]).append("modified")


def _concurrent_audit_event(index: int) -> ControlAuditEvent:
    return ControlAuditEvent(
        caller_id=f"caller-{index}",
        caller_type="test",
        command="system.status",
        success=True,
        data={"index": index},
    )


def test_in_memory_recorder_supports_concurrent_recording() -> None:
    recorder = InMemoryControlAuditRecorder()

    with ThreadPoolExecutor(max_workers=16) as executor:
        list(
            executor.map(
                recorder.record,
                (_concurrent_audit_event(index) for index in range(200)),
            )
        )

    events = recorder.events
    assert len(events) == 200
    assert {event.caller_id for event in events} == {
        f"caller-{index}" for index in range(200)
    }


def test_in_memory_recorder_supports_concurrent_reading() -> None:
    recorder = InMemoryControlAuditRecorder()

    for index in range(100):
        recorder.record(_concurrent_audit_event(index))

    with ThreadPoolExecutor(max_workers=16) as executor:
        snapshots = list(executor.map(lambda _: recorder.events, range(100)))

    assert all(len(snapshot) == 100 for snapshot in snapshots)


def test_in_memory_recorder_supports_concurrent_record_and_clear() -> None:
    recorder = InMemoryControlAuditRecorder()

    def worker(index: int) -> None:
        recorder.record(_concurrent_audit_event(index))
        if index % 10 == 0:
            recorder.clear()

    with ThreadPoolExecutor(max_workers=16) as executor:
        list(executor.map(worker, range(200)))

    assert isinstance(recorder.events, tuple)


@pytest.mark.parametrize(
    "field,value",
    [
        ("caller_id", 123),
        ("caller_type", 123),
        ("command", 123),
    ],
)
def test_audit_event_rejects_non_string_required_fields(
    field: str,
    value: object,
) -> None:
    kwargs = {
        "caller_id": "caller",
        "caller_type": "user",
        "command": "service.status",
        "success": True,
        field: value,
    }

    with pytest.raises(TypeError):
        ControlAuditEvent(**kwargs)  # type: ignore[arg-type]


def test_audit_event_rejects_non_datetime_timestamp() -> None:
    with pytest.raises(TypeError):
        ControlAuditEvent(
            caller_id="user",
            caller_type="user",
            command="service.status",
            success=True,
            timestamp="2026-01-01T00:00:00Z",  # type: ignore[arg-type]
        )


def test_audit_event_rejects_non_mapping_data() -> None:
    with pytest.raises(TypeError):
        ControlAuditEvent(
            caller_id="user",
            caller_type="user",
            command="service.status",
            success=True,
            data=["invalid"],  # type: ignore[arg-type]
        )


def test_audit_event_nested_data_is_isolated() -> None:
    data = {
        "request": {
            "service": "execution",
        },
        "items": ["one", "two"],
    }

    event = ControlAuditEvent(
        caller_id="user",
        caller_type="user",
        command="service.status",
        success=True,
        data=data,
    )

    cast(dict[str, Any], data["request"])["service"] = "memory"
    cast(list[str], data["items"]).append("three")

    assert event.data["request"]["service"] == "execution"
    assert event.data["items"] == ("one", "two")
