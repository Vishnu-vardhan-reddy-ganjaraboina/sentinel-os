"""
Capability registry for the Sentinel Capabilities subsystem.

The registry is responsible for:
- capability registration
- capability removal
- capability lookup
- capability discovery
- thread-safe access
- stable snapshots for readers
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from threading import RLock
from typing import Any

from sentinel.capabilities.capability import (
    BaseCapability,
    _CapabilityDispatchGrant,
)
from sentinel.capabilities.constants import CapabilityCategory
from sentinel.capabilities.exceptions import (
    CapabilityAlreadyExistsError,
    CapabilityNotFoundError,
)
from sentinel.capabilities.metadata import CapabilityMetadata
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
)
from sentinel.security.identity import SecurityIdentity

CapabilityList = list[CapabilityMetadata]


@dataclass(slots=True)
class _CapabilityRegistration:
    capability: BaseCapability
    metadata: CapabilityMetadata
    callback: Callable[..., Any]
    token: object


class CapabilityRegistry:
    """
    Thread-safe registry for Sentinel capabilities.

    Concurrency model
    -----------------
    Mutating operations are protected by an RLock.

    Read operations take the same lock while accessing the underlying
    dictionary. Collection-returning operations return snapshots so the
    caller never receives a live view of the registry.

    The lock is never held while a caller consumes an iterator or while
    a capability executes.
    """

    def __init__(self) -> None:
        self._capabilities: dict[str, _CapabilityRegistration] = {}
        self._active_grants: dict[object, tuple[BaseCapability, int]] = {}
        self._pending_grants: dict[int, _CapabilityDispatchGrant] = {}
        self._live_grants: dict[int, _CapabilityDispatchGrant] = {}
        self._lock = RLock()

    def register(
        self,
        capability: BaseCapability,
    ) -> None:
        """
        Register a capability.

        Raises
        ------
        CapabilityAlreadyExistsError
            If another capability with the same ID is already registered.
        """
        if not isinstance(capability, BaseCapability):
            raise TypeError(
                "capability must be an instance of BaseCapability."
            )

        capability_id = capability.id
        metadata = capability.metadata
        callback = capability._capture_run_callback()

        with self._lock:
            if capability_id in self._capabilities:
                raise CapabilityAlreadyExistsError(
                    f"Capability '{capability_id}' already exists."
                )

            token = capability._bind_registry(self)
            self._capabilities[capability_id] = _CapabilityRegistration(
                capability=capability,
                metadata=metadata,
                callback=callback,
                token=token,
            )

    def unregister(
        self,
        capability_id: str,
    ) -> None:
        """
        Remove a capability.

        Raises
        ------
        CapabilityNotFoundError
            If the capability is not registered.
        """
        self._validate_capability_id(capability_id)

        with self._lock:
            registration = self._capabilities.get(capability_id)
            if registration is None:
                raise CapabilityNotFoundError(capability_id)

            del self._capabilities[capability_id]
            if registration.token not in self._active_grants:
                registration.capability._unbind_registry(self, registration.token)

    def get(
        self,
        capability_id: str,
    ) -> CapabilityMetadata:
        """
        Return a detached metadata snapshot for a registered capability.

        Raises
        ------
        CapabilityNotFoundError
            If the capability is not registered.
        """
        self._validate_capability_id(capability_id)

        with self._lock:
            try:
                return self._capabilities[capability_id].capability.metadata
            except KeyError as exc:
                raise CapabilityNotFoundError(
                    capability_id
                ) from exc

    def exists(
        self,
        capability_id: str,
    ) -> bool:
        """
        Check whether a capability is registered.
        """
        self._validate_capability_id(capability_id)

        with self._lock:
            return capability_id in self._capabilities

    def list(
        self,
    ) -> CapabilityList:
        """
        Return stable detached metadata snapshots for registered capabilities.
        """
        with self._lock:
            return [item.capability.metadata for item in self._capabilities.values()]

    def list_by_category(
        self,
        category: CapabilityCategory,
    ) -> CapabilityList:
        """
        Return a stable snapshot of capabilities in a category.
        """
        if not isinstance(category, CapabilityCategory):
            raise TypeError(
                "category must be a CapabilityCategory."
            )

        with self._lock:
            return [
                registration.capability.metadata
                for registration in self._capabilities.values()
                if registration.metadata.category == category
            ]

    @contextmanager
    def execution_admission(
        self,
        capability: BaseCapability,
    ) -> Iterator[None]:
        """Admit execution only for the currently registered instance."""
        with self._lock:
            registration = self._capabilities.get(capability.id)
            if registration is None or registration.capability is not capability:
                raise CapabilityNotFoundError(capability.id)
            capability._admit_execution()

        # Once admitted, an execution may finish after unregistering.
        yield

    def clear(self) -> None:
        """
        Remove all registered capabilities.
        """
        with self._lock:
            registrations = tuple(self._capabilities.values())
            self._capabilities.clear()
            for registration in registrations:
                if registration.token not in self._active_grants:
                    registration.capability._unbind_registry(
                        self, registration.token
                    )

    def _get_instance(self, capability_id: str) -> BaseCapability:
        self._validate_capability_id(capability_id)
        with self._lock:
            try:
                return self._capabilities[capability_id].capability
            except KeyError as exc:
                raise CapabilityNotFoundError(capability_id) from exc

    def _metadata_for(self, capability: BaseCapability) -> CapabilityMetadata:
        with self._lock:
            registration = self._capabilities.get(capability.id)
            if registration is None or registration.capability is not capability:
                raise CapabilityNotFoundError(capability.id)
            return deepcopy(registration.metadata)

    def _issue_dispatch_grant(
        self,
        capability: BaseCapability,
        arguments_json: bytes,
        *,
        identity: SecurityIdentity,
        action_policy: ActionPolicy,
        approval: ActionApproval | None,
        origin: ActionOrigin,
    ) -> _CapabilityDispatchGrant:
        with self._lock:
            registration = self._capabilities.get(capability.id)
            if registration is None or registration.capability is not capability:
                raise CapabilityNotFoundError(capability.id)
            if (
                capability.id != registration.metadata.capability_id
                or capability.version != registration.metadata.version
            ):
                raise CapabilityNotFoundError(capability.id)
            callback = capability._capture_run_callback()
            if (
                getattr(callback, "__self__", None) is not capability
                or getattr(callback, "__func__", None)
                is not getattr(registration.callback, "__func__", None)
            ):
                raise PermissionError("Registered capability callback was replaced.")
            capability._admit_execution()
            grant = _CapabilityDispatchGrant(
                capability,
                self,
                registration.token,
                registration.callback,
                arguments_json,
                identity,
                action_policy,
                approval,
                origin,
            )
            active = self._active_grants.get(registration.token)
            self._active_grants[registration.token] = (
                capability,
                1 if active is None else active[1] + 1,
            )
            self._pending_grants[id(grant)] = grant
            self._live_grants[id(grant)] = grant
            return grant

    def _consume_grant(
        self,
        grant: _CapabilityDispatchGrant,
        capability: BaseCapability,
        registry_token: object,
    ) -> None:
        """Atomically consume an exact pending grant issued by this registry."""
        with self._lock:
            grant_key = id(grant)
            pending = self._pending_grants.get(grant_key)
            live = self._live_grants.get(grant_key)
            active = self._active_grants.get(registry_token)

            if (
                pending is not grant
                or live is not grant
                or active is None
                or active[0] is not capability
                or grant.capability is not capability
                or grant.registry is not self
                or grant.registry_token is not registry_token
            ):
                raise PermissionError(
                    "Capability dispatch grant is invalid or spent."
                )

            # Consume before removing the pending reference. If validation
            # fails, a legitimate pending grant remains available.
            grant.consume(capability, registry_token)
            del self._pending_grants[grant_key]

    def _finalize_grant(
        self,
        grant: _CapabilityDispatchGrant,
    ) -> bool:
        """Release one exact grant at most once, including unconsumed grants."""
        if grant.registry is not self:
            raise PermissionError("Capability grant belongs to another registry.")

        with self._lock:
            grant_key = id(grant)
            if self._live_grants.get(grant_key) is not grant:
                return False

            registry_token = grant.registry_token
            capability = grant.capability
            active = self._active_grants.get(registry_token)

            if active is None or active[0] is not capability:
                raise RuntimeError("Capability grant accounting is inconsistent.")

            if self._pending_grants.get(grant_key) is grant:
                del self._pending_grants[grant_key]

            del self._live_grants[grant_key]

            if active[1] > 1:
                self._active_grants[registry_token] = (
                    capability,
                    active[1] - 1,
                )
            else:
                del self._active_grants[registry_token]

                if not any(
                    registration.capability is capability
                    and registration.token is registry_token
                    for registration in self._capabilities.values()
                ):
                    capability._unbind_registry(self, registry_token)

            return True

    def __contains__(
        self,
        capability_id: str,
    ) -> bool:
        """
        Support ``capability_id in registry``.
        """
        self._validate_capability_id(capability_id)

        with self._lock:
            return capability_id in self._capabilities

    def __len__(self) -> int:
        """
        Return the number of registered capabilities.
        """
        with self._lock:
            return len(self._capabilities)

    def __iter__(self) -> Iterator[CapabilityMetadata]:
        """
        Iterate over a stable snapshot of detached capability metadata.

        The registry lock is released before the caller consumes the
        iterator. Therefore concurrent registration/unregistration cannot
        invalidate the iterator.
        """
        with self._lock:
            snapshot = tuple(
                item.capability.metadata for item in self._capabilities.values()
            )

        return iter(snapshot)

    @staticmethod
    def _validate_capability_id(
        capability_id: str,
    ) -> None:
        """
        Validate a capability identifier.
        """
        if not isinstance(capability_id, str):
            raise TypeError(
                "capability_id must be a string."
            )

        if not capability_id.strip():
            raise ValueError(
                "capability_id cannot be empty."
            )
