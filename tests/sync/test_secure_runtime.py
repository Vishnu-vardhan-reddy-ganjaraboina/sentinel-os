"""Security boundary tests for authenticated peer synchronization."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sentinel.runtime import AuthenticatedIdentityResolver
from sentinel.security.action_policy import (
    ActionAuditRecorder,
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    InMemoryActionAuditRecorder,
)
from sentinel.security.approval import ApprovalState, SQLiteApprovalService
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService
from sentinel.security.session import SecuritySession
from sentinel.storage.runtime import StorageRuntimeService
from sentinel.sync.crypto import (
    public_key_bytes,
    sign_message,
    verify_message,
)
from sentinel.sync.key_provider import SigningKeyProvider
from sentinel.sync.models import SyncMessage
from sentinel.sync.secure_runtime import SecureSyncRuntimeService


@dataclass(frozen=True)
class SyncFixture:
    storage: StorageRuntimeService
    service: SecureSyncRuntimeService
    security: SecurityService
    owner: SecurityIdentity
    approver: SecurityIdentity
    owner_session: SecuritySession
    other_session: SecuritySession
    audit: Any
    approvals: SQLiteApprovalService | None


def build_fixture(
    tmp_path: Path,
    *,
    risk: ActionRisk = ActionRisk.LOW,
    configure_permission: bool = True,
    apply_message_permission: bool = True,
    signing_key_provider: SigningKeyProvider | None = None,
) -> SyncFixture:
    security = SecurityService()
    permissions = []
    if apply_message_permission:
        permissions.append(Permission.EXECUTE)
    if configure_permission:
        permissions.append(Permission.CONFIGURE)
    security.grant(Role.USER, tuple(permissions))
    security.grant(Role.ADMIN, (Permission.APPROVE,))

    owner = SecurityIdentity("sync-owner", "Sync Owner", {Role.USER})
    other = SecurityIdentity("sync-other", "Sync Other", {Role.USER})
    approver = SecurityIdentity("sync-approver", "Sync Approver", {Role.ADMIN})

    security.register_identity(
        owner, SecurityCredentials("sync-owner", "owner-secret")
    )
    security.register_identity(
        other, SecurityCredentials("sync-other", "other-secret")
    )
    security.register_identity(
        approver, SecurityCredentials("sync-approver", "approver-secret")
    )

    operations = ("sync:trust_peer@1", "sync:untrust_peer@1")
    rules = tuple(
        ActionRule(
            ActionType.DEVICE,
            operation,
            risk=risk,
            permission=Permission.CONFIGURE,
            resource_prefix="sync-peer:",
        )
        for operation in operations
    ) + (
        ActionRule(
            ActionType.DEVICE,
            "sync:apply_message@1",
            risk=ActionRisk.MEDIUM,
            permission=Permission.EXECUTE,
            resource_prefix="sync-peer:",
        ),
        ActionRule(
            ActionType.DEVICE,
            "sync:create_message@1",
            risk=ActionRisk.MEDIUM,
            permission=Permission.EXECUTE,
            resource_prefix="sync-peer:",
        ),
    )

    audit: ActionAuditRecorder
    approvals: SQLiteApprovalService | None
    if risk in {ActionRisk.HIGH, ActionRisk.CRITICAL}:
        database = tmp_path / "sync-approval-audit.sqlite3"
        audit = SQLiteActionAuditRecorder(database)
        approvals = SQLiteApprovalService(
            database,
            security.security_manager,
            audit,
        )
    else:
        audit = InMemoryActionAuditRecorder()
        approvals = None

    policy = ActionPolicy(
        security.security_manager,
        rules,
        audit_recorder=audit,
        approval_verifier=approvals,
    )
    storage = StorageRuntimeService(
        backend="sqlite",
        database=tmp_path / "sync-state.sqlite3",
    )
    storage.initialize()

    resolver = AuthenticatedIdentityResolver(security).resolve
    service = SecureSyncRuntimeService(
        storage=storage,
        device_id="device-local",
        security_service=security,
        action_policy=policy,
        identity_resolver=resolver,
        signing_key_provider=signing_key_provider,
    )
    service.initialize()

    return SyncFixture(
        storage=storage,
        service=service,
        security=security,
        owner=owner,
        approver=approver,
        owner_session=security.create_session_for_identity(owner),
        other_session=security.create_session_for_identity(other),
        audit=audit,
        approvals=approvals,
    )


def peer_key() -> tuple[Ed25519PrivateKey, bytes, str]:
    private_key = Ed25519PrivateKey.generate()
    public_key = public_key_bytes(private_key.public_key())
    fingerprint = hashlib.sha256(public_key).hexdigest()
    return private_key, public_key, fingerprint


def trust_peer(fixture: SyncFixture) -> tuple[Ed25519PrivateKey, bytes, str]:
    private_key, public_key, fingerprint = peer_key()
    fixture.service.trust_peer(
        fixture.owner_session.token,
        "device-peer",
        public_key,
        fingerprint,
    )
    return private_key, public_key, fingerprint


def signed_message(private_key: Ed25519PrivateKey) -> SyncMessage:
    return sign_message(
        SyncMessage(
            sender_id="device-peer",
            recipient_id="device-local",
            sequence=1,
            payload={"key": "profile.theme", "value": "dark"},
        ),
        private_key,
    )


def close_fixture(fixture: SyncFixture) -> None:
    fixture.service.shutdown()
    fixture.storage.shutdown()


def test_sync_trust_requires_authenticated_session(tmp_path: Path) -> None:
    fixture = build_fixture(tmp_path)
    _, public_key, fingerprint = peer_key()
    try:
        with pytest.raises(PermissionError, match="authenticated"):
            fixture.service.trust_peer(
                "invalid-session",
                "device-peer",
                public_key,
                fingerprint,
            )
        assert fixture.service.list_trusted_peers(
            fixture.owner_session.token
        ) == ()
    finally:
        close_fixture(fixture)


def test_sync_trust_requires_configure_permission(tmp_path: Path) -> None:
    fixture = build_fixture(tmp_path, configure_permission=False)
    _, public_key, fingerprint = peer_key()
    try:
        with pytest.raises(PermissionError, match="permission"):
            fixture.service.trust_peer(
                fixture.owner_session.token,
                "device-peer",
                public_key,
                fingerprint,
            )
        assert fixture.service.list_trusted_peers(
            fixture.owner_session.token
        ) == ()
    finally:
        close_fixture(fixture)


def test_sync_trust_rejects_fingerprint_mismatch(tmp_path: Path) -> None:
    fixture = build_fixture(tmp_path)
    _, public_key, _ = peer_key()
    try:
        with pytest.raises(PermissionError, match="fingerprint"):
            fixture.service.trust_peer(
                fixture.owner_session.token,
                "device-peer",
                public_key,
                "0" * 64,
            )
        assert fixture.service.list_trusted_peers(
            fixture.owner_session.token
        ) == ()
    finally:
        close_fixture(fixture)


def test_sync_rejects_duplicate_peer_and_key_replacement(
    tmp_path: Path,
) -> None:
    fixture = build_fixture(tmp_path)
    _, _, _ = trust_peer(fixture)
    _, replacement_key, replacement_fingerprint = peer_key()
    try:
        with pytest.raises(ValueError, match="already trusted"):
            fixture.service.trust_peer(
                fixture.owner_session.token,
                "device-peer",
                replacement_key,
                replacement_fingerprint,
            )
        assert fixture.service.list_trusted_peers(
            fixture.owner_session.token
        ) == ("device-peer",)
    finally:
        close_fixture(fixture)


def test_sync_message_access_requires_authenticated_session(
    tmp_path: Path,
) -> None:
    fixture = build_fixture(tmp_path)
    private_key, _, _ = trust_peer(fixture)
    try:
        with pytest.raises(PermissionError, match="authenticated"):
            fixture.service.apply_message(
                "invalid-session",
                signed_message(private_key),
            )
        with pytest.raises(KeyError, match="profile.theme"):
            fixture.service.get_synced_value(
                fixture.owner_session.token,
                "profile.theme",
            )
    finally:
        close_fixture(fixture)


def test_sync_authenticated_message_is_applied_and_audited(
    tmp_path: Path,
) -> None:
    fixture = build_fixture(tmp_path)
    private_key, _, _ = peer_key()
    try:
        _, public_key, fingerprint = (
            private_key,
            public_key_bytes(private_key.public_key()),
            hashlib.sha256(
                public_key_bytes(private_key.public_key())
            ).hexdigest(),
        )
        fixture.service.trust_peer(
            fixture.owner_session.token,
            "device-peer",
            public_key,
            fingerprint,
        )
        fixture.service.apply_message(
            fixture.owner_session.token,
            signed_message(private_key),
        )
        assert fixture.service.get_synced_value(
            fixture.owner_session.token,
            "profile.theme",
        ) == "dark"
        assert any(
            event.operation == "sync:trust_peer@1"
            and event.phase == "completed"
            for event in fixture.audit.events
        )
        assert any(
            event.operation == "sync:apply_message@1"
            and event.phase == "completed"
            for event in fixture.audit.events
        )
    finally:
        close_fixture(fixture)


def test_sync_message_requires_execute_permission(tmp_path: Path) -> None:
    fixture = build_fixture(tmp_path, apply_message_permission=False)
    private_key, _, _ = trust_peer(fixture)
    try:
        with pytest.raises(PermissionError, match="permission"):
            fixture.service.apply_message(
                fixture.owner_session.token,
                signed_message(private_key),
            )

        with pytest.raises(KeyError, match="profile.theme"):
            fixture.service.get_synced_value(
                fixture.owner_session.token,
                "profile.theme",
            )

        assert not any(
            event.operation == "sync:apply_message@1"
            and event.phase == "completed"
            for event in fixture.audit.events
        )
    finally:
        close_fixture(fixture)


def test_sync_invalid_signature_is_audited_as_failed(
    tmp_path: Path,
) -> None:
    fixture = build_fixture(tmp_path)
    trusted_private_key, _, _ = trust_peer(fixture)
    untrusted_private_key, _, _ = peer_key()
    assert trusted_private_key is not untrusted_private_key

    try:
        invalid_message = signed_message(untrusted_private_key)

        with pytest.raises(PermissionError, match="signature is invalid"):
            fixture.service.apply_message(
                fixture.owner_session.token,
                invalid_message,
            )

        with pytest.raises(KeyError, match="profile.theme"):
            fixture.service.get_synced_value(
                fixture.owner_session.token,
                "profile.theme",
            )

        failed_events = [
            event
            for event in fixture.audit.events
            if event.operation == "sync:apply_message@1"
            and event.phase == "failed"
        ]
        assert len(failed_events) == 1
        assert failed_events[0].detail == "execution_failed"
        assert failed_events[0].resource == "sync-peer:device-peer"
    finally:
        close_fixture(fixture)


def test_sync_high_risk_trust_requires_approval(tmp_path: Path) -> None:
    fixture = build_fixture(tmp_path, risk=ActionRisk.HIGH)
    _, public_key, fingerprint = peer_key()
    try:
        with pytest.raises(PermissionError, match="approval is required"):
            fixture.service.trust_peer(
                fixture.owner_session.token,
                "device-peer",
                public_key,
                fingerprint,
            )
        assert fixture.service.list_trusted_peers(
            fixture.owner_session.token
        ) == ()
    finally:
        close_fixture(fixture)


def test_sync_high_risk_trust_consumes_exact_approval(
    tmp_path: Path,
) -> None:
    fixture = build_fixture(tmp_path, risk=ActionRisk.HIGH)
    approvals = fixture.approvals
    assert approvals is not None
    _, public_key, fingerprint = peer_key()

    try:
        approval = fixture.service.request_trust_approval(
            fixture.owner_session.token,
            "device-peer",
            public_key,
            fingerprint,
        )
        pending = approvals.pending_requests(fixture.approver)
        assert len(pending) == 1
        assert pending[0].operation == "sync:trust_peer@1"
        assert pending[0].resource == "sync-peer:device-peer"
        assert pending[0].action_type is ActionType.DEVICE

        approvals.decide(
            approval.approval_id,
            fixture.approver,
            approved=True,
        )
        fixture.service.trust_peer(
            fixture.owner_session.token,
            "device-peer",
            public_key,
            fingerprint,
            approval=approval,
        )
        request = approvals.get_request(
            approval.approval_id,
            fixture.owner,
        )
        assert request is not None
        assert request.status is ApprovalState.CONSUMED
    finally:
        close_fixture(fixture)


def test_sync_approval_cannot_be_reused(tmp_path: Path) -> None:
    fixture = build_fixture(tmp_path, risk=ActionRisk.HIGH)
    approvals = fixture.approvals
    assert approvals is not None
    _, public_key, fingerprint = peer_key()

    try:
        approval = fixture.service.request_trust_approval(
            fixture.owner_session.token,
            "device-peer",
            public_key,
            fingerprint,
        )
        approvals.decide(
            approval.approval_id,
            fixture.approver,
            approved=True,
        )
        fixture.service.trust_peer(
            fixture.owner_session.token,
            "device-peer",
            public_key,
            fingerprint,
            approval=approval,
        )

        _, second_key, second_fingerprint = peer_key()
        with pytest.raises(PermissionError, match="approval is required"):
            fixture.service.trust_peer(
                fixture.owner_session.token,
                "device-second",
                second_key,
                second_fingerprint,
                approval=approval,
            )
    finally:
        close_fixture(fixture)


def test_sync_untrust_requires_configure_permission_and_audit(
    tmp_path: Path,
) -> None:
    fixture = build_fixture(tmp_path)
    trust_peer(fixture)
    try:
        fixture.service.untrust_peer(
            fixture.owner_session.token,
            "device-peer",
        )
        assert fixture.service.list_trusted_peers(
            fixture.owner_session.token
        ) == ()
        assert any(
            event.operation == "sync:untrust_peer@1"
            and event.phase == "completed"
            for event in fixture.audit.events
        )
    finally:
        close_fixture(fixture)


def test_sync_shutdown_rejects_later_operations(tmp_path: Path) -> None:
    fixture = build_fixture(tmp_path)
    fixture.service.shutdown()
    try:
        with pytest.raises(RuntimeError, match="shutting down"):
            fixture.service.list_trusted_peers(
                fixture.owner_session.token
            )
    finally:
        fixture.storage.shutdown()


def test_shutdown_waits_for_inflight_authenticated_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = build_fixture(tmp_path)
    resolver_entered = Event()
    release_resolver = Event()
    shutdown_started = Event()
    shutdown_finished = Event()
    original_resolver = fixture.service._resolve
    assert original_resolver is not None

    def blocking_resolver(token: str) -> SecurityIdentity | None:
        resolver_entered.set()
        if not release_resolver.wait(timeout=5):
            raise TimeoutError("Test did not release the blocked resolver.")
        return original_resolver(token)

    monkeypatch.setattr(fixture.service, "_resolve", blocking_resolver)

    def shutdown_service() -> None:
        shutdown_started.set()
        fixture.service.shutdown()
        shutdown_finished.set()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            operation = executor.submit(
                fixture.service.get_synced_value,
                fixture.owner_session.token,
                "missing.value",
            )
            assert resolver_entered.wait(timeout=5)

            shutdown = executor.submit(shutdown_service)
            assert shutdown_started.wait(timeout=5)

            assert not shutdown_finished.wait(timeout=0.1)

            release_resolver.set()

            with pytest.raises(KeyError, match="missing.value"):
                operation.result(timeout=5)

            shutdown.result(timeout=5)
            assert shutdown_finished.is_set()

        with pytest.raises(RuntimeError, match="shutting down"):
            fixture.service.list_trusted_peers(
                fixture.owner_session.token
            )
    finally:
        release_resolver.set()
        fixture.service.shutdown()
        fixture.storage.shutdown()


class MemoryCredentialStore:
    """Test-only credential store; never accesses the operating system."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(
        self, service: str, username: str, password: str
    ) -> None:
        self.values[(service, username)] = password


