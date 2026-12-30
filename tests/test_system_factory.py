from __future__ import annotations

import ssl
import time
from pathlib import Path
from typing import Any

import pytest

from sentinel.automation.secure_runtime import (
    SecureWorkflowRuntimeService,
    WorkflowRunStatus,
    WorkflowSpec,
    WorkflowStep,
)
from sentinel.boot import BootConfiguration
from sentinel.boot.system_factory import SystemFactory
from sentinel.control_plane.audit import SQLiteControlAuditRecorder
from sentinel.control_plane.commands import KernelCommand
from sentinel.control_plane.context import ControlContext
from sentinel.control_plane.request import ControlRequest
from sentinel.control_plane.security_authorizer import SecurityControlAuthorizer
from sentinel.control_plane.service import ControlPlane
from sentinel.control_plane.transport_client import ControlPlaneTransportClient
from sentinel.execution.runtime import ExecutionRuntimeService
from sentinel.execution.task import TaskInput
from sentinel.execution.task_invocation import TaskOperation, TaskResultPolicy
from sentinel.infrastructure.configuration import Configuration
from sentinel.infrastructure.secure_scheduler import SecureSchedulerRuntimeService
from sentinel.kernel.bootstrap import Bootstrap
from sentinel.kernel.kernel import Kernel
from sentinel.platform import Platform
from sentinel.security.action_policy import (
    ActionOrigin,
    ActionPolicy,
    ActionPolicyError,
    ActionRisk,
    ActionRule,
    ActionType,
    ProposedAction,
)
from sentinel.security.approval import SQLiteApprovalService
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.service import SecurityService
from sentinel.system import System


@pytest.fixture(autouse=True)
def _close_factory_owned_runtime_resources(
    monkeypatch: pytest.MonkeyPatch,
):
    """Close persistent resources owned by systems composed in each test."""
    created_systems: list[System] = []
    original_create = SystemFactory.create

    def tracked_create(
        factory: SystemFactory, *args: Any, **kwargs: Any
    ) -> System:
        system = original_create(factory, *args, **kwargs)
        created_systems.append(system)
        return system

    monkeypatch.setattr(SystemFactory, 'create', tracked_create)
    yield

    cleanup_errors: list[str] = []
    for system in reversed(created_systems):
        for service_name in ('memory', 'knowledge'):
            try:
                getattr(system.runtime, service_name).shutdown()
            except Exception as exc:
                cleanup_errors.append(
                    f'{service_name} cleanup failed: {exc!r}'
                )

    if cleanup_errors:
        raise AssertionError(
            'Factory-created runtime resource cleanup failed: '
            + '; '.join(cleanup_errors)
        )


def test_default_factory() -> None:
    factory = SystemFactory()

    assert factory.configuration is None

    with pytest.raises(
        RuntimeError,
        match="not been composed",
    ):
        _ = factory.system

    with pytest.raises(
        RuntimeError,
        match="not been composed",
    ):
        _ = factory.bootstrap


def test_invalid_configuration_is_rejected() -> None:
    with pytest.raises(TypeError):
        SystemFactory(object())  # type: ignore[arg-type]


def test_create_returns_stopped_system() -> None:
    factory = SystemFactory()

    system = factory.create()

    assert isinstance(system, System)
    assert isinstance(system.kernel, Kernel)
    assert isinstance(system.platform, Platform)
    assert isinstance(factory.bootstrap, Bootstrap)

    assert system.running is False


def test_create_does_not_start_kernel() -> None:
    factory = SystemFactory()

    system = factory.create()

    assert system.kernel.health()["healthy"] is False
    assert system.running is False


def test_factory_propagates_active_task_capacity() -> None:
    system = SystemFactory(max_active_tasks=7).create()
    execution = system.kernel.get_typed("execution", ExecutionRuntimeService)

    assert execution._execution._executor._max_active_tasks == 7


def test_factory_uses_configured_active_task_capacity() -> None:
    configuration = BootConfiguration(
        Configuration.from_dict(
            {"execution": {"max_active_tasks": 5}},
        )
    )
    system = SystemFactory(configuration).create()
    execution = system.kernel.get_typed("execution", ExecutionRuntimeService)

    assert execution._execution._executor._max_active_tasks == 5


@pytest.mark.parametrize("invalid_capacity", [True, 0, -1, 1.5, "5"])
def test_factory_rejects_invalid_configured_active_task_capacity(
    invalid_capacity: object,
) -> None:
    configuration = BootConfiguration(
        Configuration.from_dict(
            {"execution": {"max_active_tasks": invalid_capacity}},
        )
    )

    with pytest.raises(
        ValueError,
        match="execution.max_active_tasks must be a positive integer",
    ):
        SystemFactory(configuration).create()


def test_create_preserves_configuration() -> None:
    configuration = BootConfiguration()

    factory = SystemFactory(configuration)

    assert factory.configuration is configuration


def test_create_from_yaml_configuration() -> None:
    configuration = BootConfiguration()
    configuration.load("configs/development.yaml")

    factory = SystemFactory(configuration)
    system = factory.create()

    assert isinstance(system, System)
    assert system.running is False
    assert factory.bootstrap is not None


def test_create_cannot_be_called_twice() -> None:
    factory = SystemFactory()

    first = factory.create()

    assert isinstance(first, System)

    with pytest.raises(
        RuntimeError,
        match="already been composed",
    ):
        factory.create()


def test_composed_properties_return_same_instances() -> None:
    factory = SystemFactory()

    system = factory.create()

    assert factory.system is system
    assert factory.bootstrap is not None


def test_created_system_can_be_started_and_shutdown() -> None:
    factory = SystemFactory()

    system = factory.create()

    system.start()

    assert system.running is True

    system.shutdown()

    assert system.running is False


def test_repr_before_composition() -> None:
    factory = SystemFactory()

    assert repr(factory) == "SystemFactory(composed=False)"


def test_repr_after_composition() -> None:
    factory = SystemFactory()

    factory.create()

    assert repr(factory) == "SystemFactory(composed=True)"


def test_create_registers_runtime_services_in_kernel() -> None:
    factory = SystemFactory()

    system = factory.create()

    services = system.kernel.services()

    assert {service.name for service in services} == {
        "execution",
        "workflows",
        "scheduler",
        "memory",
        "knowledge",
        "orchestration",
        "plugins",
        "devices",
    }


def test_created_system_can_control_individual_kernel_services() -> None:
    factory = SystemFactory()
    system = factory.create()

    system.start()

    assert system.kernel.running("memory")
    assert system.kernel.running("knowledge")
    assert system.kernel.running("execution")
    assert system.kernel.running("orchestration")

    system.kernel.stop("orchestration")

    assert not system.kernel.running("orchestration")
    assert system.kernel.running("memory")
    assert system.kernel.running("knowledge")
    assert system.kernel.running("execution")

    system.kernel.start("orchestration")

    assert system.kernel.running("orchestration")

    system.shutdown()


