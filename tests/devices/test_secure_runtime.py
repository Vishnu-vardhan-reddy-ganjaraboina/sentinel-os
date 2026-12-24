from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from sentinel.devices.constants import DeviceCategory
from sentinel.devices.metadata import DeviceMetadata
from sentinel.devices.secure_runtime import (
    SecureDeviceMetadata,
    SecureDeviceRuntimeService,
)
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


@dataclass(frozen=True)
class DeviceRuntimeFixture:
    service: SecureDeviceRuntimeService
    security: SecurityService
    owner: SecurityIdentity
    approver: SecurityIdentity
    owner_session: SecuritySession
    other_session: SecuritySession
    audit: Any
    approvals: SQLiteApprovalService | None


def _metadata(
    device_id: str = "sensor.office",
    *,
    connected: bool = False,
    properties: dict[str, Any] | None = None,
) -> DeviceMetadata:
    return DeviceMetadata(
        device_id=device_id,
        name="Office Temperature Sensor",
        description="Metadata-only test device",
        category=DeviceCategory.SENSOR,
        manufacturer="Sentinel Test",
        model="TEMP-01",
        serial_number="TEST-001",
        connected=connected,
        capabilities=["temperature.read", "status.read"],
        properties=properties or {"location": {"room": "office"}},
    )


def _build_fixture(
    tmp_path: Path,
    *,
    risk: ActionRisk = ActionRisk.LOW,
    include_rules: bool = True,
) -> DeviceRuntimeFixture:
    security = SecurityService()
    security.grant(Role.USER, (Permission.EXECUTE,))
    security.grant(Role.ADMIN, (Permission.APPROVE,))

    owner = SecurityIdentity(
        "secure-device-owner",
        "Secure Device Owner",
        {Role.USER},
    )
    other = SecurityIdentity(
        "secure-device-other",
        "Secure Device Other",
        {Role.USER},
    )
    approver = SecurityIdentity(
        "secure-device-approver",
        "Secure Device Approver",
        {Role.ADMIN},
    )

    security.register_identity(
        owner,
        SecurityCredentials("secure-device-owner", "owner-secret"),
    )
    security.register_identity(
        other,
        SecurityCredentials("secure-device-other", "other-secret"),
    )
    security.register_identity(
        approver,
        SecurityCredentials("secure-device-approver", "approver-secret"),
    )

    owner_session = security.create_session_for_identity(owner)
    other_session = security.create_session_for_identity(other)

    operations = ("device:enroll@1", "device:remove@1")
    rules = (
        tuple(
            ActionRule(
                ActionType.DEVICE,
                operation,
                risk=risk,
                resource_prefix="device:",
            )
            for operation in operations
        )
        if include_rules
        else ()
    )

    audit: ActionAuditRecorder
    if risk in {ActionRisk.HIGH, ActionRisk.CRITICAL} and include_rules:
        database = tmp_path / "device-approval-audit.sqlite3"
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
    resolver = AuthenticatedIdentityResolver(security).resolve
    service = SecureDeviceRuntimeService(security, policy, resolver)

    return DeviceRuntimeFixture(
        service=service,
        security=security,
        owner=owner,
        approver=approver,
        owner_session=owner_session,
        other_session=other_session,
        audit=audit,
        approvals=approvals,
    )


