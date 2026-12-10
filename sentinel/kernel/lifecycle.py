"""
Lifecycle management for Sentinel OS.
"""

from __future__ import annotations

from threading import RLock

from sentinel.kernel.event import Event
from sentinel.kernel.event_bus import EventBus
from sentinel.kernel.exceptions import (
    ServiceAlreadyRunningError,
    ServiceNotRunningError,
)
from sentinel.kernel.service import Service
from sentinel.kernel.service_state import ServiceState


class LifecycleAuthority:
    """Opaque capability owned by one Kernel lifecycle manager."""

    __slots__ = ()


class LifecycleManager:
    """Thread-safe manager for service lifecycle state."""

    __slots__ = (
        "_states",
        "_event_bus",
        "_lock",
        "_authority",
        "_services",
        "_safe_to_unbind",
    )

    def __init__(self, event_bus: EventBus) -> None:
        if not isinstance(event_bus, EventBus):
            raise TypeError("event_bus must be an EventBus.")

        self._event_bus = event_bus
        self._states: dict[str, ServiceState] = {}
        self._lock = RLock()
        self._authority = LifecycleAuthority()
        self._services: dict[str, Service] = {}
        self._safe_to_unbind: set[str] = set()

    def bind(self, service: Service) -> None:
        """Bind a service to this kernel's lifecycle capability."""
        if not isinstance(service, Service):
            raise TypeError("service must be an instance of Service.")
        with self._lock:
            existing = self._services.get(service.name)
            if existing is not None and existing is not service:
                raise ValueError(
                    f"A different service named '{service.name}' is bound."
                )
            try:
                service._bind_lifecycle_authority(self._authority)
            except BaseException as bind_error:
                try:
                    service._unbind_lifecycle_authority(self._authority)
                except BaseException as cleanup_error:
                    bind_error.add_note(
                        f"Lifecycle bind rollback failed: {cleanup_error}"
                    )
                raise
            self._services[service.name] = service

    def unbind(self, service: Service) -> None:
        """Release a stopped service's binding to this exact authority."""
        if not isinstance(service, Service):
            raise TypeError("service must be an instance of Service.")
        with self._lock:
            if self._services.get(service.name) is not service:
                raise PermissionError("Service is not bound to this lifecycle manager.")
            if self._states.get(service.name) in {
                ServiceState.STARTING,
                ServiceState.RUNNING,
                ServiceState.STOPPING,
            }:
                raise RuntimeError(
                    "A running service cannot release lifecycle authority."
                )
            if self._states.get(service.name, ServiceState.CREATED) not in {
                ServiceState.CREATED, ServiceState.STOPPED,
            } and service.name not in self._safe_to_unbind:
                raise RuntimeError("Service cleanup has not completed successfully.")
            service._unbind_lifecycle_authority(self._authority)
            self._services.pop(service.name)
            self._safe_to_unbind.discard(service.name)

    def release_stopped(self) -> None:
        """Release bindings for services known not to be running."""
        first_error: BaseException | None = None
        with self._lock:
            releasable = tuple(
                service for name, service in self._services.items()
                if self._states.get(name, ServiceState.CREATED) in {
                    ServiceState.CREATED, ServiceState.STOPPED,
                } or name in self._safe_to_unbind
            )
            for service in releasable:
                try:
                    service._unbind_lifecycle_authority(self._authority)
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
                else:
                    self._services.pop(service.name, None)
                    self._safe_to_unbind.discard(service.name)
        if first_error is not None:
            raise first_error

    def state(
        self,
        service: Service,
    ) -> ServiceState:
        """Return the current service state."""
        if not isinstance(service, Service):
            raise TypeError("service must be an instance of Service.")

        with self._lock:
            return self._states.get(
                service.name,
                ServiceState.CREATED,
            )

    def is_running(
        self,
        service: Service,
    ) -> bool:
        """Return True if the service is running."""
        return self.state(service) is ServiceState.RUNNING

    def start(
        self,
        service: Service,
    ) -> None:
        """
        Start a service.

        State transitions are protected by a lock, while the
        service's own initialization runs outside the lock.
        """
        if not isinstance(service, Service):
            raise TypeError("service must be an instance of Service.")

        with self._lock:
            if self._services.get(service.name) is not service:
                self.bind(service)
            current_state = self._states.get(
                service.name,
                ServiceState.CREATED,
            )

            if current_state is ServiceState.RUNNING:
                raise ServiceAlreadyRunningError(
                    f"{service.name} is already running."
                )

            if current_state is ServiceState.STARTING:
                raise ServiceAlreadyRunningError(
                    f"{service.name} is already starting."
                )

            if current_state is ServiceState.STOPPING:
                raise ServiceAlreadyRunningError(
                    f"{service.name} is already stopping."
                )

            self._states[service.name] = ServiceState.STARTING
            self._safe_to_unbind.discard(service.name)

        try:
            service._initialize_from_lifecycle(self._authority)

        except Exception as startup_error:
            cleanup_succeeded = False
            try:
                service._shutdown_from_lifecycle(self._authority)
                cleanup_succeeded = True
            except Exception as cleanup_error:
                startup_error.add_note(
                    f"Startup cleanup failed for service "
                    f"'{service.name}': {cleanup_error}"
                )
            finally:
                with self._lock:
                    self._states[service.name] = ServiceState.FAILED
                    if cleanup_succeeded:
                        self._safe_to_unbind.add(service.name)
            raise

        with self._lock:
            self._states[service.name] = ServiceState.RUNNING

        self._event_bus.publish(
            Event(
                name="ServiceStarted",
                source=service.name,
            )
        )

    def stop(
        self,
        service: Service,
    ) -> None:
        """
        Stop a service.

        State transitions are protected by a lock, while the
        service's own shutdown runs outside the lock.
        """
        if not isinstance(service, Service):
            raise TypeError("service must be an instance of Service.")

        with self._lock:
            current_state = self._states.get(
                service.name,
                ServiceState.CREATED,
            )

            retry_cleanup = (
                current_state is ServiceState.FAILED
                and service.name not in self._safe_to_unbind
                and self._services.get(service.name) is service
            )
            if current_state is not ServiceState.RUNNING and not retry_cleanup:
                raise ServiceNotRunningError(
                    f"{service.name} is not running."
                )

            self._states[service.name] = ServiceState.STOPPING

        try:
            service._shutdown_from_lifecycle(self._authority)

        except Exception:
            with self._lock:
                self._states[service.name] = ServiceState.FAILED
            raise

        with self._lock:
            self._states[service.name] = ServiceState.STOPPED
            self._safe_to_unbind.add(service.name)

        self._event_bus.publish(
            Event(
                name="ServiceStopped",
                source=service.name,
            )
        )
