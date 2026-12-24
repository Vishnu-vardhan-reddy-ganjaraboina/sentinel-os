import pytest

from sentinel.application import Application
from sentinel.devices.secure_runtime import SecureDeviceRuntimeService
from sentinel.execution.runtime import ExecutionRuntimeService
from sentinel.runtime import Runtime


def test_initial_state() -> None:
    application = Application()

    assert application.running is False


def test_start() -> None:
    application = Application()

    kernel = application.start()

    assert application.running is True
    assert application.kernel is kernel

    application.shutdown()


def test_double_start_raises() -> None:
    application = Application()

    application.start()

    with pytest.raises(RuntimeError):
        application.start()

    application.shutdown()


def test_shutdown() -> None:
    application = Application()

    application.start()
    application.shutdown()

    assert application.running is False


def test_application_can_restart_with_a_new_kernel_authority() -> None:
    application = Application()
    first_view = application.start()
    first_kernel = application._bootstrap.kernel
    runtime_service = first_kernel.get_typed("execution", ExecutionRuntimeService)
    old_authority = runtime_service._lifecycle_authority
    application.shutdown()

    second_view = application.start()
    second_kernel = application._bootstrap.kernel
    try:
        assert second_view is not first_view
        assert second_kernel is not first_kernel
        assert runtime_service is second_kernel.get_typed(
            "execution", ExecutionRuntimeService
        )
        assert runtime_service._lifecycle_authority is not old_authority
        with pytest.raises(PermissionError, match="kernel"):
            runtime_service._initialize_from_lifecycle(old_authority)
        with pytest.raises(PermissionError, match="kernel"):
            runtime_service._shutdown_from_lifecycle(old_authority)
    finally:
        application.shutdown()


def test_bootstrap_retries_after_failed_first_start() -> None:
    from sentinel.kernel.bootstrap import Bootstrap
    from sentinel.kernel.service import Service

    class FailOnce(Service):
        def __init__(self) -> None:
            super().__init__("fail-once")
            self.attempts = 0

        def initialize(self) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("first start failure")

        def shutdown(self) -> None:
            return None

    service = FailOnce()
    application = Application(bootstrap=Bootstrap((service,)))
    with pytest.raises(RuntimeError, match="first start failure"):
        application.start()
    kernel_view = application.start()
    try:
        assert kernel_view.running("fail-once")
        assert service.attempts == 2
    finally:
        application.shutdown()


def test_application_retains_failed_shutdown_for_retry() -> None:
    from sentinel.kernel.bootstrap import Bootstrap
    from sentinel.kernel.service import Service

    class FailShutdownOnce(Service):
        def __init__(self) -> None:
            super().__init__("shutdown-retry")
            self.shutdown_attempts = 0

        def initialize(self) -> None:
            return None

        def shutdown(self) -> None:
            self.shutdown_attempts += 1
            if self.shutdown_attempts == 1:
                raise RuntimeError("controlled shutdown failure")

    service = FailShutdownOnce()
    application = Application(bootstrap=Bootstrap((service,)))
    application.start()
    with pytest.raises(RuntimeError, match="controlled shutdown failure"):
        application.shutdown()
    application.shutdown()
    assert service.shutdown_attempts == 2
    assert application.running is False


def test_shutdown_without_start_raises() -> None:
    application = Application()

    with pytest.raises(RuntimeError):
        application.shutdown()


def test_context_manager() -> None:
    with Application() as application:
        assert application.running is True

    assert application.running is False


def test_execution_service_is_registered() -> None:
    application = Application()

    kernel = application.start()

    assert kernel.get("execution") is not None
    assert kernel.running("execution") is True

    application.shutdown()


def test_execution_service_stops_on_shutdown() -> None:
    application = Application()

    kernel = application.start()

    assert kernel.get("execution") is not None
    assert kernel.running("execution") is True

    application.shutdown()

    assert application.running is False
    assert kernel.running("execution") is False


def test_task_facing_runtime_cannot_shutdown_application_execution() -> None:
    application = Application()
    kernel = application.start()
    runtime = application.execution

    assert not hasattr(kernel, "shutdown")
    assert not hasattr(application.bootstrap, "shutdown")
    assert not hasattr(application.bootstrap, "create_kernel")
    with pytest.raises(PermissionError, match="lifecycle-controlled"):
        runtime.shutdown()
    assert not hasattr(runtime.execution.executor, "shutdown")
    assert not hasattr(runtime.execution.process_manager, "shutdown")
    assert kernel.running("execution") is True

    application.shutdown()
    assert kernel.running("execution") is False


def test_orchestration_service_is_registered() -> None:
    application = Application()

    kernel = application.start()

    assert kernel.get("orchestration") is not None
    assert kernel.running("orchestration") is True

    application.shutdown()


def test_orchestration_service_stops_on_shutdown() -> None:
    application = Application()

    kernel = application.start()

    assert kernel.running("orchestration") is True

    application.shutdown()

    assert application.running is False
    assert kernel.running("orchestration") is False


def test_memory_service_is_registered() -> None:
    application = Application()

    kernel = application.start()

    assert kernel.get("memory") is not None
    assert kernel.running("memory") is True

    application.shutdown()


def test_memory_service_stops_on_shutdown() -> None:
    application = Application()

    kernel = application.start()

    assert kernel.running("memory") is True

    application.shutdown()

    assert application.running is False
    assert kernel.running("memory") is False


def test_knowledge_service_is_registered() -> None:
    application = Application()

    kernel = application.start()

    knowledge = kernel.get("knowledge")

    assert knowledge is not None
    assert kernel.running("knowledge") is True

    application.shutdown()