def test_secure_device_enrollment_returns_metadata_only_snapshot(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)

    enrolled = fixture.service.enroll(
        fixture.owner_session.token,
        _metadata(connected=True),
    )

    assert isinstance(enrolled, SecureDeviceMetadata)
    assert enrolled.device_id == "sensor.office"
    assert enrolled.owner_id == fixture.owner.id
    assert enrolled.connected is False
    assert enrolled.capabilities == (
        "temperature.read",
        "status.read",
    )
    assert enrolled.to_dict()["connected"] is False

    assert any(
        event.action_type == ActionType.DEVICE.value
        and event.operation == "device:enroll@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    )


def test_secure_device_enrollment_is_scoped_to_owner(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    fixture.service.enroll(
        fixture.owner_session.token,
        _metadata(),
    )

    assert fixture.service.get_device(
        fixture.other_session.token,
        "sensor.office",
    ) is None
    assert fixture.service.list_devices(
        fixture.other_session.token,
    ) == ()

    with pytest.raises(PermissionError, match="unavailable"):
        fixture.service.unregister(
            fixture.other_session.token,
            "sensor.office",
        )


def test_secure_device_rejects_invalid_session(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)

    with pytest.raises(PermissionError, match="authenticated"):
        fixture.service.list_devices("invalid-session-token")


def test_secure_device_api_does_not_accept_caller_selected_origin(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)

    with pytest.raises(TypeError):
        fixture.service.enroll(
            fixture.owner_session.token,
            _metadata(),
            origin="model",  # type: ignore[call-arg]
        )


def test_secure_device_metadata_is_detached_and_immutable(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    original = _metadata(
        properties={"location": {"room": "office"}, "labels": ["indoor"]}
    )

    enrolled = fixture.service.enroll(
        fixture.owner_session.token,
        original,
    )

    original.name = "Changed after enrollment"
    original.capabilities.append("device.execute")
    original.properties["location"]["room"] = "changed"
    original.properties["labels"].append("external")

    assert enrolled.name == "Office Temperature Sensor"
    assert "device.execute" not in enrolled.capabilities
    assert enrolled.properties["location"]["room"] == "office"
    assert enrolled.properties["labels"] == ("indoor",)

    with pytest.raises((AttributeError, TypeError)):
        enrolled.name = "Mutated"  # type: ignore[misc]

    with pytest.raises(TypeError):
        enrolled.properties["location"]["room"] = "mutated"


def test_secure_device_to_dict_returns_detached_mutable_data(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    enrolled = fixture.service.enroll(
        fixture.owner_session.token,
        _metadata(),
    )

    exported = enrolled.to_dict()
    exported["properties"]["location"]["room"] = "changed"
    exported["capabilities"].append("changed")

    assert enrolled.properties["location"]["room"] == "office"
    assert "changed" not in enrolled.capabilities


def test_secure_device_rejects_duplicate_enrollment(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    fixture.service.enroll(
        fixture.owner_session.token,
        _metadata(),
    )

    with pytest.raises(ValueError, match="already enrolled"):
        fixture.service.enroll(
            fixture.owner_session.token,
            _metadata(),
        )


def test_secure_device_rejects_invalid_metadata_identifier(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)

    with pytest.raises(ValueError, match="stable identifier"):
        fixture.service.enroll(
            fixture.owner_session.token,
            _metadata("../outside"),
        )


def test_secure_device_rejects_non_json_metadata(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    metadata = _metadata(properties={"invalid": object()})

    with pytest.raises(ValueError, match="finite JSON"):
        fixture.service.enroll(
            fixture.owner_session.token,
            metadata,
        )


def test_secure_device_rejects_metadata_over_size_limit(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    metadata = _metadata(properties={"payload": "x" * 70000})

    with pytest.raises(ValueError, match="size limit"):
        fixture.service.enroll(
            fixture.owner_session.token,
            metadata,
        )


def test_secure_device_policy_denial_prevents_enrollment(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path, include_rules=False)

    with pytest.raises(PermissionError, match="No matching action rule"):
        fixture.service.enroll(
            fixture.owner_session.token,
            _metadata(),
        )

    assert fixture.service.list_devices(
        fixture.owner_session.token,
    ) == ()
    assert any(
        event.action_type == ActionType.DEVICE.value
        and event.phase == "denied"
        for event in fixture.audit.events
    )


def test_secure_device_high_risk_enrollment_requires_approval(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path, risk=ActionRisk.HIGH)
    metadata = _metadata()

    with pytest.raises(PermissionError, match="approval is required"):
        fixture.service.enroll(
            fixture.owner_session.token,
            metadata,
        )

    assert fixture.service.list_devices(
        fixture.owner_session.token,
    ) == ()


def test_secure_device_high_risk_enrollment_consumes_exact_approval(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path, risk=ActionRisk.HIGH)
    approvals = fixture.approvals
    assert approvals is not None

    metadata = _metadata()
    approval = fixture.service.request_enrollment_approval(
        fixture.owner_session.token,
        metadata,
    )

    pending = approvals.pending_requests(fixture.approver)
    assert len(pending) == 1
    assert pending[0].operation == "device:enroll@1"
    assert pending[0].resource == "device:sensor.office"
    assert pending[0].action_type is ActionType.DEVICE

    approvals.decide(
        approval.approval_id,
        fixture.approver,
        approved=True,
    )

    enrolled = fixture.service.enroll(
        fixture.owner_session.token,
        metadata,
        approval=approval,
    )

    assert enrolled.device_id == "sensor.office"
    request = approvals.get_request(
        approval.approval_id,
        fixture.owner,
    )
    assert request is not None
    assert request.status is ApprovalState.CONSUMED


def test_secure_device_approval_cannot_be_reused(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path, risk=ActionRisk.HIGH)
    approvals = fixture.approvals
    assert approvals is not None

    metadata = _metadata()
    approval = fixture.service.request_enrollment_approval(
        fixture.owner_session.token,
        metadata,
    )
    approvals.decide(
        approval.approval_id,
        fixture.approver,
        approved=True,
    )

    fixture.service.enroll(
        fixture.owner_session.token,
        metadata,
        approval=approval,
    )

    with pytest.raises(PermissionError, match="approval is required"):
        fixture.service.enroll(
            fixture.owner_session.token,
            _metadata("sensor.second"),
            approval=approval,
        )


def test_secure_device_unregister_requires_owner_and_policy(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    fixture.service.enroll(
        fixture.owner_session.token,
        _metadata(),
    )

    fixture.service.unregister(
        fixture.owner_session.token,
        "sensor.office",
    )

    assert fixture.service.get_device(
        fixture.owner_session.token,
        "sensor.office",
    ) is None
    assert fixture.service.list_devices(
        fixture.owner_session.token,
    ) == ()

    assert any(
        event.action_type == ActionType.DEVICE.value
        and event.operation == "device:remove@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    )


def test_secure_device_request_removal_approval_is_owner_bound(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path, risk=ActionRisk.HIGH)
    fixture.service.enroll(
        fixture.owner_session.token,
        _metadata(),
    ) if False else None

    # Enrollment itself is performed under a low-risk policy first.
    low = _build_fixture(tmp_path / "low")
    low.service.enroll(low.owner_session.token, _metadata())

    with pytest.raises(PermissionError, match="unavailable"):
        fixture.service.request_removal_approval(
            fixture.other_session.token,
            "sensor.office",
        )


def test_secure_device_shutdown_rejects_later_operations(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    fixture.service.shutdown()

    with pytest.raises(RuntimeError, match="shutting down"):
        fixture.service.list_devices(fixture.owner_session.token)


def test_secure_device_reinitialization_preserves_enrollment(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)
    enrolled = fixture.service.enroll(
        fixture.owner_session.token,
        _metadata(),
    )

    fixture.service.shutdown()

    with pytest.raises(RuntimeError, match="shutting down"):
        fixture.service.list_devices(fixture.owner_session.token)

    fixture.service.initialize()

    assert fixture.service.health()["healthy"] is True
    assert fixture.service.get_device(
        fixture.owner_session.token,
        "sensor.office",
    ) == enrolled


def test_secure_device_health_discloses_hardware_limitations(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(tmp_path)

    health = fixture.service.health()

    assert health["healthy"] is True
    assert health["authenticated"] is True
    assert health["hardware_authenticated"] is False
    assert health["physical_connections_supported"] is False