def test_created_system_preserves_orchestration_dependencies() -> None:
    factory = SystemFactory()
    system = factory.create()

    system.start()

    system.kernel.stop("orchestration")

    system.kernel.stop("memory")

    assert not system.kernel.running("memory")
    assert not system.kernel.running("orchestration")
    assert system.kernel.running("knowledge")

    system.kernel.start("orchestration")

    assert system.kernel.running("memory")
    assert system.kernel.running("knowledge")
    assert system.kernel.running("orchestration")

    system.shutdown()


def test_created_system_restart_orchestration_preserves_dependencies() -> None:
    factory = SystemFactory()
    system = factory.create()

    system.start()

    memory = system.kernel.get("memory")
    knowledge = system.kernel.get("knowledge")

    system.kernel.restart("orchestration")

    assert system.kernel.get("memory") is memory
    assert system.kernel.get("knowledge") is knowledge
    assert system.kernel.running("memory")
    assert system.kernel.running("knowledge")
    assert system.kernel.running("orchestration")

    system.shutdown()


def test_system_shutdown_after_individual_kernel_service_stop() -> None:
    factory = SystemFactory()
    system = factory.create()

    system.start()

    system.kernel.stop("orchestration")

    system.shutdown()

    assert system.running is False


def test_create_composes_control_plane() -> None:
    factory = SystemFactory()

    system = factory.create()

    assert isinstance(system.control_plane, ControlPlane)


def test_control_plane_targets_system_kernel() -> None:
    factory = SystemFactory()

    system = factory.create()

    assert system.control_plane is not None
    assert system.control_plane.controller.target.kernel is system.kernel


def test_control_plane_uses_system_context() -> None:
    factory = SystemFactory()

    system = factory.create()

    assert system.control_plane is not None
    assert system.control_plane.context.caller_id == "system"
    assert system.control_plane.context.caller_type == "system"


def test_control_plane_can_query_kernel() -> None:
    factory = SystemFactory()

    system = factory.create()

    assert system.control_plane is not None

    result = system.control_plane.execute(
        KernelCommand.SERVICE_LIST,
    )

    assert result.success is True
    assert set(result.data["services"]) == {
        "execution",
        "workflows",
        "scheduler",
        "memory",
        "knowledge",
        "orchestration",
        "plugins",
        "devices",
    }


def test_control_plane_composition_does_not_start_kernel() -> None:
    factory = SystemFactory()

    system = factory.create()

    assert system.running is False
    assert system.kernel.health()["healthy"] is False


def test_factory_prefers_tls_environment_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert_path = Path(__file__).resolve().parent / "certs" / "transport-test-cert.pem"
    key_path = Path(__file__).resolve().parent / "certs" / "transport-test-key.pem"

    monkeypatch.setenv("SENTINEL_CONTROL_PLANE_TLS_CERTFILE", str(cert_path))
    monkeypatch.setenv("SENTINEL_CONTROL_PLANE_TLS_KEYFILE", str(key_path))

    configuration = BootConfiguration(
        Configuration.from_dict(
            {
                "control_plane": {
                    "tls": {
                        "enabled": True,
                        "certfile": str(cert_path) + ".invalid",
                        "keyfile": str(key_path) + ".invalid",
                    },
                },
            }
        )
    )

    system = SystemFactory(configuration).create()
    system.start()

    try:
        assert system.control_transport is not None
        client_context = ssl.create_default_context(
            ssl.Purpose.SERVER_AUTH,
            cafile=str(cert_path),
        )
        client = ControlPlaneTransportClient(
            host=system.control_transport.host,
            port=system.control_transport.port,
            ssl_context=client_context,
        )
        result = client.execute(
            ControlRequest(
                command=KernelCommand.SYSTEM_HEALTH,
                context=ControlContext(
                    caller_id="system",
                    caller_type="system",
                ),
            )
        )
        assert result.success is True
    finally:
        system.shutdown()


def test_factory_rejects_partial_tls_environment_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert_path = Path(__file__).resolve().parent / "certs" / "transport-test-cert.pem"
    key_path = Path(__file__).resolve().parent / "certs" / "transport-test-key.pem"

    monkeypatch.setenv("SENTINEL_CONTROL_PLANE_TLS_CERTFILE", str(cert_path))
    monkeypatch.delenv("SENTINEL_CONTROL_PLANE_TLS_KEYFILE", raising=False)

    configuration = BootConfiguration(
        Configuration.from_dict(
            {
                "control_plane": {
                    "tls": {
                        "enabled": True,
                        "certfile": str(cert_path),
                        "keyfile": str(key_path),
                    },
                },
            }
        )
    )

    with pytest.raises(RuntimeError, match="must be set together"):
        SystemFactory(configuration).create()


def _tls_failure_test_configuration(
    cert_path: Path,
    key_path: Path,
) -> BootConfiguration:
    return BootConfiguration(
        Configuration.from_dict(
            {
                "control_plane": {
                    "tls": {
                        "enabled": True,
                        "certfile": str(cert_path),
                        "keyfile": str(key_path),
                    },
                },
            }
        )
    )


@pytest.mark.parametrize("missing_file", ["certificate", "private_key"])
def test_factory_rejects_missing_tls_files(
    missing_file: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("SENTINEL_CONTROL_PLANE_TLS_CERTFILE", raising=False)
    monkeypatch.delenv("SENTINEL_CONTROL_PLANE_TLS_KEYFILE", raising=False)

    cert_path = Path(__file__).resolve().parent / "certs" / "transport-test-cert.pem"
    key_path = Path(__file__).resolve().parent / "certs" / "transport-test-key.pem"

    if missing_file == "certificate":
        cert_path = tmp_path / "missing-cert.pem"
    else:
        key_path = tmp_path / "missing-key.pem"

    configuration = _tls_failure_test_configuration(cert_path, key_path)

    with pytest.raises(OSError):
        SystemFactory(configuration).create()


def test_factory_rejects_invalid_tls_certificate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("SENTINEL_CONTROL_PLANE_TLS_CERTFILE", raising=False)
    monkeypatch.delenv("SENTINEL_CONTROL_PLANE_TLS_KEYFILE", raising=False)

    cert_path = tmp_path / "invalid-cert.pem"
    cert_path.write_text("This is not a PEM certificate.", encoding="utf-8")

    key_path = Path(__file__).resolve().parent / "certs" / "transport-test-key.pem"
    configuration = _tls_failure_test_configuration(cert_path, key_path)

    with pytest.raises(ssl.SSLError):
        SystemFactory(configuration).create()


def test_factory_rejects_mismatched_tls_private_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    monkeypatch.delenv("SENTINEL_CONTROL_PLANE_TLS_CERTFILE", raising=False)
    monkeypatch.delenv("SENTINEL_CONTROL_PLANE_TLS_KEYFILE", raising=False)

    cert_path = Path(__file__).resolve().parent / "certs" / "transport-test-cert.pem"
    key_path = tmp_path / "unrelated-private-key.pem"

    unrelated_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
    )
    key_path.write_bytes(
        unrelated_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )

    configuration = _tls_failure_test_configuration(cert_path, key_path)

    with pytest.raises(ssl.SSLError):
        SystemFactory(configuration).create()


