"""Authenticated, metadata-only device enrollment runtime."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import RLock
from types import MappingProxyType
from typing import Any, TypeVar

from sentinel.devices.constants import DeviceCategory
from sentinel.devices.metadata import DeviceMetadata
from sentinel.kernel.service import Service
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
    ActionType,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService

_DEVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_MAX_METADATA_BYTES = 65536
_MAX_CAPABILITIES = 128
_ResultT = TypeVar("_ResultT")


def _freeze_json(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType(
            {key: _freeze_json(item) for key, item in value.items()}
        )
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class SecureDeviceMetadata:
    """Immutable metadata snapshot for a metadata-enrolled device."""

    device_id: str
    name: str
    description: str
    category: DeviceCategory
    version: str
    manufacturer: str
    model: str
    serial_number: str
    capabilities: tuple[str, ...]
    properties: Mapping[str, Any]
    owner_id: str
    connected: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a detached JSON-compatible metadata representation."""
        return {
            "device_id": self.device_id,
            "name": self.name,
            "description": self.description,
            "category": self.category.value,
            "version": self.version,
            "manufacturer": self.manufacturer,
            "model": self.model,
            "serial_number": self.serial_number,
            "capabilities": list(self.capabilities),
            "properties": _thaw_json(self.properties),
            "owner_id": self.owner_id,
            "connected": False,
        }


