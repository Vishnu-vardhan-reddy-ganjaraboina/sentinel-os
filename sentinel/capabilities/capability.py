"""
Base implementation of a Sentinel capability.
"""

from __future__ import annotations

import json
from abc import abstractmethod
from collections.abc import Callable
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from threading import Lock, RLock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sentinel.capabilities.exceptions import (
    CapabilityDisabledError,
)
from sentinel.capabilities.interfaces import Capability
from sentinel.capabilities.metadata import CapabilityMetadata

if TYPE_CHECKING:
    from sentinel.capabilities.registry import CapabilityRegistry
    from sentinel.security.action_policy import (
        ActionApproval,
        ActionOrigin,
        ActionPolicy,
    )
    from sentinel.security.identity import SecurityIdentity


class _CapabilityExecutionContext:
    """Permit exactly one call to the registered run implementation."""

    def __init__(
        self,
        capability: BaseCapability,
        token: object,
        callback: object,
        *,
        identity: SecurityIdentity,
        action_policy: ActionPolicy,
        approval: ActionApproval | None,
        origin: ActionOrigin,
    ) -> None:
        self.capability = capability
        self.token = token
        self.callback = callback
        self.identity = identity
        self.action_policy = action_policy
        self.approval = approval
        self.origin = origin
        self._lock = Lock()
        self._consumed = False

    def consume(
        self, capability: BaseCapability, token: object, callback: object
    ) -> bool:
        with self._lock:
            if (
                self._consumed
                or self.capability is not capability
                or self.token is not token
                or self.callback is not callback
            ):
                return False
            self._consumed = True
            return True


_ACTIVE_CAPABILITY_DISPATCH: ContextVar[
    _CapabilityExecutionContext | None
] = ContextVar("sentinel_active_capability_dispatch", default=None)


class _CapabilityDispatchGrant:
    """Private, one-use receipt result bound to one immutable invocation."""

    __slots__ = (
        "capability", "registry", "registry_token", "callback",
        "arguments_json", "identity", "action_policy", "approval", "origin",
        "lock", "consumed", "grant_id",
    )

    def __init__(
        self,
        capability: BaseCapability,
        registry: CapabilityRegistry,
        registry_token: object,
        callback: Callable[..., Any],
        arguments_json: bytes,
        identity: SecurityIdentity,
        action_policy: ActionPolicy,
        approval: ActionApproval | None,
        origin: ActionOrigin,
    ) -> None:
        self.capability = capability
        self.registry = registry
        self.registry_token = registry_token
        self.callback = callback
        self.arguments_json = arguments_json
        self.identity = identity
        self.action_policy = action_policy
        self.approval = approval
        self.origin = origin
        self.lock = Lock()
        self.grant_id = uuid4().hex
        self.consumed = False

    def consume(self, capability: BaseCapability, registry_token: object) -> None:
        with self.lock:
            if (
                self.consumed
                or self.capability is not capability
                or self.registry_token is not registry_token
            ):
                raise PermissionError("Capability dispatch grant is invalid or spent.")
            self.consumed = True