def test_factory_rejects_whitespace_tls_environment_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert_path = Path(__file__).resolve().parent / "certs" / "transport-test-cert.pem"
    key_path = Path(__file__).resolve().parent / "certs" / "transport-test-key.pem"

    monkeypatch.setenv("SENTINEL_CONTROL_PLANE_TLS_CERTFILE", "   ")
    monkeypatch.setenv("SENTINEL_CONTROL_PLANE_TLS_KEYFILE", "   ")

    configuration = _tls_failure_test_configuration(cert_path, key_path)

    with pytest.raises(
        RuntimeError, match="certificate or private-key path is missing"
    ):
        SystemFactory(configuration).create()


def test_factory_configures_tls_transport_from_configuration() -> None:
    cert_path = Path(__file__).resolve().parent / "certs" / "transport-test-cert.pem"
    key_path = Path(__file__).resolve().parent / "certs" / "transport-test-key.pem"

    configuration = BootConfiguration(
        Configuration.from_dict(
            {
                "control_plane": {
                    "tls": {
                        "enabled": True,
                        "certfile": str(cert_path),
                        "keyfile": str(key_path),
                    },
                },
            }
        )
    )

    system = SystemFactory(configuration).create()
    system.start()

    try:
        assert system.control_transport is not None

        client_context = ssl.create_default_context(
            ssl.Purpose.SERVER_AUTH,
            cafile=str(cert_path),
        )

        client = ControlPlaneTransportClient(
            host=system.control_transport.host,
            port=system.control_transport.port,
            ssl_context=client_context,
        )

        result = client.execute(
            ControlRequest(
                command=KernelCommand.SYSTEM_HEALTH,
                context=ControlContext(
                    caller_id="system",
                    caller_type="system",
                ),
            )
        )

        assert result.success is True
    finally:
        system.shutdown()


def test_factory_uses_injected_security_service_with_tls() -> None:
    cert_dir = Path(__file__).resolve().parent / "certs"
    cert_path = cert_dir / "transport-test-cert.pem"
    key_path = cert_dir / "transport-test-key.pem"

    configuration = BootConfiguration(
        Configuration.from_dict(
            {
                "control_plane": {
                    "tls": {
                        "enabled": True,
                        "certfile": str(cert_path),
                        "keyfile": str(key_path),
                    },
                },
            }
        )
    )
    security = SecurityService()

    factory = SystemFactory(
        configuration,
        security_service=security,
    )
    system = factory.create()

    assert system.control_plane is not None
    authorizer = system.control_plane.controller.authorizer
    assert isinstance(authorizer, SecurityControlAuthorizer)
    assert not hasattr(authorizer, "security")


def test_factory_rejects_security_service_without_tls() -> None:
    factory = SystemFactory(
        security_service=SecurityService(),
    )

    with pytest.raises(ValueError, match="TLS"):
        factory.create()


def production_security_configuration(
    audit_database: Path,
    *,
    control_audit_database: Path | None = None,
    data_root: Path | None = None,
    risk: str = "low",
    include_rules: bool = True,
    deny_all: bool = False,
    read_only: bool = False,
) -> BootConfiguration:
    cert_dir = Path(__file__).resolve().parent / "certs"
    values: dict[str, Any] = {
        "runtime": {
            "environment": "production",
            "data_directory": str(
                data_root
                if data_root is not None
                else audit_database.parent / "sentinel-data"
            ),
        },
        "workflow": {
            "database_path": str(
                (
                    data_root
                    if data_root is not None
                    else audit_database.parent / "sentinel-data"
                )
                / "sentinel-workflows.sqlite3"
            ),
        },
        "scheduler": {
            "database_path": str(
                (
                    data_root
                    if data_root is not None
                    else audit_database.parent / "sentinel-data"
                )
                / "sentinel-scheduler.sqlite3"
            ),
        },
        "memory": {
            "backend": "encrypted_sqlite",
            "database_path": str(
                data_root / "sentinel-memory.sqlite3"
                if data_root is not None
                else audit_database.with_name("sentinel-memory.sqlite3")
            ),
        },
        "control_plane": {
            "audit_database": str(
                control_audit_database
                if control_audit_database is not None
                else audit_database.with_name("control-plane-audit.sqlite3")
            ),
            "tls": {
                "enabled": True,
                "certfile": str(cert_dir / "transport-test-cert.pem"),
                "keyfile": str(cert_dir / "transport-test-key.pem"),
            },
            "authentication": {"enabled": True},
            "read_only": read_only,
        },
        "security": {
            "action_policy": {
                "audit_database": str(audit_database),
            },
        },
    }
    if data_root is not None:
        values["runtime"]["data_directory"] = str(data_root)
    if deny_all:
        values["security"]["action_policy"]["deny_all"] = True
    if include_rules:
        values["security"]["action_policy"]["rules"] = [
            {
                "action_type": "task",
                "operation": "task:health-check",
                "risk": risk,
                "permission": "execute",
                "argument_schema": {
                    "type": "object",
                    "additionalProperties": False,
                },
            },
        ]
    return BootConfiguration(Configuration.from_dict(values))


def test_production_factory_wires_separate_persistent_control_plane_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    action_audit_database = tmp_path / "action-audit.sqlite3"
    control_audit_database = tmp_path / "control-plane-audit.sqlite3"
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")

    configuration = production_security_configuration(
        action_audit_database,
        control_audit_database=control_audit_database,
    )
    factory = SystemFactory(configuration)
    system = factory.create()

    assert system.control_plane is not None
    recorder = system.control_plane.controller.audit_recorder
    assert isinstance(recorder, SQLiteControlAuditRecorder)
    assert recorder.database == control_audit_database.resolve()
    assert recorder.database != action_audit_database.resolve()

    result = system.control_plane.controller.execute(KernelCommand.SYSTEM_HEALTH)
    assert result.command == KernelCommand.SYSTEM_HEALTH.value

    from sentinel.control_plane.sqlite_audit_store import (
        SQLiteControlAuditStore,
    )

    store = SQLiteControlAuditStore(control_audit_database)
    try:
        events = store.events()
    finally:
        store.close()

    assert len(events) == 1
    assert events[0].command == KernelCommand.SYSTEM_HEALTH.value
    assert events[0].caller_id == "system"
    assert events[0].data == {}
    assert action_audit_database != control_audit_database


def test_production_factory_rejects_shared_action_and_control_audit_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    database = tmp_path / "shared-audit.sqlite3"
    configuration = production_security_configuration(
        database,
        control_audit_database=database,
    )

    with pytest.raises(ValueError, match="must be separate"):
        SystemFactory(configuration).create()

    assert not database.exists()


def test_production_control_plane_audit_uses_configured_data_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    data_root = tmp_path / "sentinel-data"
    configuration = production_security_configuration(
        tmp_path / "action-audit.sqlite3",
        control_audit_database=Path("data/control-plane-audit.sqlite3"),
        data_root=data_root,
    )

    system = SystemFactory(configuration).create()

    assert system.control_plane is not None
    recorder = system.control_plane.controller.audit_recorder
    assert isinstance(recorder, SQLiteControlAuditRecorder)
    assert recorder.database == data_root / "control-plane-audit.sqlite3"
    assert not recorder.database.exists()


