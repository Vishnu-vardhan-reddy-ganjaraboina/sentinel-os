from threading import Event, Thread

import pytest

from sentinel.capabilities.capability import BaseCapability
from sentinel.capabilities.constants import CapabilityCategory
from sentinel.capabilities.exceptions import (
    CapabilityDisabledError,
)
from sentinel.capabilities.manager import CapabilityManager
from sentinel.capabilities.metadata import CapabilityMetadata
from tests.security_fixtures import capability_rule, identity, policy_for


class DummyCapability(BaseCapability):

    def __init__(self):
        super().__init__(
            CapabilityMetadata(
                capability_id="dummy.echo",
                name="Dummy",
                description="Echo capability",
                category=CapabilityCategory.CUSTOM,
            )
        )

    def run(self, **kwargs):
        return kwargs


def authorized_manager(capability: BaseCapability) -> CapabilityManager:
    manager = CapabilityManager(
        action_policy=policy_for(capability_rule(capability.id))
    )
    manager.register(capability)
    return manager


def test_properties():
    capability = DummyCapability()

    assert capability.id == "dummy.echo"
    assert capability.name == "Dummy"
    assert capability.enabled


def test_execute():
    capability = DummyCapability()

    manager = authorized_manager(capability)
    result = manager.execute("dummy.echo", identity=identity, value=10)

    assert result["value"] == 10


def test_disable():
    capability = DummyCapability()

    capability.disable()

    assert capability.enabled is False

    manager = authorized_manager(capability)
    with pytest.raises(CapabilityDisabledError):
        manager.execute("dummy.echo", identity=identity)


def test_direct_capability_execution_requires_manager_policy():
    capability = DummyCapability()

    with pytest.raises(PermissionError, match="authorized manager"):
        capability.execute()


def test_enable():
    capability = DummyCapability()

    capability.disable()
    capability.enable()

    assert capability.enabled is True


def test_metadata():
    capability = DummyCapability()

    assert capability.metadata.capability_id == "dummy.echo"

def test_disabled_error_is_not_transformed() -> None:
    capability = DummyCapability()

    capability.disable()

    manager = authorized_manager(capability)
    with pytest.raises(CapabilityDisabledError):
        manager.execute("dummy.echo", identity=identity)

def test_disable_rejects_new_execution_but_allows_admitted_run() -> None:
    entered_run = Event()
    release_run = Event()

    class BlockingCapability(DummyCapability):
        def run(self, **kwargs):
            entered_run.set()
            if not release_run.wait(timeout=5):
                raise TimeoutError("Test did not release the running capability.")
            return kwargs

    capability = BlockingCapability()
    manager = authorized_manager(capability)
    result_holder = {}
    error_holder = {}

    def execute_in_thread() -> None:
        try:
            result_holder["result"] = manager.execute(
                "dummy.echo", identity=identity, value=10
            )
        except Exception as exc:
            error_holder["error"] = exc

    worker = Thread(target=execute_in_thread)
    worker.start()

    try:
        assert entered_run.wait(timeout=5), "Execution did not enter run()."

        capability.disable()

        with pytest.raises(CapabilityDisabledError):
            manager.execute("dummy.echo", identity=identity, value=20)

        release_run.set()
        worker.join(timeout=5)

        assert not worker.is_alive(), "Worker thread did not finish."
        assert "error" not in error_holder
        assert result_holder["result"] == {"value": 10}
        assert capability.enabled is False
    finally:
        release_run.set()
        worker.join(timeout=5)

def test_metadata_property_returns_isolated_snapshot() -> None:
    capability = DummyCapability()

    metadata = capability.metadata
    metadata.name = "Modified"
    metadata.enabled = False
    metadata.permissions.append("admin")
    metadata.input_schema["type"] = "string"

    assert capability.name == "Dummy"
    assert capability.enabled is True
    assert "admin" not in capability.metadata.permissions
    assert capability.metadata.input_schema == {}


def test_constructor_copies_supplied_metadata() -> None:
    metadata = CapabilityMetadata(
        capability_id="dummy.echo",
        name="Dummy",
        description="Echo capability",
        category=CapabilityCategory.CUSTOM,
    )

    capability = DummyCapability.__new__(DummyCapability)
    BaseCapability.__init__(capability, metadata)

    metadata.name = "Modified"
    metadata.enabled = False

    assert capability.name == "Dummy"
    assert capability.enabled is True


def test_concurrent_enable_disable() -> None:
    from concurrent.futures import ThreadPoolExecutor

    capability = DummyCapability()

    def enable() -> None:
        capability.enable()

    def disable() -> None:
        capability.disable()

    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = []

        for _ in range(100):
            futures.append(executor.submit(enable))
            futures.append(executor.submit(disable))

        for future in futures:
            future.result()

    assert isinstance(capability.enabled, bool)


def test_concurrent_execution_and_disable() -> None:
    from concurrent.futures import ThreadPoolExecutor

    capability = DummyCapability()
    manager = authorized_manager(capability)

    def execute() -> None:
        try:
            manager.execute("dummy.echo", identity=identity, value=1)
        except CapabilityDisabledError:
            pass

    def disable() -> None:
        capability.disable()

    with ThreadPoolExecutor(max_workers=16) as executor:
        futures = []

        for _ in range(100):
            futures.append(executor.submit(execute))
            futures.append(executor.submit(disable))

        for future in futures:
            future.result()

    assert capability.enabled is False