def make_signing_provider() -> SigningKeyProvider:
    provider = SigningKeyProvider(
        MemoryCredentialStore(),
        device_id="device-local",
    )
    provider.create_identity()
    return provider


def test_sync_outbound_message_is_signed_and_audited(
    tmp_path: Path,
) -> None:
    provider = make_signing_provider()
    fixture = build_fixture(
        tmp_path,
        signing_key_provider=provider,
    )
    peer_private_key, _, _ = trust_peer(fixture)
    payload = {"key": "profile.language", "value": "en"}

    try:
        message = fixture.service.create_message(
            fixture.owner_session.token,
            "device-peer",
            payload,
        )

        assert message.sender_id == "device-local"
        assert message.recipient_id == "device-peer"
        assert message.sequence == 1
        assert message.payload == payload
        signing_identity = provider.load_identity()
        assert verify_message(message, signing_identity.private_key.public_key())
        assert not verify_message(message, peer_private_key.public_key())
        assert any(
            event.operation == "sync:create_message@1"
            and event.phase == "completed"
            and event.resource == "sync-peer:device-peer"
            for event in fixture.audit.events
        )
    finally:
        close_fixture(fixture)


def test_sync_outbound_message_requires_trusted_recipient(
    tmp_path: Path,
) -> None:
    fixture = build_fixture(
        tmp_path,
        signing_key_provider=make_signing_provider(),
    )

    try:
        with pytest.raises(PermissionError, match="not trusted"):
            fixture.service.create_message(
                fixture.owner_session.token,
                "device-unknown",
                {"key": "profile.language", "value": "en"},
            )

        assert not any(
            event.operation == "sync:create_message@1"
            and event.phase == "completed"
            for event in fixture.audit.events
        )
    finally:
        close_fixture(fixture)


def test_sync_outbound_message_requires_signing_provider(
    tmp_path: Path,
) -> None:
    fixture = build_fixture(tmp_path)
    trust_peer(fixture)

    try:
        with pytest.raises(RuntimeError, match="signing identity"):
            fixture.service.create_message(
                fixture.owner_session.token,
                "device-peer",
                {"key": "profile.language", "value": "en"},
            )
    finally:
        close_fixture(fixture)