def test_knowledge_service_stops_on_shutdown() -> None:
    application = Application()

    kernel = application.start()

    assert kernel.running("knowledge") is True

    application.shutdown()

    assert application.running is False
    assert kernel.running("knowledge") is False


def test_start_failure_leaves_application_stopped() -> None:
    from sentinel.kernel.bootstrap import Bootstrap
    from sentinel.kernel.service import Service

    class FailingService(Service):
        def __init__(self) -> None:
            super().__init__("failing")

        def initialize(self) -> None:
            raise RuntimeError("startup failed")

        def shutdown(self) -> None:
            pass

    application = Application(bootstrap=Bootstrap(services=(FailingService(),)))

    with pytest.raises(
        RuntimeError,
        match="startup failed",
    ):
        application.start()

    assert application.running is False


def test_failed_start_can_be_retried() -> None:
    from sentinel.kernel.bootstrap import Bootstrap
    from sentinel.kernel.service import Service

    class FailingService(Service):
        def __init__(self) -> None:
            super().__init__("failing")

        def initialize(self) -> None:
            raise RuntimeError("startup failed")

        def shutdown(self) -> None:
            pass

    application = Application(bootstrap=Bootstrap(services=(FailingService(),)))

    with pytest.raises(RuntimeError):
        application.start()

    assert application.running is False

    with pytest.raises(RuntimeError):
        application.start()


def test_application_exposes_runtime() -> None:
    application = Application()

    runtime = application.runtime

    assert isinstance(runtime, Runtime)
    assert len(runtime) == 8


def test_application_runtime_contains_core_services() -> None:
    application = Application()

    runtime = application.runtime

    assert runtime.get("execution") is not None
    assert runtime.get("workflows") is application.workflows
    assert runtime.get("scheduler") is application.scheduler
    assert runtime.get("plugins") is application.plugins
    assert runtime.get("devices") is application.devices
    assert isinstance(application.devices, SecureDeviceRuntimeService)
    assert runtime.get("orchestration") is not None
    assert runtime.get("memory") is not None
    assert runtime.get("knowledge") is not None


def test_application_knowledge_uses_runtime() -> None:
    application = Application()

    knowledge = application.knowledge

    assert knowledge is application.runtime.get("knowledge").knowledge


def test_external_bootstrap_has_no_runtime() -> None:
    from sentinel.kernel.bootstrap import Bootstrap

    application = Application(
        bootstrap=Bootstrap(),
    )

    with pytest.raises(
        RuntimeError,
        match="Runtime is not available",
    ):
        _ = application.runtime


def test_application_runtime_services_match_kernel_services() -> None:
    application = Application()
    kernel = application.start()

    assert application.runtime.execution is kernel.get("execution")
    assert application.runtime.workflows is kernel.get("workflows")
    assert application.runtime.scheduler is kernel.get("scheduler")
    assert application.runtime.plugins is kernel.get("plugins")
    assert application.runtime.devices is kernel.get("devices")
    assert application.devices is kernel.get("devices")
    assert application.runtime.orchestration is kernel.get("orchestration")
    assert application.runtime.memory is kernel.get("memory")
    assert application.runtime.knowledge is kernel.get("knowledge")

    application.shutdown()


def test_application_runtime_services_are_running() -> None:
    application = Application()
    application.start()

    assert application.runtime.execution.health()["healthy"] is True
    assert application.runtime.orchestration.health()["healthy"] is True
    assert application.runtime.memory.health()["healthy"] is True
    assert application.runtime.knowledge.health()["healthy"] is True

    application.shutdown()


def test_application_exposes_execution_runtime() -> None:
    application = Application()

    assert application.execution is application.runtime.execution


def test_application_exposes_orchestration_runtime() -> None:
    application = Application()

    assert application.orchestration is application.runtime.orchestration


def test_application_exposes_memory_runtime() -> None:
    application = Application()

    assert application.memory is application.runtime.memory


def test_application_exposes_knowledge_runtime() -> None:
    application = Application()

    assert application.knowledge_runtime is application.runtime.knowledge


def test_application_exposes_platform() -> None:
    application = Application()

    assert application.platform is not None


def test_application_platform_is_stable() -> None:
    application = Application()

    assert application.platform is application.platform


def test_application_platform_can_manage_applications() -> None:
    application = Application()
    managed = Application()

    application.platform.register_application(
        "managed",
        managed,
    )

    assert application.platform.application("managed") is managed



def test_plugin_service_follows_kernel_lifecycle_and_fails_closed() -> None:
    application = Application()
    kernel = application.start()

    try:
        assert kernel.running("plugins") is True
        assert application.plugins.health()["healthy"] is True
        assert application.plugins.health()["authenticated"] is False

        with pytest.raises(
            PermissionError,
            match="Authenticated plugin services are unavailable",
        ):
            application.plugins.list_plugins("invalid-session")
    finally:
        application.shutdown()

    assert kernel.running("plugins") is False

    with pytest.raises(RuntimeError, match="shutting down"):
        application.plugins.list_plugins("invalid-session")

def test_plugin_service_reopens_after_application_restart() -> None:
    application = Application()
    first_kernel = application.start()
    plugin_service = application.plugins

    assert first_kernel.running("plugins")
    assert plugin_service.health()["healthy"] is True

    application.shutdown()

    assert plugin_service.health()["healthy"] is False
    with pytest.raises(RuntimeError, match="shutting down"):
        plugin_service.list_plugins("invalid-session")

    second_kernel = application.start()
    try:
        assert second_kernel.get("plugins") is plugin_service
        assert second_kernel.running("plugins")
        assert application.plugins.health()["healthy"] is True
    finally:
        application.shutdown()