class SecureDeviceRuntimeService(Service):
    """Session-authenticated, owner-bound metadata enrollment service.

    This service does not authenticate physical hardware, establish device
    connections, or execute device commands.
    """

    def __init__(
        self,
        security_service: SecurityService | None,
        action_policy: ActionPolicy | None,
        identity_resolver: Callable[[str], SecurityIdentity | None] | None,
    ) -> None:
        super().__init__("devices")

        if security_service is not None and not isinstance(
            security_service, SecurityService
        ):
            raise TypeError("security_service must be a SecurityService or None.")
        if action_policy is not None and not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy or None.")
        if identity_resolver is not None and not callable(identity_resolver):
            raise TypeError("identity_resolver must be callable or None.")
        if (
            security_service is not None
            and action_policy is not None
            and action_policy.security is not security_service.security_manager
        ):
            raise ValueError("Device security services must share one manager.")

        self._security = security_service
        self._policy = action_policy
        self._resolve = identity_resolver
        self._devices: dict[str, SecureDeviceMetadata] = {}
        self._lock = RLock()
        self._closed = False

    def initialize(self) -> None:
        with self._lock:
            self._closed = False

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True

    def health(self) -> Mapping[str, object]:
        with self._lock:
            return {
                "healthy": not self._closed,
                "registered_devices": len(self._devices),
                "authenticated": (
                    self._security is not None
                    and self._policy is not None
                    and self._resolve is not None
                ),
                "hardware_authenticated": False,
                "physical_connections_supported": False,
            }

    def enroll(
        self,
        session_token: str,
        metadata: DeviceMetadata,
        *,
        approval: ActionApproval | None = None,
    ) -> SecureDeviceMetadata:
        identity = self._authenticated(session_token)
        snapshot = self._snapshot(metadata, identity.id)
        action = self._action(
            identity,
            "device:enroll@1",
            snapshot.device_id,
            {"device_id": snapshot.device_id, "category": snapshot.category.value},
        )

        def admit() -> SecureDeviceMetadata:
            with self._lock:
                if snapshot.device_id in self._devices:
                    raise ValueError("Device ID is already enrolled.")
                self._devices[snapshot.device_id] = snapshot
                return snapshot

        return self._perform(identity, action, admit, approval=approval)

    def unregister(
        self,
        session_token: str,
        device_id: str,
        *,
        approval: ActionApproval | None = None,
    ) -> None:
        identity = self._authenticated(session_token)
        device_id = self._validate_device_id(device_id)
        current = self._owned_device(identity, device_id)
        action = self._action(
            identity,
            "device:remove@1",
            device_id,
            {"device_id": device_id, "category": current.category.value},
        )

        def remove() -> None:
            with self._lock:
                if self._devices.get(device_id) is not current:
                    raise RuntimeError("Device enrollment changed during removal.")
                del self._devices[device_id]

        self._perform(identity, action, remove, approval=approval)

    def get_device(
        self,
        session_token: str,
        device_id: str,
    ) -> SecureDeviceMetadata | None:
        identity = self._authenticated(session_token)
        device_id = self._validate_device_id(device_id)
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or device.owner_id != identity.id:
                return None
            return device

    def list_devices(
        self,
        session_token: str,
    ) -> tuple[SecureDeviceMetadata, ...]:
        identity = self._authenticated(session_token)
        with self._lock:
            return tuple(
                device
                for device in self._devices.values()
                if device.owner_id == identity.id
            )

    def request_enrollment_approval(
        self,
        session_token: str,
        metadata: DeviceMetadata,
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        identity = self._authenticated(session_token)
        snapshot = self._snapshot(metadata, identity.id)
        action = self._action(
            identity,
            "device:enroll@1",
            snapshot.device_id,
            {"device_id": snapshot.device_id, "category": snapshot.category.value},
        )
        return self._policy_required().request_approval(
            identity, action, ttl_seconds=ttl_seconds
        )

    def request_removal_approval(
        self,
        session_token: str,
        device_id: str,
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        identity = self._authenticated(session_token)
        device = self._owned_device(identity, device_id)
        action = self._action(
            identity,
            "device:remove@1",
            device.device_id,
            {"device_id": device.device_id, "category": device.category.value},
        )
        return self._policy_required().request_approval(
            identity, action, ttl_seconds=ttl_seconds
        )

    def _authenticated(self, token: str) -> SecurityIdentity:
        self._ensure_open()
        if (
            self._security is None
            or self._policy is None
            or self._resolve is None
            or not isinstance(token, str)
            or not token
        ):
            raise PermissionError("Authenticated device services are unavailable.")

        identity = self._resolve(token)
        if (
            not isinstance(identity, SecurityIdentity)
            or self._security.security_manager.get_identity(identity.id) is not identity
            or self._policy.security is not self._security.security_manager
        ):
            raise PermissionError("An active authenticated session is required.")
        return identity

    def _owned_device(
        self,
        identity: SecurityIdentity,
        device_id: str,
    ) -> SecureDeviceMetadata:
        device_id = self._validate_device_id(device_id)
        with self._lock:
            device = self._devices.get(device_id)
            if device is None or device.owner_id != identity.id:
                raise PermissionError("Device is unavailable to this principal.")
            return device

    def _policy_required(self) -> ActionPolicy:
        if self._policy is None:
            raise PermissionError("Device ActionPolicy is unavailable.")
        return self._policy

    def _ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("Device service is shutting down.")

    def _perform(
        self,
        identity: SecurityIdentity,
        action: ProposedAction,
        callback: Callable[[], _ResultT],
        *,
        approval: ActionApproval | None,
    ) -> _ResultT:
        policy = self._policy_required()
        receipt = policy.authorize_and_issue_receipt(
            identity, action, approval=approval
        )
        policy.consume_receipt(receipt, identity, action)
        policy.record_execution_started(identity, action, approval=approval)
        try:
            result = callback()
        except BaseException:
            policy.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="execution_failed",
                approval=approval,
            )
            raise

        policy.record_outcome(
            identity,
            action,
            succeeded=True,
            detail="completed",
            approval=approval,
        )
        return result

    @staticmethod
    def _action(
        identity: SecurityIdentity,
        operation: str,
        device_id: str,
        arguments: dict[str, object],
    ) -> ProposedAction:
        return ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.DEVICE,
            operation=operation,
            resource=f"device:{device_id}",
            origin=ActionOrigin.USER,
            arguments=arguments,
        )

    @classmethod
    def _snapshot(
        cls,
        metadata: DeviceMetadata,
        owner_id: str,
    ) -> SecureDeviceMetadata:
        if not isinstance(metadata, DeviceMetadata):
            raise TypeError("metadata must be DeviceMetadata.")

        raw = metadata.to_dict()
        raw["connected"] = False

        try:
            encoded = json.dumps(
                raw,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError("Device metadata must contain finite JSON data.") from exc

        if len(encoded) > _MAX_METADATA_BYTES:
            raise ValueError("Device metadata exceeds the size limit.")

        device_id = cls._validate_device_id(raw["device_id"])
        capabilities = raw["capabilities"]
        if (
            len(capabilities) > _MAX_CAPABILITIES
            or any(not item or len(item) > 128 for item in capabilities)
            or len(set(capabilities)) != len(capabilities)
        ):
            raise ValueError("Device capabilities are invalid.")

        return SecureDeviceMetadata(
            device_id=device_id,
            name=raw["name"],
            description=raw["description"],
            category=DeviceCategory(raw["category"]),
            version=raw["version"],
            manufacturer=raw["manufacturer"],
            model=raw["model"],
            serial_number=raw["serial_number"],
            capabilities=tuple(capabilities),
            properties=_freeze_json(raw["properties"]),
            owner_id=owner_id,
            connected=False,
        )

    @staticmethod
    def _validate_device_id(value: str) -> str:
        if not isinstance(value, str) or not _DEVICE_ID.fullmatch(value):
            raise ValueError("device_id must be a stable identifier.")
        return value