def test_production_factory_composes_authenticated_identity_and_durable_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_database = tmp_path / "action-audit.sqlite3"
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    factory = SystemFactory(
        production_security_configuration(audit_database),
    )

    system = factory.create()

    assert factory.security_service is not None
    assert system.runtime is not None
    assert system.runtime.security_service is factory.security_service
    assert system.runtime.security_manager is factory.security_service.security_manager
    assert system.runtime.action_policy is factory.action_policy
    assert system.runtime.approval_verifier is factory.action_policy.approval_verifier
    identity = factory.security_service.authenticate_identity(
        SecurityCredentials("operator", "test-only-secret")
    )
    assert identity is not None
    assert identity.id == "sentinel-production-admin"
    with pytest.raises(PermissionError, match="CONFIGURE administrator"):
        factory.security_service.grant(Role.USER, Permission.EXECUTE)
    factory.security_service.grant(
        Role.USER,
        Permission.EXECUTE,
        actor=identity,
    )
    assert factory.action_policy is not None
    assert factory.approval_service is not None
    assert (
        factory.security_service._audit_recorder is factory.action_policy.audit_recorder
    )
    assert (
        factory.approval_service.audit_recorder is factory.action_policy.audit_recorder
    )
    assert system.runtime is not None
    assert system.runtime.security_service is factory.security_service
    assert system.runtime.security_manager is factory.security_service.security_manager
    assert system.runtime.action_policy is factory.action_policy
    assert system.runtime.approval_verifier is factory.action_policy.approval_verifier
    assert system.runtime.audit_recorder is factory.action_policy.audit_recorder
    assert system.runtime.identity_resolver is not None
    session = factory.security_service.create_session_for_identity(identity)
    assert system.runtime.identity_resolver.resolve(session.token) is identity
    execution = system.kernel.get_typed("execution", ExecutionRuntimeService)
    assert execution._action_policy is factory.action_policy
    assert execution.isolated_worker is not None
    assert execution.isolated_worker.action_policy is factory.action_policy
    assert isinstance(factory.action_policy._audit, SQLiteActionAuditRecorder)
    admin_events = [
        event
        for event in factory.action_policy.audit_recorder.events
        if event.phase == "administrative_security_change"
    ]
    assert admin_events[-1].actor_id == identity.id
    assert audit_database.is_file()


def test_system_factory_runs_authorized_task_and_worker_with_shared_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.execution.worker_fixtures import add

    audit_database = tmp_path / "composed-action-audit.sqlite3"
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    configuration_values = production_security_configuration(
        audit_database,
        include_rules=False,
    ).as_dict()
    task_schema: dict[str, Any] = {
        "type": "object",
        "required": [
            "args",
            "kwargs",
            "metadata",
            "timeout",
            "priority",
            "retries",
            "created_at",
            "expires_at",
            "result_policy",
        ],
        "additionalProperties": False,
        "properties": {
            "args": {
                "type": "array",
                "prefixItems": [{"const": 7}, {"const": 35}],
                "minItems": 2,
                "maxItems": 2,
            },
            "kwargs": {"type": "object", "maxProperties": 0},
            "metadata": {"type": "object", "maxProperties": 0},
            "timeout": {"const": 300},
            "priority": {"const": 5},
            "retries": {"const": 0},
            "created_at": {"type": "string"},
            "expires_at": {"type": "number"},
            "result_policy": {"const": "owner_json"},
        },
    }
    worker_schema: dict[str, Any] = {
        "type": "object",
        "required": [
            "invocation",
            "context",
            "timeout_seconds",
            "python_executable",
            "working_directory",
            "environment_names",
            "environment_fingerprint",
            "limits",
            "containment",
            "containment_executable",
        ],
        "additionalProperties": False,
        "properties": {
            "invocation": {
                "type": "object",
                "required": ["callable", "args", "kwargs"],
                "additionalProperties": False,
                "properties": {
                    "callable": {"const": "tests.execution.worker_fixtures:add"},
                    "args": {
                        "type": "array",
                        "prefixItems": [{"const": 19}, {"const": 23}],
                        "minItems": 2,
                        "maxItems": 2,
                    },
                    "kwargs": {"type": "object", "maxProperties": 0},
                },
            },
            "context": {"type": "object", "maxProperties": 0},
            "timeout_seconds": {"const": 30},
            "python_executable": {"type": "string", "minLength": 1},
            "working_directory": {"type": ["string", "null"]},
            "environment_names": {
                "type": "array",
                "items": {"enum": ["SYSTEMROOT", "WINDIR", "TEMP", "TMP"]},
                "maxItems": 4,
            },
            "environment_fingerprint": {
                "type": "string",
                "pattern": "^[0-9a-f]{64}$",
            },
            "limits": {
                "type": "object",
                "required": [
                    "cpu_seconds",
                    "memory_bytes",
                    "file_size_bytes",
                    "open_files",
                    "max_output_chars",
                    "max_result_bytes",
                    "max_request_bytes",
                ],
                "additionalProperties": False,
                "properties": {
                    "cpu_seconds": {"const": 30},
                    "memory_bytes": {"const": 536870912},
                    "file_size_bytes": {"const": 67108864},
                    "open_files": {"const": 64},
                    "max_output_chars": {"const": 16384},
                    "max_result_bytes": {"const": 1048576},
                    "max_request_bytes": {"const": 1048576},
                },
            },
            "containment": {"const": "process-only"},
            "containment_executable": {"type": "null"},
        },
    }
    configuration_values["execution"] = {
        "worker": {"allowed_modules": ["tests.execution.worker_fixtures"]}
    }
    configuration_values["security"]["action_policy"]["rules"] = [
        {
            "action_type": "task",
            "operation": "task:factory-add@1",
            "resource_prefix": "task:factory-add:",
            "risk": "low",
            "permission": "execute",
            "argument_schema": task_schema,
        },
        {
            "action_type": "worker",
            "operation": "worker:execute@1",
            "resource": "tests.execution.worker_fixtures:add",
            "risk": "low",
            "permission": "execute",
            "argument_schema": worker_schema,
        },
    ]
    configuration = BootConfiguration(Configuration.from_dict(configuration_values))
    factory = SystemFactory(
        configuration,
        task_operations=(
            TaskOperation(
                "factory-add",
                add,
                result_policy=TaskResultPolicy.OWNER_JSON,
            ),
        ),
    )
    system = factory.create()
    assert system.runtime is not None
    assert system.runtime.security_service is not None
    identity = system.runtime.security_service.authenticate_identity(
        SecurityCredentials("operator", "test-only-secret")
    )
    assert identity is not None
    assert system.runtime.isolated_worker is not None

    system.kernel.boot()
    try:
        execution = system.runtime.execution
        task_id = execution.submit_operation(
            "factory-add",
            7,
            35,
            identity=identity,
        )
        deadline = time.monotonic() + 15
        context = execution.get_context(task_id, identity=identity)
        while context is None or not context.is_finished:
            if time.monotonic() >= deadline:
                raise AssertionError("authorized task did not complete")
            time.sleep(0.01)
            context = execution.get_context(task_id, identity=identity)
        assert context.result == 42
        assert (
            system.runtime.isolated_worker.execute(
                "tests.execution.worker_fixtures:add",
                19,
                23,
                identity=identity,
            )
            == 42
        )
    finally:
        system.kernel.shutdown()

    system.kernel.boot()
    try:
        assert (
            system.runtime.isolated_worker.execute(
                "tests.execution.worker_fixtures:add",
                19,
                23,
                identity=identity,
            )
            == 42
        )
    finally:
        system.kernel.shutdown()

    assert factory.action_policy is not None
    assert isinstance(factory.action_policy.audit_recorder, SQLiteActionAuditRecorder)
    events = factory.action_policy.audit_recorder.events
    assert any(
        event.operation == "task:factory-add@1" and event.phase == "completed"
        for event in events
    )
    assert (
        sum(
            event.operation == "worker:execute@1" and event.phase == "completed"
            for event in events
        )
        == 2
    )


