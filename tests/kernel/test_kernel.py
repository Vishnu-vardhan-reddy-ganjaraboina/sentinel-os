import pytest

from sentinel.kernel.exceptions import (
    ServiceAlreadyRunningError,
    ServiceNotFoundError,
)
from sentinel.kernel.kernel import Kernel
from sentinel.kernel.service import Service
from sentinel.kernel.service_state import ServiceState


class DummyService(Service):
    """
    Test service used to verify Kernel behavior.
    """

    def __init__(
        self,
        name: str,
        dependencies: tuple[str, ...] = (),
    ) -> None:
        super().__init__(name, dependencies)
        self.initialized = False
        self.stopped = False

    def initialize(self) -> None:
        self.initialized = True

    def shutdown(self) -> None:
        self.stopped = True


class OtherService(Service):
    """
    Different concrete Service type used for get_typed()
    rejection testing.
    """

    def __init__(self, name: str) -> None:
        super().__init__(name)

    def initialize(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


def test_register_service() -> None:
    kernel = Kernel()
    service = DummyService("logger")

    kernel.register(service)

    assert kernel.get("logger") is service
    assert len(kernel) == 1


def test_get_missing_service() -> None:
    kernel = Kernel()

    with pytest.raises(ServiceNotFoundError):
        kernel.get("missing")


def test_boot_starts_services_in_dependency_order() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    database = DummyService("database", ("logger",))
    application = DummyService(
        "application",
        ("database",),
    )

    kernel.register(application)
    kernel.register(database)
    kernel.register(logger)

    kernel.boot()

    assert logger.initialized
    assert database.initialized
    assert application.initialized

    assert kernel.running("logger")
    assert kernel.running("database")
    assert kernel.running("application")


def test_shutdown_stops_services() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    application = DummyService(
        "application",
        ("logger",),
    )

    kernel.register(application)
    kernel.register(logger)

    kernel.boot()
    kernel.shutdown()

    assert logger.stopped
    assert application.stopped


def test_kernel_can_boot_again_after_full_shutdown() -> None:
    kernel = Kernel()
    service = DummyService("restartable")
    kernel.register(service)

    kernel.boot()
    kernel.shutdown()
    kernel.boot()

    assert kernel.running("restartable")

    kernel.shutdown()


def test_services_returns_registered_services() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    brain = DummyService("brain")

    kernel.register(logger)
    kernel.register(brain)

    services = kernel.services()

    assert services == (logger, brain)


def test_get_typed_returns_expected_type() -> None:
    kernel = Kernel()
    logger = DummyService("logger")

    kernel.register(logger)

    result = kernel.get_typed(
        "logger",
        DummyService,
    )

    assert result is logger


def test_get_typed_accepts_parent_service_type() -> None:
    kernel = Kernel()
    logger = DummyService("logger")

    kernel.register(logger)

    result = kernel.get_typed(
        "logger",
        Service,
    )

    assert result is logger


def test_get_typed_rejects_wrong_type() -> None:
    kernel = Kernel()
    logger = DummyService("logger")

    kernel.register(logger)

    with pytest.raises(TypeError):
        kernel.get_typed(
            "logger",
            OtherService,
        )


def test_boot_rolls_back_started_services_on_failure() -> None:
    kernel = Kernel()

    logger = DummyService("logger")

    class FailingService(Service):
        def __init__(self) -> None:
            super().__init__(
                "failing",
                ("logger",),
            )

        def initialize(self) -> None:
            raise RuntimeError("startup failed")

        def shutdown(self) -> None:
            pass

    failing = FailingService()

    kernel.register(failing)
    kernel.register(logger)

    with pytest.raises(RuntimeError, match="startup failed"):
        kernel.boot()

    assert logger.stopped
    assert not kernel.running("logger")


def test_shutdown_continues_when_one_service_fails() -> None:
    kernel = Kernel()

    class FailingShutdownService(Service):
        def __init__(
            self,
            name: str,
            dependencies: tuple[str, ...] = (),
        ) -> None:
            super().__init__(name, dependencies)
            self.initialized = False
            self.stopped = False

        def initialize(self) -> None:
            self.initialized = True

        def shutdown(self) -> None:
            self.stopped = True
            raise RuntimeError("shutdown failed")

    logger = DummyService("logger")

    failing = FailingShutdownService(
        "failing",
        ("logger",),
    )

    application = DummyService(
        "application",
        ("failing",),
    )

    kernel.register(application)
    kernel.register(failing)
    kernel.register(logger)

    kernel.boot()

    with pytest.raises(RuntimeError, match="shutdown failed"):
        kernel.shutdown()

    assert application.stopped
    assert failing.stopped
    assert logger.stopped


def test_health_reports_all_services() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    database = DummyService(
        "database",
        ("logger",),
    )

    kernel.register(logger)
    kernel.register(database)

    health = kernel.health()

    assert health["healthy"] is False
    assert health["services"] == {
        "logger": {"healthy": True},
        "database": {"healthy": True},
    }


def test_health_reports_unhealthy_service() -> None:
    kernel = Kernel()

    class UnhealthyService(Service):
        def __init__(self) -> None:
            super().__init__("unhealthy")

        def initialize(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

        def health(self) -> dict[str, bool]:
            return {"healthy": False}

    healthy = DummyService("healthy")
    unhealthy = UnhealthyService()

    kernel.register(healthy)
    kernel.register(unhealthy)

    health = kernel.health()

    assert health["healthy"] is False
    assert health["services"]["healthy"] == {
        "healthy": True,
    }
    assert health["services"]["unhealthy"] == {
        "healthy": False,
    }


def test_health_is_healthy_after_all_services_start() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    database = DummyService(
        "database",
        ("logger",),
    )

    kernel.register(database)
    kernel.register(logger)

    assert kernel.health()["healthy"] is False

    kernel.boot()

    health = kernel.health()

    assert health["healthy"] is True
    assert health["services"]["logger"]["healthy"] is True
    assert health["services"]["database"]["healthy"] is True


def test_health_is_unhealthy_after_services_stop() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    kernel.register(logger)

    kernel.boot()
    assert kernel.health()["healthy"] is True

    kernel.shutdown()

    health = kernel.health()

    assert health["healthy"] is False
    assert health["services"]["logger"]["healthy"] is True


def test_start_service_with_dependencies() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    database = DummyService(
        "database",
        ("logger",),
    )
    application = DummyService(
        "application",
        ("database",),
    )

    kernel.register(application)
    kernel.register(database)
    kernel.register(logger)

    kernel.start("application")

    assert kernel.running("logger")
    assert kernel.running("database")
    assert kernel.running("application")

    assert logger.initialized
    assert database.initialized
    assert application.initialized


def test_start_service_does_not_restart_running_dependencies() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    database = DummyService(
        "database",
        ("logger",),
    )

    kernel.register(database)
    kernel.register(logger)

    kernel.start("logger")

    logger.initialized = False

    kernel.start("database")

    assert logger.initialized is False
    assert kernel.running("logger")
    assert kernel.running("database")


def test_stop_service() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    kernel.register(logger)

    kernel.start("logger")
    kernel.stop("logger")

    assert logger.stopped
    assert not kernel.running("logger")


def test_stop_service_does_not_stop_dependents() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    application = DummyService(
        "application",
        ("logger",),
    )

    kernel.register(application)
    kernel.register(logger)

    kernel.boot()

    kernel.stop("logger")

    assert not kernel.running("logger")
    assert kernel.running("application")


def test_restart_service() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    kernel.register(logger)

    kernel.start("logger")

    logger.initialized = False
    logger.stopped = False

    kernel.restart("logger")

    assert logger.stopped
    assert logger.initialized
    assert kernel.running("logger")


def test_state_returns_service_state() -> None:
    kernel = Kernel()

    logger = DummyService("logger")
    kernel.register(logger)

    assert kernel.state("logger") is ServiceState.CREATED

    kernel.start("logger")

    assert kernel.state("logger") is ServiceState.RUNNING


def test_start_missing_service_raises() -> None:
    kernel = Kernel()

    with pytest.raises(ServiceNotFoundError):
        kernel.start("missing")


def test_stop_missing_service_raises() -> None:
    kernel = Kernel()

    with pytest.raises(ServiceNotFoundError):
        kernel.stop("missing")


def test_restart_missing_service_raises() -> None:
    kernel = Kernel()

    with pytest.raises(ServiceNotFoundError):
        kernel.restart("missing")


def test_boot_records_rollback_failure_without_hiding_startup_error() -> None:
    kernel = Kernel()

    class CleanupFailingService(DummyService):
        def shutdown(self) -> None:
            raise RuntimeError("cleanup failed")

    class StartupFailingService(Service):
        def __init__(self) -> None:
            super().__init__("startup_failing", ("cleanup_failing",))

        def initialize(self) -> None:
            raise RuntimeError("startup failed")

        def shutdown(self) -> None:
            pass

    cleanup_service = CleanupFailingService("cleanup_failing")
    startup_service = StartupFailingService()

    kernel.register(startup_service)
    kernel.register(cleanup_service)

    with pytest.raises(RuntimeError, match="startup failed") as exc_info:
        kernel.boot()

    assert kernel.state("startup_failing") is ServiceState.FAILED
    assert kernel.state("cleanup_failing") is ServiceState.FAILED

    notes = getattr(exc_info.value, "__notes__", [])
    assert any("cleanup failed" in note for note in notes)


def test_start_records_rollback_failure_without_hiding_startup_error() -> None:
    kernel = Kernel()

    class CleanupFailingService(DummyService):
        def shutdown(self) -> None:
            raise RuntimeError("cleanup failed")

    class StartupFailingService(Service):
        def __init__(self) -> None:
            super().__init__("startup_failing", ("cleanup_failing",))

        def initialize(self) -> None:
            raise RuntimeError("startup failed")

        def shutdown(self) -> None:
            pass

    cleanup_service = CleanupFailingService("cleanup_failing")
    startup_service = StartupFailingService()

    kernel.register(startup_service)
    kernel.register(cleanup_service)

    with pytest.raises(RuntimeError, match="startup failed") as exc_info:
        kernel.start("startup_failing")

    assert kernel.state("startup_failing") is ServiceState.FAILED
    assert kernel.state("cleanup_failing") is ServiceState.FAILED

    notes = getattr(exc_info.value, "__notes__", [])
    assert any("cleanup failed" in note for note in notes)


def test_restart_failure_sets_service_to_failed() -> None:
    kernel = Kernel()

    class FailingRestartService(Service):
        def __init__(self) -> None:
            super().__init__("failing")
            self.initialize_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1
            if self.initialize_calls == 2:
                raise RuntimeError("restart failed")

        def shutdown(self) -> None:
            pass

    service = FailingRestartService()
    kernel.register(service)

    kernel.start("failing")

    with pytest.raises(RuntimeError, match="restart failed"):
        kernel.restart("failing")

    assert service.initialize_calls == 2
    assert kernel.state("failing") is ServiceState.FAILED
    assert not kernel.running("failing")


def test_failed_restart_can_be_retried() -> None:
    kernel = Kernel()

    class RecoveringService(Service):
        def __init__(self) -> None:
            super().__init__("recovering")
            self.initialize_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1
            if self.initialize_calls == 2:
                raise RuntimeError("temporary restart failure")

        def shutdown(self) -> None:
            pass

    service = RecoveringService()
    kernel.register(service)

    kernel.start("recovering")

    with pytest.raises(RuntimeError, match="temporary restart failure"):
        kernel.restart("recovering")

    assert kernel.state("recovering") is ServiceState.FAILED

    kernel.start("recovering")

    assert service.initialize_calls == 3
    assert kernel.state("recovering") is ServiceState.RUNNING
    assert kernel.running("recovering")


def test_restart_failure_preserves_running_dependencies() -> None:
    kernel = Kernel()

    class FailingApplication(Service):
        def __init__(self) -> None:
            super().__init__("application", ("database",))
            self.initialize_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1
            if self.initialize_calls == 2:
                raise RuntimeError("application restart failed")

        def shutdown(self) -> None:
            pass

    logger = DummyService("logger")
    database = DummyService("database", ("logger",))
    application = FailingApplication()

    kernel.register(application)
    kernel.register(database)
    kernel.register(logger)

    kernel.boot()

    with pytest.raises(
        RuntimeError,
        match="application restart failed",
    ):
        kernel.restart("application")

    assert kernel.state("application") is ServiceState.FAILED
    assert not kernel.running("application")

    assert kernel.running("database")
    assert kernel.running("logger")


def test_failed_boot_can_be_retried() -> None:
    kernel = Kernel()

    logger = DummyService("logger")

    class RecoveringService(Service):
        def __init__(self) -> None:
            super().__init__("recovering", ("logger",))
            self.initialize_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1
            if self.initialize_calls == 1:
                raise RuntimeError("temporary startup failure")

        def shutdown(self) -> None:
            pass

    recovering = RecoveringService()

    kernel.register(recovering)
    kernel.register(logger)

    with pytest.raises(
        RuntimeError,
        match="temporary startup failure",
    ):
        kernel.boot()

    assert kernel.state("recovering") is ServiceState.FAILED
    assert kernel.state("logger") is ServiceState.STOPPED

    kernel.boot()

    assert kernel.state("recovering") is ServiceState.RUNNING
    assert kernel.state("logger") is ServiceState.RUNNING
    assert kernel.running("recovering")
    assert kernel.running("logger")


def test_concurrent_kernel_start_only_starts_once() -> None:
    from threading import Thread

    kernel = Kernel()

    class CountingService(Service):
        def __init__(self) -> None:
            super().__init__("counting")
            self.initialize_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1

        def shutdown(self) -> None:
            pass

    service = CountingService()
    kernel.register(service)

    errors: list[Exception] = []

    def start_service() -> None:
        try:
            kernel.start("counting")
        except Exception as exc:
            errors.append(exc)

    threads = [Thread(target=start_service) for _ in range(10)]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    assert service.initialize_calls == 1
    assert kernel.running("counting")
    assert errors == []


def test_concurrent_kernel_stop_only_stops_once() -> None:
    from threading import Thread

    kernel = Kernel()

    class CountingService(Service):
        def __init__(self) -> None:
            super().__init__("counting")
            self.shutdown_calls = 0

        def initialize(self) -> None:
            pass

        def shutdown(self) -> None:
            self.shutdown_calls += 1

    service = CountingService()
    kernel.register(service)
    kernel.start("counting")

    errors: list[Exception] = []

    def stop_service() -> None:
        try:
            kernel.stop("counting")
        except Exception as exc:
            errors.append(exc)

    threads = [Thread(target=stop_service) for _ in range(10)]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    assert service.shutdown_calls == 1
    assert not kernel.running("counting")
    assert len(errors) == 9


def test_concurrent_kernel_restart_is_serialized() -> None:
    from threading import Thread

    kernel = Kernel()

    class CountingService(Service):
        def __init__(self) -> None:
            super().__init__("counting")
            self.initialize_calls = 0
            self.shutdown_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1

        def shutdown(self) -> None:
            self.shutdown_calls += 1

    service = CountingService()
    kernel.register(service)
    kernel.start("counting")

    errors: list[Exception] = []

    def restart_service() -> None:
        try:
            kernel.restart("counting")
        except Exception as exc:
            errors.append(exc)

    threads = [Thread(target=restart_service) for _ in range(10)]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    assert service.initialize_calls == 11
    assert service.shutdown_calls == 10
    assert kernel.running("counting")
    assert errors == []


def test_concurrent_kernel_boot_is_serialized() -> None:
    from threading import Thread

    kernel = Kernel()

    class CountingService(Service):
        def __init__(self) -> None:
            super().__init__("counting")
            self.initialize_calls = 0

        def initialize(self) -> None:
            self.initialize_calls += 1

        def shutdown(self) -> None:
            pass

    service = CountingService()
    kernel.register(service)

    errors: list[Exception] = []

    def boot_kernel() -> None:
        try:
            kernel.boot()
        except Exception as exc:
            errors.append(exc)

    threads = [Thread(target=boot_kernel) for _ in range(10)]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    assert service.initialize_calls == 1
    assert kernel.running("counting")
    assert len(errors) == 9
    assert all(isinstance(error, ServiceAlreadyRunningError) for error in errors)


def test_concurrent_kernel_shutdown_is_serialized() -> None:
    from threading import Thread

    kernel = Kernel()

    class CountingService(Service):
        def __init__(self) -> None:
            super().__init__("counting")
            self.shutdown_calls = 0

        def initialize(self) -> None:
            pass

        def shutdown(self) -> None:
            self.shutdown_calls += 1

    service = CountingService()
    kernel.register(service)
    kernel.boot()

    errors: list[Exception] = []

    def shutdown_kernel() -> None:
        try:
            kernel.shutdown()
        except Exception as exc:
            errors.append(exc)

    threads = [Thread(target=shutdown_kernel) for _ in range(10)]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    assert service.shutdown_calls == 1
    assert not kernel.running("counting")
    assert errors == []


def test_registration_binding_failure_rolls_back_registry_and_authority() -> None:
    class BindFailure(Service):
        def __init__(self) -> None:
            super().__init__("bind-failure")

        def _bind_lifecycle_authority(self, authority: object) -> None:
            super()._bind_lifecycle_authority(authority)
            raise RuntimeError("binding failed")

        def initialize(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

    service = BindFailure()
    kernel = Kernel()
    with pytest.raises(RuntimeError, match="binding failed"):
        kernel.register(service)
    assert len(kernel) == 0
    assert service._lifecycle_owner is None
