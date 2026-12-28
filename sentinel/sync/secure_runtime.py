"""Authenticated, approval-gated interface for Sentinel peer synchronization."""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable, Mapping
from threading import RLock
from typing import Any, TypeVar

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
from sentinel.storage.runtime import StorageRuntimeService
from sentinel.sync.crypto import load_public_key
from sentinel.sync.key_provider import SigningKeyProvider
from sentinel.sync.models import SyncMessage
from sentinel.sync.runtime import SyncRuntimeService

_ResultT = TypeVar("_ResultT")
_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_FINGERPRINT_PATTERN = re.compile(r"[0-9a-f]{64}\Z")


class SecureSyncRuntimeService(Service):
    """Session-authenticated facade over the private SQLite sync protocol.

    Peer trust changes require ActionPolicy admission. High-risk rules require
    their configured approval provider. This service does not implement
    network transport, hardware authentication, or automatic key rotation.
    """

    def __init__(
        self,
        *,
        storage: StorageRuntimeService,
        device_id: str,
        security_service: SecurityService | None,
        action_policy: ActionPolicy | None,
        identity_resolver: Callable[[str], SecurityIdentity | None] | None,
        signing_key_provider: SigningKeyProvider | None = None,
    ) -> None:
        super().__init__("sync", dependencies=("storage",))

        if not isinstance(storage, StorageRuntimeService):
            raise TypeError("storage must be a StorageRuntimeService.")
        if not isinstance(device_id, str) or not _ID_PATTERN.fullmatch(device_id):
            raise ValueError("Invalid local device ID.")
        if security_service is not None and not isinstance(
            security_service, SecurityService
        ):
            raise TypeError("security_service must be a SecurityService or None.")
        if action_policy is not None and not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy or None.")
        if identity_resolver is not None and not callable(identity_resolver):
            raise TypeError("identity_resolver must be callable or None.")
        if signing_key_provider is not None and not isinstance(
            signing_key_provider, SigningKeyProvider
        ):
            raise TypeError(
                "signing_key_provider must be a SigningKeyProvider or None."
            )
        if (
            signing_key_provider is not None
            and signing_key_provider.device_id != device_id
        ):
            raise ValueError(
                "Signing-key provider must be bound to the local sync device."
            )
        if (
            security_service is not None
            and action_policy is not None
            and action_policy.security is not security_service.security_manager
        ):
            raise ValueError("Sync security services must share one manager.")

        self._storage = storage
        self._device_id = device_id
        self._security = security_service
        self._policy = action_policy
        self._resolve = identity_resolver
        self._signing_key_provider = signing_key_provider
        self._protocol = SyncRuntimeService(
            storage=storage,
            device_id=device_id,
        )
        self._lock = RLock()
        self._closed = False

    @property
    def device_id(self) -> str:
        return self._device_id

    def initialize(self) -> None:
        with self._lock:
            if not self._closed:
                self._protocol.initialize()
                return
            self._protocol.initialize()
            self._closed = False

    def shutdown(self) -> None:
        with self._lock:
            self._protocol.shutdown()
            self._closed = True

    def health(self) -> Mapping[str, Any]:
        with self._lock:
            return {
                **self._protocol.health(),
                "authenticated": (
                    self._security is not None
                    and self._policy is not None
                    and self._resolve is not None
                ),
                "network_transport": False,
                "hardware_authentication": False,
            }

    def request_trust_approval(
        self,
        session_token: str,
        peer_id: str,
        public_key: bytes,
        expected_fingerprint: str,
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        with self._lock:
            identity = self._authenticated(session_token)
            fingerprint = self._validate_peer_key(
                peer_id, public_key, expected_fingerprint
            )
            action = self._action(
                identity,
                "sync:trust_peer@1",
                peer_id,
                {"peer_id": peer_id, "fingerprint": fingerprint},
            )
            return self._policy_required().request_approval(
                identity, action, ttl_seconds=ttl_seconds
            )

    def trust_peer(
        self,
        session_token: str,
        peer_id: str,
        public_key: bytes,
        expected_fingerprint: str,
        *,
        approval: ActionApproval | None = None,
    ) -> str:
        with self._lock:
            identity = self._authenticated(session_token)
            fingerprint = self._validate_peer_key(
                peer_id, public_key, expected_fingerprint
            )
            action = self._action(
                identity,
                "sync:trust_peer@1",
                peer_id,
                {"peer_id": peer_id, "fingerprint": fingerprint},
            )

            def admit() -> str:
                with self._lock:
                    peers = self._protocol.list_trusted_peers()
                    if peer_id in peers:
                        raise ValueError(
                            "Peer is already trusted; key replacement is not supported."
                        )
                    return self._protocol.trust_peer(
                        peer_id, public_key, expected_fingerprint
                    )

            return self._perform(identity, action, admit, approval=approval)

    def request_untrust_approval(
        self,
        session_token: str,
        peer_id: str,
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        with self._lock:
            identity = self._authenticated(session_token)
            self._require_trusted_peer(peer_id)
            action = self._action(
                identity,
                "sync:untrust_peer@1",
                peer_id,
                {"peer_id": peer_id},
            )
            return self._policy_required().request_approval(
                identity, action, ttl_seconds=ttl_seconds
            )

    def untrust_peer(
        self,
        session_token: str,
        peer_id: str,
        *,
        approval: ActionApproval | None = None,
    ) -> None:
        with self._lock:
            identity = self._authenticated(session_token)
            self._require_trusted_peer(peer_id)
            action = self._action(
                identity,
                "sync:untrust_peer@1",
                peer_id,
                {"peer_id": peer_id},
            )

            def admit() -> None:
                with self._lock:
                    self._require_trusted_peer(peer_id)
                    self._protocol.untrust_peer(peer_id)

            self._perform(identity, action, admit, approval=approval)

    def list_trusted_peers(self, session_token: str) -> tuple[str, ...]:
        with self._lock:
            self._authenticated(session_token)
            return self._protocol.list_trusted_peers()

    def apply_message(self, session_token: str, message: SyncMessage) -> None:
        with self._lock:
            identity = self._authenticated(session_token)
            action = self._action(
                identity,
                "sync:apply_message@1",
                message.sender_id,
                {
                    "sender_id": message.sender_id,
                    "recipient_id": message.recipient_id,
                    "sequence": message.sequence,
                },
            )

            def apply() -> None:
                with self._lock:
                    self._protocol.apply_message(message)

            self._perform(identity, action, apply, approval=None)

    def create_message(
        self,
        session_token: str,
        recipient_id: str,
        payload: Mapping[str, Any],
    ) -> SyncMessage:
        """Create a signed outbound message through authenticated policy admission."""
        with self._lock:
            identity = self._authenticated(session_token)
            self._require_trusted_peer(recipient_id)
            provider = self._signing_key_provider
            if provider is None:
                raise RuntimeError("Outbound sync signing identity is unavailable.")

            action = self._action(
                identity,
                "sync:create_message@1",
                recipient_id,
                {
                    "recipient_id": recipient_id,
                    "data_key": payload.get("key")
                    if isinstance(payload, Mapping)
                    else None,
                },
            )

            def create() -> SyncMessage:
                with self._lock:
                    signing_identity = provider.load_identity()
                    return self._protocol.create_message(
                        recipient_id,
                        payload,
                        signing_identity.private_key,
                    )

            return self._perform(identity, action, create, approval=None)

    def get_synced_value(self, session_token: str, key: str) -> Any:
        with self._lock:
            self._authenticated(session_token)
            return self._protocol.get_synced_value(key)

    def _authenticated(self, token: str) -> SecurityIdentity:
        self._ensure_open()
        if (
            self._security is None
            or self._policy is None
            or self._resolve is None
            or not isinstance(token, str)
            or not token
        ):
            raise PermissionError("Authenticated sync services are unavailable.")

        identity = self._resolve(token)
        if (
            not isinstance(identity, SecurityIdentity)
            or self._security.security_manager.get_identity(identity.id) is not identity
            or self._policy.security is not self._security.security_manager
        ):
            raise PermissionError("An active authenticated session is required.")
        return identity

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("Sync service is shutting down.")

    def _policy_required(self) -> ActionPolicy:
        if self._policy is None:
            raise PermissionError("Sync ActionPolicy is unavailable.")
        return self._policy

    def _require_trusted_peer(self, peer_id: str) -> None:
        self._validate_peer_id(peer_id)
        if peer_id not in self._protocol.list_trusted_peers():
            raise PermissionError("Peer is not trusted.")

    def _validate_peer_key(
        self,
        peer_id: str,
        public_key: bytes,
        expected_fingerprint: str,
    ) -> str:
        self._ensure_open()
        self._validate_peer_id(peer_id)
        if peer_id == self._device_id:
            raise ValueError("A device cannot trust itself as a peer.")
        if not isinstance(public_key, bytes) or len(public_key) != 32:
            raise ValueError("An Ed25519 public key must contain 32 bytes.")
        if (
            not isinstance(expected_fingerprint, str)
            or not _FINGERPRINT_PATTERN.fullmatch(expected_fingerprint)
        ):
            raise ValueError("Invalid expected peer fingerprint.")

        load_public_key(public_key)
        fingerprint = hashlib.sha256(public_key).hexdigest()
        if not hmac.compare_digest(fingerprint, expected_fingerprint):
            raise PermissionError("Peer fingerprint verification failed.")
        return fingerprint

    @staticmethod
    def _validate_peer_id(peer_id: str) -> None:
        if not isinstance(peer_id, str) or not _ID_PATTERN.fullmatch(peer_id):
            raise ValueError("Invalid peer ID.")

    @staticmethod
    def _action(
        identity: SecurityIdentity,
        operation: str,
        peer_id: str,
        arguments: dict[str, object],
    ) -> ProposedAction:
        return ProposedAction(
            principal_id=identity.id,
            action_type=ActionType.DEVICE,
            operation=operation,
            resource=f"sync-peer:{peer_id}",
            origin=ActionOrigin.USER,
            arguments=arguments,
        )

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