class BaseCapability(Capability):
    """
    Base implementation for Sentinel capabilities.

    Concrete capabilities should inherit from this class and implement
    the `run()` method.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for method_name in ("run", "execute"):
            implementation = cls.__dict__.get(method_name)
            if implementation is None or not callable(implementation):
                continue

            @wraps(implementation)
            def guarded(
                self: BaseCapability,
                *args: Any,
                __implementation: Callable[..., Any] = implementation,
                **call_kwargs: Any,
            ) -> Any:
                active = _ACTIVE_CAPABILITY_DISPATCH.get()
                if (
                    active is None
                    or not active.consume(
                        self, self._registry_token, __implementation
                    )
                ):
                    raise PermissionError(
                        "Capabilities must be executed through an authorized manager."
                    )
                return __implementation(self, *args, **call_kwargs)

            if getattr(implementation, "__isabstractmethod__", False):
                guarded.__isabstractmethod__ = True  # type: ignore[attr-defined]
            setattr(cls, method_name, guarded)

    def __init__(
        self,
        metadata: CapabilityMetadata,
    ) -> None:
        if not isinstance(metadata, CapabilityMetadata):
            raise TypeError(
                "metadata must be a CapabilityMetadata instance."
            )

        self._metadata = deepcopy(metadata)
        self._state_lock = RLock()
        self._registry_owner: CapabilityRegistry | None = None
        self._registry_token: object | None = None

    @property
    def metadata(self) -> CapabilityMetadata:
        """Return an isolated snapshot of the capability metadata."""
        with self._state_lock:
            return deepcopy(self._metadata)

    @property
    def id(self) -> str:
        return self._metadata.capability_id

    @property
    def name(self) -> str:
        return self._metadata.name

    @property
    def description(self) -> str:
        return self._metadata.description

    @property
    def version(self) -> str:
        return self._metadata.version

    @property
    def enabled(self) -> bool:
        with self._state_lock:
            return self._metadata.enabled

    def enable(self) -> None:
        with self._state_lock:
            self._metadata.enabled = True

    def disable(self) -> None:
        with self._state_lock:
            self._metadata.enabled = False

    def _admit_execution(self) -> None:
        """Admit execution only while the capability is enabled."""
        with self._state_lock:
            if not self._metadata.enabled:
                raise CapabilityDisabledError(
                    f"Capability '{self.id}' is disabled."
                )

    def _bind_registry(self, registry: CapabilityRegistry) -> object:
        with self._state_lock:
            if (
                self._registry_owner is not None
                and self._registry_owner is not registry
            ):
                raise PermissionError(
                    "Capability is already owned by another registry."
                )
            if self._registry_token is None:
                self._registry_owner = registry
                self._registry_token = object()
            return self._registry_token

    def _unbind_registry(
        self, registry: CapabilityRegistry, registry_token: object
    ) -> None:
        with self._state_lock:
            if (
                self._registry_owner is not registry
                or self._registry_token is not registry_token
            ):
                raise PermissionError("Capability registry ownership mismatch.")
            self._registry_owner = None
            self._registry_token = None

    def _capture_run_callback(self) -> Callable[..., Any]:
        callback = self.run
        if getattr(callback, "__self__", None) is not self:
            raise TypeError("Capability run must be a bound instance method.")
        return callback

    def _execute_admitted(
        self, grant: _CapabilityDispatchGrant | None = None
    ) -> Any:
        """Run only a manager-created grant after ActionPolicy receipt use."""
        if not isinstance(grant, _CapabilityDispatchGrant):
            raise PermissionError(
                "A validated capability admission grant is required."
            )

        with self._state_lock:
            registry_token = self._registry_token

        if registry_token is None:
            raise PermissionError("Capability is not bound to a registry.")

        grant.registry._consume_grant(grant, self, registry_token)

        try:
            with self._state_lock:
                registry = self._registry_owner
                enabled = self._metadata.enabled

            if registry is None or not enabled:
                raise CapabilityDisabledError(
                    "Capability is no longer enabled."
                )

            if grant.registry is not registry:
                raise PermissionError(
                    "Capability grant belongs to another registry."
                )

            arguments = json.loads(grant.arguments_json)
            if type(arguments) is not dict:
                raise PermissionError(
                    "Capability grant arguments are invalid."
                )

            dispatch = _ACTIVE_CAPABILITY_DISPATCH.set(
                _CapabilityExecutionContext(
                    self,
                    registry_token,
                    getattr(
                        getattr(grant.callback, "__func__", None),
                        "__wrapped__",
                        None,
                    ),
                    identity=grant.identity,
                    action_policy=grant.action_policy,
                    approval=grant.approval,
                    origin=grant.origin,
                )
            )
            try:
                return grant.callback(**arguments)
            finally:
                _ACTIVE_CAPABILITY_DISPATCH.reset(dispatch)
        finally:
            grant.registry._finalize_grant(grant)

    def execute(self, **kwargs: Any) -> Any:
        """Reject direct execution outside CapabilityManager admission."""
        raise PermissionError(
            "Capabilities must be executed through an authorized manager."
        )

    @abstractmethod
    def run(
        self,
        **kwargs: Any,
    ) -> Any:
        """
        Execute the concrete capability.
        """


def _current_capability_policy_context() -> _CapabilityExecutionContext:
    """Return trusted admission context to an authorized capability adapter."""
    context = _ACTIVE_CAPABILITY_DISPATCH.get()
    if context is None:
        raise PermissionError("Capability execution context is not admitted.")
    return context