def test_system_factory_runs_secured_workflow_and_scheduled_occurrence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[int, int]] = []

    def add(left: int, right: int) -> None:
        calls.append((left, right))

    configuration = production_security_configuration(
        tmp_path / "workflow-audit.sqlite3"
    )
    values = configuration.as_dict()
    values["security"]["action_policy"]["rules"] = [
        {
            "action_type": "task",
            "operation": "task:workflow-add@1",
            "resource_prefix": "task:workflow-add:",
            "risk": "low",
            "permission": "execute",
        },
        {
            "action_type": "workflow",
            "operation": "workflow:create@1",
            "resource_prefix": "workflow:",
            "risk": "low",
            "permission": "execute",
        },
        {
            "action_type": "workflow",
            "operation": "workflow:submit@1",
            "resource_prefix": "workflow:",
            "risk": "low",
            "permission": "execute",
        },
        {
            "action_type": "workflow",
            "operation": "workflow:step@1",
            "resource_prefix": "workflow:",
            "risk": "low",
            "permission": "execute",
        },
        {
            "action_type": "schedule",
            "operation": "schedule:create@1",
            "resource_prefix": "schedule:",
            "risk": "low",
            "permission": "execute",
        },
        {
            "action_type": "schedule",
            "operation": "schedule:trigger@1",
            "resource_prefix": "schedule:",
            "risk": "low",
            "permission": "execute",
        },
    ]
    configuration = BootConfiguration(Configuration.from_dict(values))
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    system = SystemFactory(
        configuration,
        task_operations=(
            TaskOperation("workflow-add", add, result_policy=TaskResultPolicy.NONE),
        ),
    ).create()
    security = system.runtime.security_service
    assert security is not None
    identity = security.authenticate_identity(
        SecurityCredentials("operator", "test-only-secret")
    )
    assert identity is not None
    session = security.create_session_for_identity(identity)
    input_snapshot = TaskInput(b'{"args":[7,35],"kwargs":{},"metadata":{}}')
    spec = WorkflowSpec(
        "factory-workflow",
        "1",
        (WorkflowStep("sum", "workflow-add", input_snapshot),),
    )

    system.kernel.boot()
    try:
        workflows = system.runtime.workflows
        scheduler = system.runtime.scheduler
        workflows.register(session.token, spec)
        manual = workflows.submit(session.token, spec.workflow_id, spec.version)
        assert manual.status is WorkflowRunStatus.COMPLETED
        schedule = scheduler.create(
            session.token,
            spec.workflow_id,
            spec.version,
            1,
        )
        deadline = time.monotonic() + 15
        occurrences = scheduler.list_occurrences(session.token, schedule.schedule_id)
        while (
            not any(
                occurrence.status == WorkflowRunStatus.COMPLETED.value
                for occurrence in occurrences
            )
        ):
            if time.monotonic() >= deadline:
                raise AssertionError("scheduled workflow occurrence did not complete")
            time.sleep(0.02)
            occurrences = scheduler.list_occurrences(
                session.token, schedule.schedule_id
            )
        completed_occurrence = next(
            occurrence
            for occurrence in occurrences
            if occurrence.status == WorkflowRunStatus.COMPLETED.value
        )
        assert completed_occurrence.run_id is not None
        assert (
            workflows.get_run(session.token, completed_occurrence.run_id).status
            is WorkflowRunStatus.COMPLETED
        )
        assert calls[0] == (7, 35)
        assert len(calls) >= 2
        audit = system.runtime.audit_recorder
        assert isinstance(audit, SQLiteActionAuditRecorder)
        assert any(event.operation == "workflow:step@1" for event in audit.events)
        assert any(event.operation == "schedule:trigger@1" for event in audit.events)
        assert any(
            event.operation == "task:workflow-add@1" and event.phase == "completed"
            for event in audit.events
        )
    finally:
        system.kernel.shutdown()


def test_authenticated_control_plane_can_create_and_revoke_owned_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    factory = SystemFactory(
        production_security_configuration(tmp_path / "audit.sqlite3"),
    )
    system = factory.create()
    security = factory.security_service
    assert security is not None
    identity = security.authenticate_identity(
        SecurityCredentials("operator", "test-only-secret")
    )
    assert identity is not None

    create_result = system.control_plane.execute_request(
        ControlRequest(
            command=KernelCommand.SESSION_CREATE,
            context=ControlContext(
                caller_id=identity.id,
                caller_type="api",
                authenticated_identity=identity,
            ),
            data={"ttl_seconds": 60},
        )
    )

    assert create_result.success is True
    session_token = create_result.data["session_token"]
    session = security.resolve_session(session_token)
    assert session is not None

    revoke_result = system.control_plane.execute_request(
        ControlRequest(
            command=KernelCommand.SESSION_REVOKE,
            context=ControlContext(
                caller_id=identity.id,
                caller_type="api",
                authenticated_identity=identity,
                session_id=session.session_id,
            ),
        )
    )

    assert revoke_result.success is True
    assert security.resolve_session(session_token) is None

    from sentinel.control_plane.sqlite_audit_store import (
        SQLiteControlAuditStore,
    )

    control_audit_store = SQLiteControlAuditStore(
        tmp_path / "control-plane-audit.sqlite3",
    )
    try:
        audit_events = control_audit_store.events()
    finally:
        control_audit_store.close()

    assert [event.command for event in audit_events] == [
        KernelCommand.SESSION_CREATE.value,
        KernelCommand.SESSION_REVOKE.value,
    ]
    assert session_token not in repr(audit_events)


def test_production_factory_fails_closed_without_action_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    factory = SystemFactory(
        production_security_configuration(
            tmp_path / "audit.sqlite3",
            include_rules=False,
        ),
    )

    with pytest.raises(
        RuntimeError,
        match="requires explicit security.action_policy.rules",
    ):
        factory.create()


def test_production_read_only_mode_requires_explicit_deny_all_policy(
    tmp_path: Path,
) -> None:
    factory = SystemFactory(
        production_security_configuration(
            tmp_path / "audit.sqlite3",
            include_rules=False,
            read_only=True,
        ),
    )

    with pytest.raises(
        RuntimeError,
        match="security.action_policy.deny_all: true",
    ):
        factory.create()


