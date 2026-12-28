"""
Base Service abstraction for Sentinel OS.

Every executable capability inside Sentinel OS derives from Service.

Responsibilities:
    - Identity
    - Dependency declaration
    - Initialization
    - Shutdown
    - Health reporting

Non-responsibilities:
    - Lifecycle management
    - State transitions
    - Dependency resolution
    - Event publishing
    - Logging
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any


class Service(ABC):
    """Abstract base class for all Sentinel services."""

    __slots__ = ("_name", "_dependencies", "_lifecycle_owner")

    def __init__(
        self,
        name: str,
        dependencies: tuple[str, ...] = (),
    ) -> None:
        """
        Initialize a service.

        Args:
            name:
                Unique service name.

            dependencies:
                Names of services that must be initialized first.

        Raises:
            ValueError:
                If the service name is empty.
        """
        name = name.strip()

        if not name:
            raise ValueError("Service name cannot be empty.")

        self._name = name
        self._dependencies = tuple(dependencies)
        self._lifecycle_owner: object | None = None

    @property
    def name(self) -> str:
        """Return the unique service name."""
        return self._name

    @property
    def dependencies(self) -> tuple[str, ...]:
        """Return immutable dependency names."""
        return self._dependencies

    @abstractmethod
    def initialize(self) -> None:
        """
        Initialize the service.

        Called exactly once by the LifecycleManager.
        """
        raise NotImplementedError

    @abstractmethod
    def shutdown(self) -> None:
        """
        Shut down the service gracefully.

        This method must be safe after partial initialization and
        tolerate resources that were never successfully acquired.
        Implementations should be idempotent.
        """
        raise NotImplementedError

    def health(self) -> Mapping[str, Any]:
        """
        Return health information.

        Subclasses may override this to provide richer diagnostics.
        """
        return {
            "healthy": True,
        }

    def _bind_lifecycle_authority(self, authority: object) -> None:
        """Receive the owning kernel's lifecycle capability during registration."""
        if authority is None:
            raise TypeError("Lifecycle authority cannot be None.")
        if self._lifecycle_owner is not None and self._lifecycle_owner is not authority:
            raise PermissionError("Service belongs to another lifecycle owner.")
        self._lifecycle_owner = authority

    def _unbind_lifecycle_authority(self, authority: object) -> None:
        """Release an exact lifecycle binding after the service has stopped."""
        if authority is not self._lifecycle_owner:
            raise PermissionError("Service lifecycle owner mismatch.")
        self._lifecycle_owner = None

    def _initialize_from_lifecycle(self, authority: object) -> None:
        """Kernel-controlled initialization hook for services with gated lifecycle."""
        self.initialize()

    def _shutdown_from_lifecycle(self, authority: object) -> None:
        """Kernel-controlled shutdown hook for services with gated lifecycle."""
        self.shutdown()

    def __repr__(self) -> str:
        """Return a developer-friendly representation."""
        return (
            f"{self.__class__.__name__}"
            f"(name={self._name!r})"
        )
