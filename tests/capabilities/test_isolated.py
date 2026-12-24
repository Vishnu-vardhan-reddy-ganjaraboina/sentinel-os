from sentinel.capabilities.constants import CapabilityCategory
from sentinel.capabilities.isolated import IsolatedCapability
from sentinel.capabilities.manager import CapabilityManager
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.execution.isolated_worker import IsolatedWorker
from tests.security_fixtures import (
    capability_rule,
    identity,
    policy_for,
    worker_rule,
)


def test_isolated_capability_executes_in_worker_process():
    policy = policy_for(capability_rule("isolated-add"), worker_rule())
    capability = IsolatedCapability(
        CapabilityMetadata(
            capability_id="isolated-add",
            name="Isolated Add",
            description="Adds two values in a worker.",
            category=CapabilityCategory.CUSTOM,
        ),
        worker=IsolatedWorker(
            allowed_modules={"tests.execution.worker_fixtures"},
            action_policy=policy,
        ),
        callable_ref="tests.execution.worker_fixtures:add",
    )
    manager = CapabilityManager(action_policy=policy)
    manager.register(capability)
    assert manager.execute("isolated-add", identity=identity, a=20, b=22) == 42