def test_production_deny_all_policy_cannot_be_combined_with_rules(
    tmp_path: Path,
) -> None:
    factory = SystemFactory(
        production_security_configuration(
            tmp_path / "audit.sqlite3",
            include_rules=True,
            deny_all=True,
        ),
    )

    with pytest.raises(
        ValueError,
        match="cannot be combined with rules",
    ):
        factory.create()


def test_production_deny_all_policy_requires_authentication() -> None:
    configuration = BootConfiguration(
        Configuration.from_dict({"security": {"action_policy": {"deny_all": True}}})
    )

    with pytest.raises(
        RuntimeError,
        match="Production deny-all policy requires authentication",
    ):
        SystemFactory(configuration).create()


def test_production_factory_composes_explicit_deny_all_read_only_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    factory = SystemFactory(
        production_security_configuration(
            tmp_path / "audit.sqlite3",
            include_rules=False,
            deny_all=True,
            read_only=True,
        ),
    )
    system = factory.create()

    security = factory.security_service
    policy = factory.action_policy
    approval_service = factory.approval_service
    assert security is not None
    assert policy is not None
    assert approval_service is not None
    assert policy.rules == ()
    assert system.control_transport is not None
    assert system.control_transport._allow_unauthenticated_read_only is False
    assert security._audit_recorder is policy.audit_recorder
    assert approval_service.audit_recorder is policy.audit_recorder

    identity = security.authenticate_identity(
        SecurityCredentials("operator", "test-only-secret")
    )
    assert identity is not None

    denied_action = ProposedAction(
        identity.id,
        ActionType.TASK,
        "task:production-deny-all-check",
        {},
        origin=ActionOrigin.USER,
    )
    with pytest.raises(ActionPolicyError, match="No matching action rule"):
        policy.authorize(identity, denied_action)
    assert policy.audit_recorder.events[-1].allowed is False
    assert policy.audit_recorder.events[-1].phase == "denied"

    readonly_context = ControlContext(
        caller_id=identity.id,
        caller_type="api",
        authenticated_identity=identity,
    )
    health = system.control_plane.execute_request(
        ControlRequest(
            command=KernelCommand.SYSTEM_HEALTH,
            context=readonly_context,
        )
    )
    assert health.success is True

    blocked = system.control_plane.execute_request(
        ControlRequest(
            command=KernelCommand.SERVICE_START,
            context=readonly_context,
            data={"service": "brain"},
        )
    )
    assert blocked.success is False
    assert blocked.error is not None
    assert "read-only mode" in blocked.error

    session_mutation = system.control_plane.execute_request(
        ControlRequest(
            command=KernelCommand.SESSION_CREATE,
            context=readonly_context,
        )
    )
    assert session_mutation.success is False
    assert session_mutation.error is not None
    assert "read-only mode" in session_mutation.error

    cert_path = Path(__file__).resolve().parent / "certs" / "transport-test-cert.pem"
    tls_context = ssl.create_default_context(cafile=str(cert_path))
    system.start()
    try:
        transport = system.control_transport
        assert transport is not None
        unauthenticated_client = ControlPlaneTransportClient(
            host=transport.host,
            port=transport.port,
            ssl_context=tls_context,
        )
        status_request = ControlRequest(
            command=KernelCommand.SYSTEM_HEALTH,
            context=ControlContext(caller_id="untrusted", caller_type="api"),
        )
        unauthenticated_result = unauthenticated_client.execute(status_request)
        assert unauthenticated_result.success is False
        assert unauthenticated_result.error is not None
        assert "Authentication required" in unauthenticated_result.error

        authenticated_client = ControlPlaneTransportClient(
            host=transport.host,
            port=transport.port,
            ssl_context=tls_context,
            credentials=SecurityCredentials("operator", "test-only-secret"),
        )
        authenticated_result = authenticated_client.execute(status_request)
        assert authenticated_result.success is True
    finally:
        system.shutdown()


def test_production_factory_composes_approval_provider_for_high_risk_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    factory = SystemFactory(
        production_security_configuration(
            tmp_path / "audit.sqlite3",
            risk="high",
        ),
    )

    factory.create()

    assert factory.action_policy is not None
    assert factory.approval_service is not None
    assert factory.action_policy.approval_verifier is factory.approval_service


def test_authenticated_control_plane_approves_exact_high_risk_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    factory = SystemFactory(
        production_security_configuration(
            tmp_path / "audit.sqlite3",
            risk="high",
        ),
    )
    system = factory.create()
    security = factory.security_service
    policy = factory.action_policy
    assert security is not None
    assert policy is not None
    approver = security.authenticate_identity(
        SecurityCredentials("operator", "test-only-secret")
    )
    assert approver is not None
    owner = SecurityIdentity("task-owner", "Task Owner", {Role.USER})
    security.grant(Role.USER, Permission.EXECUTE, actor=approver)
    security.register_identity(
        owner,
        SecurityCredentials("task-owner", "task-secret"),
        actor=approver,
    )
    action = ProposedAction(
        owner.id,
        ActionType.TASK,
        "task:health-check",
        {},
        origin=ActionOrigin.USER,
    )
    approval = policy.request_approval(owner, action)

    listed = system.control_plane.execute_request(
        ControlRequest(
            command=KernelCommand.APPROVAL_LIST,
            context=ControlContext(
                caller_id=approver.id,
                caller_type="api",
                authenticated_identity=approver,
            ),
        )
    )
    assert listed.success is True
    assert listed.data["requests"][0]["approval_id"] == approval.approval_id

    decided = system.control_plane.execute_request(
        ControlRequest(
            command=KernelCommand.APPROVAL_DECIDE,
            context=ControlContext(
                caller_id=approver.id,
                caller_type="api",
                authenticated_identity=approver,
            ),
            data={"approval_id": approval.approval_id, "approved": True},
        )
    )
    assert decided.success is True
    assert decided.data["status"] == "approved"
    policy.authorize(owner, action, approval=approval)


def test_production_composition_executes_approved_capability_for_authenticated_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sentinel.capabilities.capability import BaseCapability
    from sentinel.capabilities.constants import CapabilityCategory
    from sentinel.capabilities.metadata import CapabilityMetadata
    from sentinel.memory.access import MemoryAccessMode
    from sentinel.memory.runtime import MemoryRuntimeService
    from sentinel.orchestration.models import OrchestrationRequest
    from sentinel.orchestration.runtime import OrchestrationRuntimeService

    class EchoCapability(BaseCapability):
        def __init__(self) -> None:
            self.calls = 0
            super().__init__(
                CapabilityMetadata(
                    capability_id="system.echo",
                    name="System Echo",
                    description="Returns a bounded message.",
                    category=CapabilityCategory.CUSTOM,
                )
            )

        def run(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return dict(kwargs)

    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")
    cert_dir = Path(__file__).resolve().parent / "certs"
    configuration = BootConfiguration(
        Configuration.from_dict(
            {
                "runtime": {
                    "environment": "production",
                    "data_directory": str(tmp_path / "sentinel-data"),
                },
                "workflow": {
                    "database_path": str(
                        tmp_path / "sentinel-data" / "sentinel-workflows.sqlite3"
                    ),
                },
                "scheduler": {
                    "database_path": str(
                        tmp_path / "sentinel-data" / "sentinel-scheduler.sqlite3"
                    ),
                },
                "memory": {
                    "backend": "encrypted_sqlite",
                    "database_path": str(tmp_path / "integrated-memory.sqlite3"),
                },
                "control_plane": {
                    "tls": {
                        "enabled": True,
                        "certfile": str(cert_dir / "transport-test-cert.pem"),
                        "keyfile": str(cert_dir / "transport-test-key.pem"),
                    },
                    "authentication": {"enabled": True},
                },
                "security": {
                    "action_policy": {
                        "audit_database": str(tmp_path / "integrated.sqlite3"),
                        "rules": [
                            {
                                "action_type": "capability",
                                "operation": "capability:system.echo",
                                "resource_prefix": "capability:system.echo@",
                                "risk": "high",
                                "permission": "execute",
                                "argument_schema": {
                                    "type": "object",
                                    "properties": {
                                        "message": {
                                            "type": "string",
                                            "minLength": 1,
                                            "maxLength": 64,
                                        },
                                    },
                                    "required": ["message"],
                                    "additionalProperties": False,
                                    "x-approval-display": ["message"],
                                },
                            },
                        ],
                    },
                },
            }
        )
    )
    factory = SystemFactory(configuration)
    system = factory.create()
    runtime = system.runtime
    assert runtime is not None
    memory_runtime = runtime.memory
    assert isinstance(memory_runtime, MemoryRuntimeService)
    assert memory_runtime.memory.has_encrypted_persistent_storage
    assert memory_runtime.memory.access_mode is MemoryAccessMode.SECURE
    assert (tmp_path / 'integrated-memory.sqlite3').is_file()
    security = factory.security_service
    policy = factory.action_policy
    approval_service = factory.approval_service
    assert security is not None
    assert policy is not None
    assert approval_service is not None
    approver = security.authenticate_identity(
        SecurityCredentials("operator", "test-only-secret")
    )
    assert approver is not None
    owner = SecurityIdentity("capability-owner", "Capability Owner", {Role.USER})
    security.grant(Role.USER, Permission.EXECUTE, actor=approver)
    security.register_identity(
        owner,
        SecurityCredentials("capability-owner", "owner-secret"),
        actor=approver,
    )
    orchestration = system.kernel.get_typed(
        "orchestration",
        OrchestrationRuntimeService,
    )
    capability = EchoCapability()
    orchestration.capabilities.register(capability)
    action = ProposedAction(
        owner.id,
        ActionType.CAPABILITY,
        "capability:system.echo",
        {"message": "approved"},
        resource="capability:system.echo@1.0.0",
        origin=ActionOrigin.MODEL,
    )
    approval = policy.request_approval(owner, action)
    decided = approval_service.decide(
        approval.approval_id,
        approver,
        approved=True,
    )
    assert decided.status.value == "approved"

    result = orchestration.execute(
        OrchestrationRequest(
            request_id="production-capability-request",
            input="approved",
            context={
                "capability_id": "system.echo",
                "capability_arguments": {"message": "approved"},
            },
            action_approval=approval,
        ),
        identity=owner,
    )

    assert result.success is True
    assert capability.calls == 1
    assert result.data["capability_results"][0]["result"] == {
        "message": "approved",
    }
    events = policy.audit_recorder.events
    assert any(
        event.approval_reference == approval.approval_id
        and event.phase == "execution_started"
        for event in events
    )


def test_factory_rejects_policy_bound_to_different_security_manager(
    tmp_path: Path,
) -> None:
    security = SecurityService()
    unrelated = SecurityService()
    policy = ActionPolicy(
        unrelated.security_manager,
        (
            ActionRule(
                action_type=ActionType.TASK,
                operation="task:health-check",
                risk=ActionRisk.LOW,
            ),
        ),
        audit_recorder=SQLiteActionAuditRecorder(tmp_path / "policy.sqlite3"),
    )
    configuration = production_security_configuration(
        tmp_path / "factory.sqlite3",
    )
    factory = SystemFactory(
        configuration,
        security_service=security,
        action_policy=policy,
    )

    with pytest.raises(ValueError, match="same SecurityManager"):
        factory.create()


def test_factory_security_authorizes_authenticated_identity_end_to_end() -> None:
    cert_dir = Path(__file__).resolve().parent / "certs"
    cert_path = cert_dir / "transport-test-cert.pem"
    key_path = cert_dir / "transport-test-key.pem"

    configuration = BootConfiguration(
        Configuration.from_dict(
            {
                "control_plane": {
                    "tls": {
                        "enabled": True,
                        "certfile": str(cert_path),
                        "keyfile": str(key_path),
                    },
                },
            }
        )
    )

    security = SecurityService()
    security.grant(Role.ADMIN, [Permission.READ, Permission.EXECUTE])
    security.grant(Role.USER, [Permission.READ])

    security.register_identity(
        SecurityIdentity("admin-client", "Admin Client", {Role.ADMIN}),
        SecurityCredentials("admin", "admin-secret"),
    )
    security.register_identity(
        SecurityIdentity("read-client", "Read Client", {Role.USER}),
        SecurityCredentials("read-client", "read-secret"),
    )

    system = SystemFactory(
        configuration,
        security_service=security,
    ).create()

    system.start()

    try:
        assert system.control_transport is not None

        client_context = ssl.create_default_context(
            ssl.Purpose.SERVER_AUTH,
            cafile=str(cert_path),
        )

        read_client = ControlPlaneTransportClient(
            host=system.control_transport.host,
            port=system.control_transport.port,
            ssl_context=client_context,
            credentials=SecurityCredentials(
                "read-client",
                "read-secret",
            ),
        )

        health_result = read_client.execute(
            ControlRequest(
                command=KernelCommand.SYSTEM_HEALTH,
                context=ControlContext(
                    caller_id="read-client",
                    caller_type="api",
                ),
            )
        )

        assert health_result.success is True
        assert health_result.data["healthy"] is True

        spoofed_control_result = read_client.execute(
            ControlRequest(
                command=KernelCommand.SERVICE_START,
                context=ControlContext(
                    caller_id="admin-client",
                    caller_type="system",
                ),
                data={"service": "orchestration"},
            )
        )

        assert spoofed_control_result.success is False
        assert spoofed_control_result.error is not None

    finally:
        system.shutdown()


def test_production_factory_rejects_empty_injected_action_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")

    audit_database = tmp_path / "audit.sqlite3"
    configuration = production_security_configuration(
        audit_database,
        include_rules=False,
    )

    security = SecurityService()
    audit_recorder = SQLiteActionAuditRecorder(audit_database)
    approval_verifier = SQLiteApprovalService(
        audit_database,
        security.security_manager,
        audit_recorder,
    )
    policy = ActionPolicy(
        security.security_manager,
        (),
        audit_recorder=audit_recorder,
        approval_verifier=approval_verifier,
    )

    factory = SystemFactory(
        configuration,
        security_service=security,
        action_policy=policy,
    )

    with pytest.raises(
        RuntimeError,
        match="non-empty ActionPolicy",
    ):
        factory.create()


def test_production_factory_accepts_injected_low_risk_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")

    audit_database = tmp_path / "audit.sqlite3"
    security = SecurityService()
    audit_recorder = SQLiteActionAuditRecorder(audit_database)

    injected_rule = ActionRule(
        action_type=ActionType.TASK,
        operation="task:injected-only",
        risk=ActionRisk.LOW,
    )
    policy = ActionPolicy(
        security.security_manager,
        (injected_rule,),
        audit_recorder=audit_recorder,
    )

    factory = SystemFactory(
        production_security_configuration(audit_database),
        security_service=security,
        action_policy=policy,
    )

    system = factory.create()

    assert factory.action_policy is policy
    assert factory.action_policy is not None
    assert factory.action_policy.rules == (injected_rule,)
    assert factory.approval_service is not None
    assert factory.approval_service is not policy.approval_verifier
    assert system.runtime.action_policy is policy
    assert system.runtime.approval_verifier is policy.approval_verifier


def test_production_factory_rejects_explicit_mismatched_low_risk_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")

    audit_database = tmp_path / "audit.sqlite3"
    security = SecurityService()

    policy_recorder = SQLiteActionAuditRecorder(audit_database)
    policy = ActionPolicy(
        security.security_manager,
        (
            ActionRule(
                action_type=ActionType.TASK,
                operation="task:injected-low-risk",
                risk=ActionRisk.LOW,
            ),
        ),
        audit_recorder=policy_recorder,
    )

    explicit_recorder = SQLiteActionAuditRecorder(audit_database)
    explicit_approval_verifier = SQLiteApprovalService(
        audit_database,
        security.security_manager,
        explicit_recorder,
    )

    factory = SystemFactory(
        production_security_configuration(audit_database),
        security_service=security,
        action_policy=policy,
        approval_verifier=explicit_approval_verifier,
    )

    with pytest.raises(
        ValueError,
        match="approval_verifier must be the policy's verifier",
    ):
        factory.create()


def test_production_factory_accepts_injected_high_risk_policy_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")

    audit_database = tmp_path / "audit.sqlite3"
    security = SecurityService()
    audit_recorder = SQLiteActionAuditRecorder(audit_database)
    approval_verifier = SQLiteApprovalService(
        audit_database,
        security.security_manager,
        audit_recorder,
    )

    policy = ActionPolicy(
        security.security_manager,
        (
            ActionRule(
                action_type=ActionType.TASK,
                operation="task:injected-high-risk",
                risk=ActionRisk.HIGH,
            ),
        ),
        audit_recorder=audit_recorder,
        approval_verifier=approval_verifier,
    )

    factory = SystemFactory(
        production_security_configuration(audit_database),
        security_service=security,
        action_policy=policy,
    )

    system = factory.create()

    assert factory.action_policy is policy
    assert factory.approval_service is approval_verifier
    assert system.runtime.action_policy is policy
    assert system.runtime.approval_verifier is approval_verifier


def test_production_factory_rejects_mismatched_injected_high_risk_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")

    audit_database = tmp_path / "audit.sqlite3"
    security = SecurityService()

    policy_recorder = SQLiteActionAuditRecorder(audit_database)
    policy_approval_verifier = SQLiteApprovalService(
        audit_database,
        security.security_manager,
        policy_recorder,
    )
    policy = ActionPolicy(
        security.security_manager,
        (
            ActionRule(
                action_type=ActionType.TASK,
                operation="task:injected-high-risk",
                risk=ActionRisk.HIGH,
            ),
        ),
        audit_recorder=policy_recorder,
        approval_verifier=policy_approval_verifier,
    )

    explicit_recorder = SQLiteActionAuditRecorder(audit_database)
    explicit_approval_verifier = SQLiteApprovalService(
        audit_database,
        security.security_manager,
        explicit_recorder,
    )

    factory = SystemFactory(
        production_security_configuration(audit_database),
        security_service=security,
        action_policy=policy,
        approval_verifier=explicit_approval_verifier,
    )

    with pytest.raises(
        RuntimeError,
        match="high-risk rules must use the composed approval provider",
    ):
        factory.create()


def test_production_factory_shares_resolved_data_database_across_security_services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SENTINEL_ADMIN_USERNAME", "operator")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "test-only-secret")

    data_root = tmp_path / "production-data"
    cert_dir = Path(__file__).resolve().parent / "certs"
    configuration = BootConfiguration(
        Configuration.from_dict(
            {
                "runtime": {
                    "environment": "production",
                    "data_directory": str(data_root),
                },
                "memory": {
                    "backend": "encrypted_sqlite",
                    "database_path": "data/sentinel-memory.sqlite3",
                },
                "control_plane": {
                    "tls": {
                        "enabled": True,
                        "certfile": str(cert_dir / "transport-test-cert.pem"),
                        "keyfile": str(cert_dir / "transport-test-key.pem"),
                    },
                    "authentication": {"enabled": True},
                },
                "security": {"action_policy": {}},
            }
        )
    )

    security = SecurityService()
    initial_audit = SQLiteActionAuditRecorder(data_root / "action-audit.sqlite3")
    policy = ActionPolicy(
        security.security_manager,
        (
            ActionRule(
                action_type=ActionType.TASK,
                operation="task:production-path-check",
                risk=ActionRisk.LOW,
            ),
        ),
        audit_recorder=initial_audit,
    )

    factory = SystemFactory(
        configuration,
        security_service=security,
        action_policy=policy,
    )
    system = factory.create()

    expected_database = (data_root / "action-audit.sqlite3").resolve()
    assert factory.action_policy is not None
    assert factory.action_policy.audit_recorder is not None
    assert factory.action_policy.audit_recorder.database == expected_database
    assert factory.approval_service is not None
    assert factory.approval_service.database == expected_database

    workflows = system.kernel.get_typed("workflows", SecureWorkflowRuntimeService)
    scheduler = system.kernel.get_typed("scheduler", SecureSchedulerRuntimeService)
    assert workflows._database == data_root / "sentinel-workflows.sqlite3"
    assert scheduler._database == data_root / "sentinel-scheduler.sqlite3"
    assert workflows._database != expected_database
    assert scheduler._database != expected_database
    assert workflows._database != scheduler._database


def test_production_security_composition_requires_explicit_environment() -> None:
    configuration = BootConfiguration(
        Configuration.from_dict(
            {
                "control_plane": {
                    "authentication": {"enabled": True},
                    "tls": {
                        "enabled": True,
                        "certfile": str(
                            Path(__file__).parent / "certs" / "transport-test-cert.pem"
                        ),
                        "keyfile": str(
                            Path(__file__).parent / "certs" / "transport-test-key.pem"
                        ),
                    },
                },
                "security": {
                    "action_policy": {
                        "rules": [],
                    },
                },
            }
        )
    )

    with pytest.raises(RuntimeError, match="runtime.environment: production"):
        SystemFactory(configuration).create()
