from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sentinel.automation.secure_runtime import (
    SecureWorkflowRuntimeService,
    WorkflowRunStatus,
    WorkflowSpec,
    WorkflowStep,
)
from sentinel.execution.exceptions import (
    ExecutionTimeoutError,
    ProcessError,
    TaskCancelledError,
)
from sentinel.execution.isolated_worker import IsolatedWorker, WorkerLimits
from sentinel.execution.runtime import ExecutionRuntimeService
from sentinel.execution.task import TaskInput
from sentinel.infrastructure.secure_scheduler import SecureSchedulerRuntimeService
from sentinel.plugins.constants import PluginState
from sentinel.plugins.dispatch import PluginDispatchIssuer
from sentinel.plugins.exceptions import PluginLoadError
from sentinel.plugins.manifest import (
    PluginManifest,
    PluginOperationDeclaration,
    PluginTrustStore,
    TrustedPluginOperation,
    TrustedPluginRecord,
    hash_module_source,
)
from sentinel.plugins.secure_runtime import (
    PluginMetadata,
    SecurePluginRuntimeService,
)
from sentinel.plugins.signatures import (
    PluginSignatureError,
    PublisherTrustStore,
    TrustedPublisherKey,
    sign_manifest,
)
from sentinel.plugins.state_store import SQLitePluginStateStore
from sentinel.runtime import AuthenticatedIdentityResolver
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
    ActionPolicyError,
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
from tests.security_fixtures import plugin_hook_rule


def _thaw_schema_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw_schema_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_schema_value(item) for item in value]
    return value


def _thaw_schema(schema: Mapping[str, object]) -> dict[str, object]:
    return {key: _thaw_schema_value(value) for key, value in schema.items()}


@dataclass(frozen=True)
class PluginRuntimeFixture:
    service: SecurePluginRuntimeService
    worker: IsolatedWorker
    security: SecurityService
    policy: ActionPolicy
    resolver: Callable[[str], SecurityIdentity | None]
    owner_session: SecuritySession
    other_session: SecuritySession
    audit: InMemoryActionAuditRecorder
    trust_store: PluginTrustStore
    state_store: SQLitePluginStateStore
    temp_directory: TemporaryDirectory[str]
    operations: Mapping[str, PluginOperationDeclaration]
    approver: SecurityIdentity | None = None
    approval_service: SQLiteApprovalService | None = None



def _thaw_json(value: Any) -> Any:
    """Convert frozen JSON containers back to ordinary JSON containers."""
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value

def _build_fixture(
    *,
    include_worker_rule: bool = True,
    worker_risk: ActionRisk = ActionRisk.LOW,
    trusted_hash: str | None = None,
    include_operation: bool = False,
    operation_risk: ActionRisk = ActionRisk.LOW,
    worker_cpu_seconds: int = 30,
    with_approval_service: bool = False,
    publisher_trust_store: PublisherTrustStore | None = None,
    publisher_only: bool = False,
) -> PluginRuntimeFixture:
    security = SecurityService()
    security.grant(Role.USER, (Permission.EXECUTE,))
    temp_directory = TemporaryDirectory(prefix="sentinel-plugin-test-")

    owner = SecurityIdentity(
        "secure-plugin-owner",
        "Secure Plugin Owner",
        {Role.USER},
    )
    other = SecurityIdentity(
        "secure-plugin-other",
        "Secure Plugin Other",
        {Role.USER},
    )

    security.register_identity(
        owner,
        SecurityCredentials("secure-plugin-owner", "owner-secret"),
    )
    security.register_identity(
        other,
        SecurityCredentials("secure-plugin-other", "other-secret"),
    )

    approver: SecurityIdentity | None = None
    approval_service: SQLiteApprovalService | None = None
    if with_approval_service:
        security.grant(Role.ADMIN, (Permission.APPROVE,))
        approver = SecurityIdentity(
            "secure-plugin-approver",
            "Secure Plugin Approver",
            {Role.ADMIN},
        )
        security.register_identity(
            approver,
            SecurityCredentials("secure-plugin-approver", "approver-secret"),
        )
        approval_audit = SQLiteActionAuditRecorder(
            Path(temp_directory.name) / "approval-audit.sqlite3"
        )
        approval_service = SQLiteApprovalService(
            approval_audit.database,
            security.security_manager,
            approval_audit,
        )

    owner_session = security.create_session_for_identity(owner)
    other_session = security.create_session_for_identity(other)

    plugin_operations = (
        "plugin:register@1",
        "plugin:unregister@1",
        "plugin:revoke@1",
        "plugin:load@1",
        "plugin:enable@1",
        "plugin:disable@1",
        "plugin:unload@1",
    )
    rules = [
        ActionRule(
            ActionType.PLUGIN,
            operation,
            risk=ActionRisk.LOW,
            resource_prefix="plugin:",
        )
        for operation in plugin_operations
    ]

    operations: dict[str, PluginOperationDeclaration] = {}
    trusted_operations: dict[str, TrustedPluginOperation] = {}
    if include_operation:
        operation_input = {
            "type": "object",
            "properties": {"message": {"type": "string", "maxLength": 1024}},
            "required": ["message"],
            "additionalProperties": False,
        }
        operation_output = {
            "type": "object",
            "properties": {"echo": {"type": "string", "maxLength": 1024}},
            "required": ["echo"],
            "additionalProperties": False,
        }
        operations["echo"] = PluginOperationDeclaration(
            "echo", "1", operation_input, operation_output
        )
        trusted_operations["echo"] = TrustedPluginOperation(
            "echo",
            "1",
            "tests.execution.worker_fixtures:plugin_echo_operation",
            hash_module_source("tests.execution.worker_fixtures"),
            operation_input,
            operation_output,
        )
        rules.extend(
            (
                ActionRule(
                    ActionType.PLUGIN,
                    "plugin:operation:echo@1",
                    risk=operation_risk,
                    resource="plugin:secure-test@1.0.0",
                    argument_schema={
                        "type": "object",
                        "properties": {
                            "plugin_id": {"const": "secure-test"},
                            "plugin_version": {"const": "1.0.0"},
                            "operation_id": {"const": "echo"},
                            "operation_version": {"const": "1"},
                            "callable_reference": {
                                "const": (
                                    "tests.execution.worker_fixtures:"
                                    "plugin_echo_operation"
                                )
                            },
                            "source_sha256": {
                                "const": hash_module_source(
                                    "tests.execution.worker_fixtures"
                                )
                            },
                            "dependency_hashes": {"type": "object"},
                            "arguments": operation_input,
                            "publisher_id": {"type": "string", "minLength": 1},
                            "key_id": {"type": "string", "minLength": 1},
                            "manifest_digest": {
                                "type": "string",
                                "pattern": "^[0-9a-f]{64}$",
                            },
                        },
                        "required": [
                            "plugin_id", "plugin_version", "operation_id",
                            "operation_version", "callable_reference",
                            "source_sha256", "dependency_hashes", "arguments",
                        ],
                        "dependentRequired": {
                            "publisher_id": ["key_id", "manifest_digest"],
                            "key_id": ["publisher_id", "manifest_digest"],
                            "manifest_digest": ["publisher_id", "key_id"],
                        },
                        "additionalProperties": False,
                    },
                ),
                ActionRule(
                    ActionType.WORKER,
                    "plugin:secure-test:operation:echo@1.0.0",
                    risk=ActionRisk.LOW,
                    resource="tests.execution.worker_fixtures:plugin_echo_operation",
                ),
                *(
                    ActionRule(
                        ActionType.WORKFLOW,
                        operation,
                        risk=ActionRisk.LOW,
                        resource_prefix="workflow:",
                    )
                    for operation in (
                        "workflow:create@1",
                        "workflow:submit@1",
                        "workflow:step@1",
                    )
                ),
                *(
                    ActionRule(
                        ActionType.SCHEDULE,
                        operation,
                        risk=ActionRisk.LOW,
                        resource_prefix="schedule:",
                    )
                    for operation in (
                        "schedule:create@1",
                        "schedule:trigger@1",
                        "schedule:rebind@1",
                        "schedule:cancel@1",
                    )
                ),
            )
        )

    if include_worker_rule:
        base_worker_rule = plugin_hook_rule("secure-test", "load")
        rules.append(
            ActionRule(
                base_worker_rule.action_type,
                base_worker_rule.operation,
                risk=worker_risk,
                resource=base_worker_rule.resource,
                argument_schema=_thaw_json(base_worker_rule.argument_schema),
                permission=base_worker_rule.permission,
                resource_prefix=base_worker_rule.resource_prefix,
            )
        )

    audit = InMemoryActionAuditRecorder()
    policy = ActionPolicy(
        security.security_manager,
        tuple(rules),
        audit_recorder=audit,
        approval_verifier=approval_service,
    )

    worker = IsolatedWorker(
        allowed_modules={"tests.execution.worker_fixtures"},
        limits=WorkerLimits(cpu_seconds=worker_cpu_seconds),
        action_policy=policy,
    )
    resolver = AuthenticatedIdentityResolver(security).resolve
    state_store = SQLitePluginStateStore(
        Path(temp_directory.name) / "plugins.sqlite3"
    )
    trust_store = PluginTrustStore() if publisher_only else PluginTrustStore(
        (
            TrustedPluginRecord(
                "secure-test",
                "1.0.0",
                {"load": "tests.execution.worker_fixtures:plugin_hook"},
                {
                    "load": trusted_hash
                    or hash_module_source("tests.execution.worker_fixtures")
                },
                {},
                trusted_operations,
            ),
        )
    )
    service = SecurePluginRuntimeService(
        worker,
        security,
        policy,
        resolver,
        trust_store,
        state_store,
        publisher_trust_store=publisher_trust_store,
    )

    return PluginRuntimeFixture(
        service,
        worker,
        security,
        policy,
        resolver,
        owner_session,
        other_session,
        audit,
        trust_store,
        state_store,
        temp_directory,
        operations,
        approver,
        approval_service,
    )


def _register_plugin(fixture: PluginRuntimeFixture) -> PluginMetadata:
    manifest = PluginManifest(
        "secure-test",
        "secure-test",
        "1.0.0",
        {"load": "tests.execution.worker_fixtures:plugin_hook"},
        declared_operations=tuple(fixture.operations),
        operations=fixture.operations,
    )
    return fixture.service.register_manifest(fixture.owner_session.token, manifest)


def _fresh_service(
    fixture: PluginRuntimeFixture,
    *,
    trust_store: PluginTrustStore | None = None,
    publisher_trust_store: PublisherTrustStore | None = None,
) -> SecurePluginRuntimeService:
    worker = IsolatedWorker(
        allowed_modules={"tests.execution.worker_fixtures"},
        action_policy=fixture.policy,
    )
    return SecurePluginRuntimeService(
        worker,
        fixture.security,
        fixture.policy,
        fixture.resolver,
        fixture.trust_store if trust_store is None else trust_store,
        fixture.state_store,
        publisher_trust_store=publisher_trust_store,
    )


def _signed_persisted_fixture() -> tuple[
    PluginRuntimeFixture,
    PublisherTrustStore,
]:
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    publisher_trust = PublisherTrustStore(
        (
            TrustedPublisherKey(
                "test-publisher",
                "restore-key",
                public_key,
                ("secure-test",),
            ),
        )
    )
    fixture = _build_fixture(
        publisher_trust_store=publisher_trust,
        publisher_only=True,
    )
    digest = hash_module_source("tests.execution.worker_fixtures")
    manifest = sign_manifest(
        PluginManifest(
            "secure-test",
            "Secure Test",
            "1.0.0",
            {"load": "tests.execution.worker_fixtures:plugin_hook"},
            hook_hashes={"load": digest},
        ),
        publisher_id="test-publisher",
        key_id="restore-key",
        private_key=private_key,
    )
    fixture.service.register_manifest(fixture.owner_session.token, manifest)
    return fixture, publisher_trust



def test_nested_plugin_and_publisher_guards_use_one_lock_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, publisher_trust = _signed_persisted_fixture()
    stack: list[str] = []
    nested_orders: list[tuple[str, str]] = []
    original_plugin_guard = PluginTrustStore.execution_guard
    original_publisher_guard = PublisherTrustStore.authorization_guard

    @contextmanager
    def track_plugin_guard(
        store: PluginTrustStore, manifest: PluginManifest
    ) -> Iterator[dict[str, str]]:
        if stack:
            nested_orders.append((stack[-1], "plugin"))
        stack.append("plugin")
        try:
            with original_plugin_guard(store, manifest) as hashes:
                yield hashes
        finally:
            stack.pop()

    @contextmanager
    def track_publisher_guard(store: PublisherTrustStore) -> Iterator[None]:
        if stack:
            nested_orders.append((stack[-1], "publisher"))
        stack.append("publisher")
        try:
            with original_publisher_guard(store):
                yield
        finally:
            stack.pop()

    monkeypatch.setattr(PluginTrustStore, "execution_guard", track_plugin_guard)
    monkeypatch.setattr(
        PublisherTrustStore, "authorization_guard", track_publisher_guard
    )

    restored: SecurePluginRuntimeService | None = None
    try:
        fixture.service.load(fixture.owner_session.token, "secure-test")
        restored = _fresh_service(
            fixture,
            publisher_trust_store=publisher_trust,
        )
        restored.initialize()
        assert nested_orders
        assert set(nested_orders) == {("plugin", "publisher")}
    finally:
        if restored is not None:
            restored.shutdown()
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_publisher_revocation_cannot_overtake_lifecycle_permit_issuance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, publisher_trust = _signed_persisted_fixture()
    issue_entered = Event()
    release_issue = Event()
    revocation_started = Event()
    revocation_completed = Event()
    original_issue = PluginDispatchIssuer.issue
    original_execute = fixture.worker._execute_plugin_hook  # noqa: SLF001

    def pause_issue(
        issuer: PluginDispatchIssuer,
        **kwargs: Any,
    ) -> Any:
        issue_entered.set()
        assert release_issue.wait(timeout=5)
        return original_issue(issuer, **kwargs)

    def wait_for_revocation(
        callable_ref: str,
        **kwargs: Any,
    ) -> object:
        assert revocation_completed.wait(timeout=5)
        return original_execute(callable_ref, **kwargs)

    def revoke_publisher() -> None:
        revocation_started.set()
        publisher_trust.revoke_publisher("test-publisher")
        revocation_completed.set()

    monkeypatch.setattr(PluginDispatchIssuer, "issue", pause_issue)
    monkeypatch.setattr(
        fixture.worker,
        "_execute_plugin_hook",
        wait_for_revocation,
    )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            try:
                loading = executor.submit(
                    fixture.service.load,
                    fixture.owner_session.token,
                    "secure-test",
                )
                assert issue_entered.wait(timeout=5)
                revoking = executor.submit(revoke_publisher)
                assert revocation_started.wait(timeout=5)
                assert not revocation_completed.wait(timeout=0.1)
                release_issue.set()

                loading.result(timeout=10)
                revoking.result(timeout=10)
            finally:
                release_issue.set()

        # The hook whose permit was issued before revocation completed is
        # allowed to finish. A later lifecycle admission must be rejected.
        with pytest.raises(PluginSignatureError):
            fixture.service.enable(
                fixture.owner_session.token,
                "secure-test",
            )
    finally:
        release_issue.set()
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()



def test_publisher_revocation_cannot_overtake_typed_operation_permit_issuance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    publisher_trust = PublisherTrustStore(
        (
            TrustedPublisherKey(
                "test-publisher",
                "operation-key",
                public_key,
                ("secure-test",),
            ),
        )
    )
    fixture = _build_fixture(
        include_operation=True,
        publisher_trust_store=publisher_trust,
    )
    digest = hash_module_source("tests.execution.worker_fixtures")
    operation = fixture.operations["echo"]
    operation_reference = (
        "tests.execution.worker_fixtures:plugin_echo_operation"
    )
    operation_digest = digest
    signed_operations = {
        "echo": PluginOperationDeclaration(
            operation.operation_id,
            operation.version,
            _thaw_schema(operation.input_schema),
            _thaw_schema(operation.output_schema),
            operation_reference,
            operation_digest,
        )
    }
    manifest = sign_manifest(
        PluginManifest(
            "secure-test",
            "Secure Test",
            "1.0.0",
            {"load": "tests.execution.worker_fixtures:plugin_hook"},
            declared_operations=tuple(signed_operations),
            operations=signed_operations,
            hook_hashes={"load": digest},
        ),
        publisher_id="test-publisher",
        key_id="operation-key",
        private_key=private_key,
    )
    fixture.service.register_manifest(fixture.owner_session.token, manifest)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")

    issue_entered = Event()
    release_issue = Event()
    revocation_started = Event()
    revocation_completed = Event()
    original_issue = PluginDispatchIssuer.issue
    original_execute = fixture.worker._execute_plugin_operation  # noqa: SLF001

    def pause_issue(
        issuer: PluginDispatchIssuer,
        **kwargs: Any,
    ) -> Any:
        issue_entered.set()
        assert release_issue.wait(timeout=5)
        return original_issue(issuer, **kwargs)

    def wait_for_revocation(
        callable_ref: str,
        **kwargs: Any,
    ) -> object:
        assert revocation_completed.wait(timeout=5)
        return original_execute(callable_ref, **kwargs)

    def revoke_publisher() -> None:
        revocation_started.set()
        publisher_trust.revoke_publisher("test-publisher")
        revocation_completed.set()

    monkeypatch.setattr(PluginDispatchIssuer, "issue", pause_issue)
    monkeypatch.setattr(
        fixture.worker,
        "_execute_plugin_operation",
        wait_for_revocation,
    )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            try:
                running = executor.submit(
                    fixture.service.execute_operation,
                    fixture.owner_session.token,
                    "secure-test",
                    "echo",
                    {"message": "admitted before publisher revocation"},
                )
                assert issue_entered.wait(timeout=5)
                revoking = executor.submit(revoke_publisher)
                assert revocation_started.wait(timeout=5)
                assert not revocation_completed.wait(timeout=0.1)
                release_issue.set()

                assert running.result(timeout=10) == {
                    "echo": "admitted before publisher revocation"
                }
                revoking.result(timeout=10)
            finally:
                release_issue.set()

        with pytest.raises(PluginSignatureError):
            fixture.service.execute_operation(
                fixture.owner_session.token,
                "secure-test",
                "echo",
                {"message": "after publisher revocation"},
            )
    finally:
        release_issue.set()
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def _replace_persisted_manifest(
    fixture: PluginRuntimeFixture,
    manifest_json: str,
) -> None:
    with closing(sqlite3.connect(fixture.state_store.database)) as connection:
        with connection:
            connection.execute(
                "UPDATE plugin_registry SET manifest_json=? WHERE plugin_id=?",
                (manifest_json, "secure-test"),
            )


def _unexpected_source_lookup(*_args: Any, **_kwargs: Any) -> str:
    raise AssertionError("untrusted persisted manifest reached source lookup")


def _unexpected_worker_launch(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("untrusted persisted manifest launched a worker")


def test_secure_plugin_registration_and_isolated_lifecycle() -> None:
    fixture = _build_fixture()

    registered = _register_plugin(fixture)

    assert registered == PluginMetadata(
        name="secure-test",
        version="1.0.0",
        plugin_type="extension",
        state="registered",
        owner_id="secure-plugin-owner",
        trust_classification="host_approved_hash",
    )

    loaded = fixture.service.load(
        fixture.owner_session.token,
        "secure-test",
    )

    assert loaded.state == PluginState.LOADED.value
    assert isinstance(loaded, PluginMetadata)
    assert not hasattr(loaded, "load")

    assert any(
        event.action_type == ActionType.PLUGIN.value
        and event.operation == "plugin:load@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    )
    assert any(
        event.action_type == ActionType.WORKER.value
        and event.phase == "completed"
        for event in fixture.audit.events
    )


def test_signed_plugin_registration_is_publisher_authenticated() -> None:
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    publisher_trust = PublisherTrustStore(
        (
            TrustedPublisherKey(
                "test-publisher",
                "release-1",
                public_key,
                ("secure-test",),
            ),
        )
    )
    fixture = _build_fixture(
        publisher_trust_store=publisher_trust,
        publisher_only=True,
    )
    try:
        digest = hash_module_source("tests.execution.worker_fixtures")
        manifest = PluginManifest(
            "secure-test",
            "Secure Test",
            "1.0.0",
            {"load": "tests.execution.worker_fixtures:plugin_hook"},
            hook_hashes={"load": digest},
        )
        signed = sign_manifest(
            manifest,
            publisher_id="test-publisher",
            key_id="release-1",
            private_key=private_key,
        )

        metadata = fixture.service.register_manifest_json(
            fixture.owner_session.token,
            SQLitePluginStateStore.serialize_manifest(signed),
        )

        assert metadata.trust_classification == "publisher_authenticated"
        assert any(
            event.phase == "plugin_signature_verification"
            and event.operation
            == "plugin:signature:verified:test-publisher:release-1"
            and event.allowed
            for event in fixture.audit.events
        )
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_signed_plugin_restores_after_restart() -> None:
    fixture, publisher_trust = _signed_persisted_fixture()
    try:
        restored = _fresh_service(
            fixture,
            publisher_trust_store=publisher_trust,
        )
        restored.initialize()

        metadata = restored.get_plugin(
            fixture.owner_session.token,
            "secure-test",
        )
        assert metadata is not None
        assert metadata.state == PluginState.REGISTERED.value
        assert metadata.trust_classification == "publisher_authenticated"
        assert restored.health()["restore_errors"] == 0
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_altered_signed_manifest_is_rejected_during_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, publisher_trust = _signed_persisted_fixture()
    try:
        stored = fixture.state_store.records()[0]
        altered = json.loads(stored.manifest_json)
        altered["name"] = "tampered-name"
        _replace_persisted_manifest(fixture, json.dumps(altered))
        monkeypatch.setattr(
            "sentinel.plugins.manifest.hash_module_source",
            _unexpected_source_lookup,
        )
        monkeypatch.setattr(
            IsolatedWorker,
            "_execute_plugin_hook",
            _unexpected_worker_launch,
        )

        restored = _fresh_service(
            fixture,
            publisher_trust_store=publisher_trust,
        )
        restored.initialize()

        assert restored.get_plugin(fixture.owner_session.token, "secure-test") is None
        assert restored.health()["restore_errors"] == 1
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_duplicate_keys_in_persisted_signed_manifest_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, publisher_trust = _signed_persisted_fixture()
    try:
        stored = fixture.state_store.records()[0]
        duplicated = stored.manifest_json.replace(
            '"plugin_id":"secure-test"',
            '"plugin_id":"other-plugin","plugin_id":"secure-test"',
            1,
        )
        assert duplicated != stored.manifest_json
        _replace_persisted_manifest(fixture, duplicated)
        monkeypatch.setattr(
            "sentinel.plugins.manifest.hash_module_source",
            _unexpected_source_lookup,
        )
        monkeypatch.setattr(
            IsolatedWorker,
            "_execute_plugin_hook",
            _unexpected_worker_launch,
        )

        restored = _fresh_service(
            fixture,
            publisher_trust_store=publisher_trust,
        )
        restored.initialize()

        assert restored.get_plugin(fixture.owner_session.token, "secure-test") is None
        assert restored.health()["restore_errors"] == 1
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_non_finite_value_in_persisted_signed_manifest_is_rejected() -> None:
    fixture, publisher_trust = _signed_persisted_fixture()
    try:
        stored = fixture.state_store.records()[0]
        malformed = stored.manifest_json[:-1] + ',"unexpected":Infinity}'
        _replace_persisted_manifest(fixture, malformed)

        restored = _fresh_service(
            fixture,
            publisher_trust_store=publisher_trust,
        )
        restored.initialize()

        assert restored.get_plugin(fixture.owner_session.token, "secure-test") is None
        assert restored.health()["restore_errors"] == 1
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_signature_audit_failure_during_restore_prevents_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture, publisher_trust = _signed_persisted_fixture()
    try:
        original_record = fixture.audit.record

        def fail_signature_audit(event: Any) -> None:
            if event.phase == "plugin_signature_verification":
                raise OSError("test audit failure")
            original_record(event)

        monkeypatch.setattr(fixture.audit, "record", fail_signature_audit)
        monkeypatch.setattr(
            IsolatedWorker,
            "_execute_plugin_hook",
            _unexpected_worker_launch,
        )
        restored = _fresh_service(
            fixture,
            publisher_trust_store=publisher_trust,
        )
        restored.initialize()

        assert restored.get_plugin(fixture.owner_session.token, "secure-test") is None
        assert restored.health()["restore_errors"] == 1
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_signed_manifest_tampering_is_rejected_before_registration() -> None:
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    publisher_trust = PublisherTrustStore(
        (
            TrustedPublisherKey(
                "test-publisher",
                "release-1",
                public_key,
                ("secure-test",),
            ),
        )
    )
    fixture = _build_fixture(
        publisher_trust_store=publisher_trust,
        publisher_only=True,
    )
    try:
        digest = hash_module_source("tests.execution.worker_fixtures")
        signed = sign_manifest(
            PluginManifest(
                "secure-test",
                "Secure Test",
                "1.0.0",
                {"load": "tests.execution.worker_fixtures:plugin_hook"},
                hook_hashes={"load": digest},
            ),
            publisher_id="test-publisher",
            key_id="release-1",
            private_key=private_key,
        )
        tampered = PluginManifest(
            signed.plugin_id,
            "Replaced name",
            signed.version,
            signed.hooks,
            hook_hashes=signed.hook_hashes,
            publisher_id=signed.publisher_id,
            key_id=signed.key_id,
            signature_algorithm=signed.signature_algorithm,
            signature=signed.signature,
        )

        with pytest.raises(PluginSignatureError):
            fixture.service.register_manifest(fixture.owner_session.token, tampered)

        assert fixture.service.list_plugins(fixture.owner_session.token) == ()
        assert any(
            event.phase == "plugin_signature_verification" and not event.allowed
            for event in fixture.audit.events
        )
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_valid_plugin_signature_does_not_bypass_action_policy() -> None:
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    publisher_trust = PublisherTrustStore(
        (
            TrustedPublisherKey(
                "test-publisher",
                "release-1",
                public_key,
                ("secure-test",),
            ),
        )
    )
    fixture = _build_fixture(
        publisher_trust_store=publisher_trust,
        publisher_only=True,
    )
    try:
        digest = hash_module_source("tests.execution.worker_fixtures")
        signed = sign_manifest(
            PluginManifest(
                "secure-test",
                "Secure Test",
                "1.0.0",
                {"load": "tests.execution.worker_fixtures:plugin_hook"},
                hook_hashes={"load": digest},
            ),
            publisher_id="test-publisher",
            key_id="release-1",
            private_key=private_key,
        )
        fixture.security.revoke(Role.USER, Permission.EXECUTE)

        with pytest.raises(ActionPolicyError, match="permission"):
            fixture.service.register_manifest(fixture.owner_session.token, signed)

        assert fixture.service.list_plugins(fixture.owner_session.token) == ()
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_secure_plugin_is_scoped_to_registration_owner() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)

    assert (
        fixture.service.get_plugin(
            fixture.other_session.token,
            "secure-test",
        )
        is None
    )
    assert fixture.service.list_plugins(
        fixture.other_session.token
    ) == ()

    with pytest.raises(PermissionError, match="unavailable"):
        fixture.service.load(
            fixture.other_session.token,
            "secure-test",
        )


def test_secure_plugin_rejects_invalid_session() -> None:
    fixture = _build_fixture()

    with pytest.raises(PermissionError, match="authenticated"):
        fixture.service.list_plugins("invalid-session-token")


def test_worker_plugin_adapter_rejects_missing_or_forged_dispatch_permit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture()
    monkeypatch.setattr(
        fixture.worker,
        "_start_worker",
        lambda **kwargs: pytest.fail("plugin worker launched without a permit"),
    )

    with pytest.raises(PermissionError, match="permit is invalid or spent"):
        fixture.worker._execute_plugin_hook(  # noqa: SLF001
            "tests.execution.worker_fixtures:plugin_hook",
            identity=fixture.owner_session.identity,
            approval=None,
            origin=ActionOrigin.USER,
            plugin_name="secure-test",
            plugin_version="1.0.0",
            hook="load",
            expected_source_sha256=hash_module_source(
                "tests.execution.worker_fixtures"
            ),
            permit=object(),  # type: ignore[arg-type]
            timeout=30.0,
        )


def test_secure_plugin_rejects_untrusted_version_before_registration() -> None:
    fixture = _build_fixture()

    with pytest.raises(PermissionError, match="not explicitly trusted"):
        fixture.service.register(
            fixture.owner_session.token,
            "unknown-plugin",
            "1.0.0",
            {"load": "tests.execution.worker_fixtures:plugin_hook"},
        )

    assert fixture.service.list_plugins(fixture.owner_session.token) == ()


def test_secure_plugin_rejects_changed_source_hash_before_registration() -> None:
    fixture = _build_fixture(trusted_hash="0" * 64)

    with pytest.raises(PermissionError, match="trusted content"):
        fixture.service.register(
            fixture.owner_session.token,
            "secure-test",
            "1.0.0",
            {"load": "tests.execution.worker_fixtures:plugin_hook"},
        )


def test_secure_plugin_rejects_entrypoint_substitution() -> None:
    fixture = _build_fixture()

    with pytest.raises(PermissionError, match="entry points"):
        fixture.service.register(
            fixture.owner_session.token,
            "secure-test",
            "1.0.0",
            {"load": "tests.execution.worker_fixtures:add"},
        )


def test_plugin_manifest_snapshots_hooks_and_rejects_invalid_reference() -> None:
    hooks = {"load": "tests.execution.worker_fixtures:plugin_hook"}
    manifest = PluginManifest("secure-test", "Secure Test", "1.0.0", hooks)
    hooks["load"] = "tests.execution.worker_fixtures:add"

    assert manifest.hooks["load"].endswith(":plugin_hook")
    with pytest.raises(TypeError):
        manifest.hooks["load"] = "tests.execution.worker_fixtures:add"  # type: ignore[index]
    with pytest.raises(ValueError, match="invalid lifecycle hook"):
        PluginManifest("bad", "Bad", "1", {"load": "../outside:run"})


def test_revoked_plugin_cannot_start_a_lifecycle_hook() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)
    fixture.trust_store.revoke("secure-test", "1.0.0")

    metadata = fixture.service.get_plugin(
        fixture.owner_session.token,
        "secure-test",
    )
    assert metadata is not None
    assert metadata.trust_classification == "revoked"

    with pytest.raises(PermissionError, match="revoked"):
        fixture.service.load(fixture.owner_session.token, "secure-test")


def test_secure_plugin_api_does_not_accept_caller_selected_origin() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)

    with pytest.raises(TypeError):
        fixture.service.load(
            fixture.owner_session.token,
            "secure-test",
            origin="model",  # type: ignore[call-arg]
        )


def test_plugin_lifecycle_denial_prevents_worker_launch() -> None:
    fixture = _build_fixture(include_worker_rule=False)
    _register_plugin(fixture)

    with pytest.raises(PluginLoadError):
        fixture.service.load(
            fixture.owner_session.token,
            "secure-test",
        )

    metadata = fixture.service.get_plugin(
        fixture.owner_session.token,
        "secure-test",
    )
    assert metadata is not None
    assert metadata.state == PluginState.REGISTERED.value

    assert any(
        event.action_type == ActionType.WORKER.value
        and event.phase == "denied"
        for event in fixture.audit.events
    )


def test_plugin_approval_is_not_reused_for_worker_hook() -> None:
    fixture = _build_fixture(worker_risk=ActionRisk.HIGH)
    _register_plugin(fixture)

    plugin_only_approval = ActionApproval("plugin-only-approval")

    with pytest.raises(PluginLoadError):
        fixture.service.load(
            fixture.owner_session.token,
            "secure-test",
            approval=plugin_only_approval,
        )

    metadata = fixture.service.get_plugin(
        fixture.owner_session.token,
        "secure-test",
    )
    assert metadata is not None
    assert metadata.state == PluginState.REGISTERED.value

    assert any(
        event.action_type == ActionType.WORKER.value
        and event.phase == "denied"
        for event in fixture.audit.events
    )


def test_secure_plugin_shutdown_rejects_later_operations() -> None:
    fixture = _build_fixture()
    fixture.service.shutdown()

    with pytest.raises(RuntimeError, match="shutting down"):
        fixture.service.list_plugins(fixture.owner_session.token)

def test_secure_plugin_reinitialization_preserves_registration() -> None:
    fixture = _build_fixture()
    registered = _register_plugin(fixture)
    token = fixture.owner_session.token

    assert fixture.service.list_plugins(token) == (registered,)

    fixture.service.shutdown()

    with pytest.raises(RuntimeError, match="shutting down"):
        fixture.service.list_plugins(token)

    fixture.service.initialize()

    assert fixture.service.health()["healthy"] is True
    assert fixture.service.list_plugins(token) == (registered,)


def test_restart_restores_registration_in_inactive_state() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")

    restored = _fresh_service(fixture)
    restored.initialize()

    metadata = restored.get_plugin(fixture.owner_session.token, "secure-test")
    assert metadata is not None
    assert metadata.state == PluginState.REGISTERED.value
    assert metadata.trust_classification == "host_approved_hash"
    assert fixture.state_store.records()[0].state == PluginState.REGISTERED.value


def test_historical_host_approved_manifest_schema_remains_supported() -> None:
    fixture = _build_fixture(include_operation=True)
    try:
        _register_plugin(fixture)
        current = json.loads(fixture.state_store.records()[0].manifest_json)
        historical = {
            "schema_version": current["manifest_schema_version"],
            "plugin_id": current["plugin_id"],
            "name": current["name"],
            "version": current["version"],
            "hooks": current["hooks"],
            "required_permissions": current["required_permissions"],
            "declared_operations": current["declared_operations"],
            "runtime_requirements": current["runtime_requirements"],
            "operations": {
                operation_id: {
                    "version": operation["version"],
                    "input_schema": operation["input_schema"],
                    "output_schema": operation["output_schema"],
                }
                for operation_id, operation in current["operations"].items()
            },
        }
        _replace_persisted_manifest(fixture, json.dumps(historical))
        restored_service = _fresh_service(fixture)
        restored_service.initialize()
        metadata = restored_service.get_plugin(
            fixture.owner_session.token,
            "secure-test",
        )

        assert metadata is not None
        assert metadata.trust_classification == "host_approved_hash"
        assert restored_service.operation_version(
            fixture.owner_session.token,
            "secure-test",
            "echo",
        ) == "1"
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


def test_restart_restores_typed_operation_from_current_host_trust() -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")

    restored = _fresh_service(fixture)
    restored.initialize()
    token = fixture.owner_session.token
    metadata = restored.get_plugin(token, "secure-test")
    assert metadata is not None
    assert metadata.state == PluginState.REGISTERED.value
    assert restored.operation_version(token, "secure-test", "echo") == "1"
    with pytest.raises(PermissionError, match="enabled"):
        restored.execute_operation(
            token, "secure-test", "echo", {"message": "inactive"}
        )
    restored.load(token, "secure-test")
    restored.enable(token, "secure-test")
    assert restored.execute_operation(
        token, "secure-test", "echo", {"message": "restored"}
    ) == {"echo": "restored"}


def test_durable_revocation_survives_service_restart() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)
    fixture.service.revoke(
        fixture.owner_session.token,
        "secure-test",
        "security review requested revocation",
    )
    new_trust_store = PluginTrustStore(
        (
            TrustedPluginRecord(
                "secure-test",
                "1.0.0",
                {"load": "tests.execution.worker_fixtures:plugin_hook"},
                {
                    "load": hash_module_source(
                        "tests.execution.worker_fixtures"
                    )
                },
            ),
        )
    )

    restored = _fresh_service(fixture, trust_store=new_trust_store)
    restored.initialize()

    assert restored.list_plugins(fixture.owner_session.token) == ()
    assert fixture.state_store.is_revoked("secure-test", "1.0.0")
    with pytest.raises(PermissionError, match="revoked"):
        restored.register(
            fixture.owner_session.token,
            "secure-test",
            "1.0.0",
            {"load": "tests.execution.worker_fixtures:plugin_hook"},
        )


def test_restart_rejects_changed_trusted_version() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)
    changed_version_trust = PluginTrustStore(
        (
            TrustedPluginRecord(
                "secure-test",
                "2.0.0",
                {"load": "tests.execution.worker_fixtures:plugin_hook"},
                {
                    "load": hash_module_source(
                        "tests.execution.worker_fixtures"
                    )
                },
            ),
        )
    )

    restored = _fresh_service(fixture, trust_store=changed_version_trust)
    restored.initialize()

    assert restored.list_plugins(fixture.owner_session.token) == ()
    assert fixture.state_store.records()[0].state == "invalid"


def test_corrupted_persisted_manifest_is_quarantined() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)
    with (
        closing(sqlite3.connect(fixture.state_store.database)) as connection,
        connection,
    ):
        connection.execute(
            "UPDATE plugin_registry SET manifest_json=? WHERE plugin_id=?",
            ("{corrupted", "secure-test"),
        )

    restored = _fresh_service(fixture)
    restored.initialize()

    assert restored.list_plugins(fixture.owner_session.token) == ()
    assert restored.health()["restore_errors"] == 1
    assert fixture.state_store.records()[0].state == "invalid"


def test_concurrent_registration_has_one_durable_winner() -> None:
    from concurrent.futures import ThreadPoolExecutor

    fixture = _build_fixture()
    barrier = Barrier(2)

    def register_once() -> object:
        barrier.wait(timeout=5)
        try:
            return _register_plugin(fixture)
        except (ValueError, sqlite3.Error) as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(lambda _: register_once(), range(2)))

    assert sum(isinstance(result, PluginMetadata) for result in results) == 1
    assert len(fixture.state_store.records()) == 1
    assert len(fixture.service.list_plugins(fixture.owner_session.token)) == 1


def test_registration_database_failure_does_not_create_live_plugin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture()

    def fail_register(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(fixture.state_store, "register", fail_register)
    with pytest.raises(sqlite3.OperationalError, match="unavailable"):
        _register_plugin(fixture)

    assert fixture.service.list_plugins(fixture.owner_session.token) == ()


def test_durable_lifecycle_transition_is_claimed_once() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)

    fixture.state_store.begin_transition("secure-test", "1.0.0", "load")
    with pytest.raises(RuntimeError, match="stale or already in progress"):
        fixture.state_store.begin_transition("secure-test", "1.0.0", "load")

    assert fixture.state_store.records()[0].state == "transitioning_load"


def test_typed_plugin_operation_is_admitted_and_schema_validated() -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    assert (
        fixture.service.operation_version(
            fixture.owner_session.token,
            "secure-test",
            "echo",
        )
        == "1"
    )
    with pytest.raises(PermissionError, match="enabled"):
        fixture.service.execute_operation(
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": "hello"},
        )

    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    result = fixture.service.execute_operation(
        fixture.owner_session.token,
        "secure-test",
        "echo",
        {"message": "hello"},
    )
    assert result == {"echo": "hello"}


def test_typed_plugin_operation_rejects_invalid_and_cross_owner_calls() -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")

    with pytest.raises(ValueError, match="schema"):
        fixture.service.execute_operation(
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": "hello", "extra": "denied"},
        )
    with pytest.raises(PermissionError, match="unavailable"):
        fixture.service.execute_operation(
            fixture.other_session.token,
            "secure-test",
            "echo",
            {"message": "hello"},
        )


def test_typed_plugin_operation_rechecks_execute_permission_before_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    monkeypatch.setattr(
        fixture.worker,
        "_start_worker",
        lambda **kwargs: pytest.fail("worker launched after permission revocation"),
    )
    fixture.security.revoke(Role.USER, Permission.EXECUTE)

    with pytest.raises(ActionPolicyError, match="permission"):
        fixture.service.execute_operation(
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": "denied"},
        )
    assert any(
        event.operation == "plugin:operation:echo@1"
        and not event.allowed
        for event in fixture.audit.events
    )


def test_typed_plugin_operation_fails_closed_without_required_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture(
        include_operation=True,
        operation_risk=ActionRisk.HIGH,
    )
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    monkeypatch.setattr(
        fixture.worker,
        "_start_worker",
        lambda **kwargs: pytest.fail("worker launched without trusted approval"),
    )

    with pytest.raises(ActionPolicyError, match="approval is required"):
        fixture.service.execute_operation(
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": "approval required"},
        )


def test_high_risk_plugin_operation_requires_exact_one_use_approval() -> None:
    fixture = _build_fixture(
        include_operation=True,
        operation_risk=ActionRisk.HIGH,
        with_approval_service=True,
    )
    assert fixture.approver is not None
    assert fixture.approval_service is not None
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    token = fixture.owner_session.token
    arguments = {"message": "approved payload"}

    with pytest.raises(ActionPolicyError, match="approval is required"):
        fixture.service.execute_operation(
            token,
            "secure-test",
            "echo",
            arguments,
        )

    with pytest.raises(ActionPolicyError, match="approval is required"):
        fixture.service.execute_operation(
            token,
            "secure-test",
            "echo",
            arguments,
            approval=ActionApproval("unknown-approval"),
        )

    approval = fixture.service.request_operation_approval(
        token,
        "secure-test",
        "echo",
        arguments,
    )
    pending = fixture.approval_service.pending_requests(fixture.approver)
    assert len(pending) == 1
    assert pending[0].operation == "plugin:operation:echo@1"
    assert pending[0].resource == "plugin:secure-test@1.0.0"
    assert pending[0].risk is ActionRisk.HIGH
    assert pending[0].action_fingerprint
    assert pending[0].rule_fingerprint
    fixture.approval_service.decide(
        approval.approval_id,
        fixture.approver,
        approved=True,
    )

    with pytest.raises(ActionPolicyError, match="approval is required"):
        fixture.service.execute_operation(
            token,
            "secure-test",
            "echo",
            {"message": "substituted payload"},
            approval=approval,
        )
    assert (
        fixture.approval_service.get_request(
            approval.approval_id,
            fixture.owner_session.identity,
        ).status
        is ApprovalState.APPROVED
    )

    assert fixture.service.execute_operation(
        token,
        "secure-test",
        "echo",
        arguments,
        approval=approval,
    ) == {"echo": "approved payload"}
    with pytest.raises(ActionPolicyError, match="approval is required"):
        fixture.service.execute_operation(
            token,
            "secure-test",
            "echo",
            arguments,
            approval=approval,
        )

    assert (
        fixture.approval_service.get_request(
            approval.approval_id,
            fixture.owner_session.identity,
        ).status
        is ApprovalState.CONSUMED
    )
    operation_events = tuple(
        event
        for event in fixture.audit.events
        if event.operation == "plugin:operation:echo@1"
    )
    assert sum(event.phase == "completed" for event in operation_events) == 1
    assert any(event.phase == "denied" for event in operation_events)


def test_disable_during_operation_admission_blocks_worker_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    token = fixture.owner_session.token
    store = fixture.state_store
    original_guard = store.execution_guard
    admission_waiting = Event()
    release_admission = Event()
    operation_guard_calls = 0

    def pause_operation_admission(
        plugin_id: str,
        version: str,
        *,
        require_enabled: bool = False,
    ) -> Any:
        nonlocal operation_guard_calls
        if require_enabled:
            operation_guard_calls += 1
            if operation_guard_calls == 1:
                admission_waiting.set()
                assert release_admission.wait(timeout=5)
        return original_guard(
            plugin_id,
            version,
            require_enabled=require_enabled,
        )

    monkeypatch.setattr(store, "execution_guard", pause_operation_admission)
    monkeypatch.setattr(
        fixture.worker,
        "_start_worker",
        lambda **kwargs: pytest.fail("worker launched after durable disable"),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(
            fixture.service.execute_operation,
            token,
            "secure-test",
            "echo",
            {"message": "must not launch"},
        )
        assert admission_waiting.wait(timeout=5)
        disabled = fixture.service.disable(token, "secure-test")
        assert disabled.state == PluginState.DISABLED.value
        release_admission.set()
        with pytest.raises(PermissionError, match="not durably enabled"):
            pending.result(timeout=5)

    assert fixture.state_store.records()[0].state == "disabled"
    assert not any(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    )


def test_concurrent_enable_and_disable_transitions_have_single_winners() -> None:
    fixture = _build_fixture()
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    token = fixture.owner_session.token

    def race_transition(
        operation: Callable[[str, str], PluginMetadata],
    ) -> tuple[object, ...]:
        barrier = Barrier(2)

        def run() -> object:
            barrier.wait(timeout=5)
            try:
                return operation(token, "secure-test")
            except RuntimeError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            return tuple(executor.map(lambda _: run(), range(2)))

    enabled = race_transition(fixture.service.enable)
    assert sum(isinstance(result, PluginMetadata) for result in enabled) == 1
    assert sum(isinstance(result, RuntimeError) for result in enabled) == 1
    assert fixture.state_store.records()[0].state == "enabled"

    disabled = race_transition(fixture.service.disable)
    assert sum(isinstance(result, PluginMetadata) for result in disabled) == 1
    assert sum(isinstance(result, RuntimeError) for result in disabled) == 1
    assert fixture.state_store.records()[0].state == "disabled"


def test_typed_plugin_operations_are_independently_admitted_concurrently() -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    token = fixture.owner_session.token

    def invoke(message: str) -> object:
        return fixture.service.execute_operation(
            token,
            "secure-test",
            "echo",
            {"message": message},
        )

    with ThreadPoolExecutor(max_workers=3) as executor:
        results = tuple(executor.map(invoke, ("one", "two", "three")))
    assert results == (
        {"echo": "one"},
        {"echo": "two"},
        {"echo": "three"},
    )
    assert sum(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    ) == 3


def test_workflow_and_scheduler_dispatch_registered_plugin_operation() -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")

    workflows = SecureWorkflowRuntimeService(
        ExecutionRuntimeService(action_policy=fixture.policy),
        fixture.security,
        fixture.policy,
        fixture.resolver,
        Path(fixture.temp_directory.name) / "workflows.sqlite3",
        plugins=fixture.service,
    )
    scheduler = SecureSchedulerRuntimeService(
        workflows,
        fixture.security,
        fixture.policy,
        Path(fixture.temp_directory.name) / "scheduler.sqlite3",
    )
    token = fixture.owner_session.token
    spec = WorkflowSpec(
        "plugin-workflow",
        "1",
        (
            WorkflowStep(
                "echo-step",
                "echo",
                TaskInput(
                    b'{"args":[],"kwargs":{"message":"routed"},"metadata":{}}'
                ),
                plugin_id="secure-test",
                plugin_version="1.0.0",
            ),
        ),
    )
    stale_spec = WorkflowSpec(
        "stale-plugin-workflow",
        "1",
        (
            WorkflowStep(
                "echo-step",
                "echo",
                TaskInput(b'{"args":[],"kwargs":{"message":"stale"},"metadata":{}}'),
                operation_version="2",
                plugin_id="secure-test",
                plugin_version="1.0.0",
            ),
        ),
    )
    with pytest.raises(ValueError, match="version"):
        workflows.register(token, stale_spec)
    workflows.register(token, spec)
    direct = workflows.submit(token, spec.workflow_id, spec.version)
    assert direct.status is WorkflowRunStatus.COMPLETED
    assert direct.completed_steps == 1

    schedule = scheduler.create(token, spec.workflow_id, spec.version, 60)
    with closing(scheduler._connect()) as connection, connection:  # noqa: SLF001
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=200)).isoformat(),
                schedule.schedule_id,
            ),
        )
    assert scheduler.run_due_once() == 1
    occurrence = scheduler.list_occurrences(token, schedule.schedule_id)[0]
    assert occurrence.run_id is not None
    scheduled = workflows.wait(token, occurrence.run_id)
    assert scheduled.status is WorkflowRunStatus.COMPLETED
    assert scheduled.completed_steps == 1
    assert sum(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    ) == 2
    fixture.service.revoke(token, "secure-test", "test revocation")
    denied_direct = workflows.submit(token, spec.workflow_id, spec.version)
    assert denied_direct.status is WorkflowRunStatus.FAILED
    with closing(scheduler._connect()) as connection, connection:  # noqa: SLF001
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=200)).isoformat(),
                schedule.schedule_id,
            ),
        )
    assert scheduler.run_due_once() == 1
    revoked_occurrence = scheduler.list_occurrences(token, schedule.schedule_id)[-1]
    assert revoked_occurrence.run_id is not None
    denied_scheduled = workflows.wait(token, revoked_occurrence.run_id)
    assert denied_scheduled.status is WorkflowRunStatus.FAILED
    assert sum(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    ) == 2


def test_plugin_operation_worker_crashes_do_not_report_success(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    processes: list[subprocess.Popen[bytes]] = []
    start_worker = fixture.worker._start_worker  # noqa: SLF001

    def capture_worker(**kwargs: Any) -> subprocess.Popen[bytes]:
        process = start_worker(**kwargs)
        processes.append(process)
        return process

    fixture.worker._start_worker = capture_worker  # type: ignore[method-assign]  # noqa: SLF001
    marker = tmp_path / "effect-before-worker-crash.txt"
    for message in (
        "__crash__",
        f"__crash_marker__:{marker}",
    ):
        with pytest.raises(ProcessError, match="invalid protocol"):
            fixture.service.execute_operation(
                fixture.owner_session.token,
                "secure-test",
                "echo",
                {"message": message},
            )

    assert marker.read_text(encoding="ascii") == "effect completed"
    assert len(processes) == 2
    assert all(process.poll() is not None for process in processes)
    assert all(
        process.stdin is not None and process.stdin.closed for process in processes
    )
    assert all(
        process.stdout is not None and process.stdout.closed for process in processes
    )
    assert any(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "failed"
        and event.detail == "execution_failed"
        for event in fixture.audit.events
    )
    assert not any(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    )


@pytest.mark.parametrize(
    "response", [None, b"", b"not-json", b'{"ok":"yes"}']
)
def test_plugin_operation_rejects_closed_or_malformed_worker_response(
    monkeypatch: pytest.MonkeyPatch,
    response: bytes | None,
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    script = (
        "import sys; sys.exit(23)"
        if response is None
        else "import sys; sys.stdin.buffer.read(); "
        f"sys.stdout.buffer.write({response!r})"
    )
    processes: list[subprocess.Popen[bytes]] = []
    original_popen = subprocess.Popen

    def malformed_worker(**kwargs: Any) -> subprocess.Popen[bytes]:
        def substitute_command(
            _command: object,
            *args: Any,
            **popen_kwargs: Any,
        ) -> subprocess.Popen[bytes]:
            return original_popen(
                [str(kwargs["executable"]), "-c", script],
                *args,
                **popen_kwargs,
            )

        monkeypatch.setattr(subprocess, "Popen", substitute_command)
        try:
            process = start_worker(**kwargs)
        finally:
            monkeypatch.setattr(subprocess, "Popen", original_popen)
        processes.append(process)
        return process

    start_worker = fixture.worker._start_worker  # noqa: SLF001
    monkeypatch.setattr(fixture.worker, "_start_worker", malformed_worker)
    with pytest.raises(ProcessError, match="invalid protocol"):
        fixture.service.execute_operation(
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": "malformed response"},
        )
    assert len(processes) == 1
    assert processes[0].poll() is not None
    assert processes[0].stdout is not None and processes[0].stdout.closed
    assert any(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "failed"
        for event in fixture.audit.events
    )


def test_plugin_operation_timeout_cleans_worker_and_propagates_to_workflow_schedule(
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    fixture.worker._limits = WorkerLimits(cpu_seconds=1)  # noqa: SLF001
    processes: list[subprocess.Popen[bytes]] = []
    start_worker = fixture.worker._start_worker  # noqa: SLF001

    def capture_worker(**kwargs: Any) -> subprocess.Popen[bytes]:
        process = start_worker(**kwargs)
        processes.append(process)
        return process

    fixture.worker._start_worker = capture_worker  # type: ignore[method-assign]  # noqa: SLF001
    with pytest.raises(ExecutionTimeoutError):
        fixture.service.execute_operation(
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": "__sleep__"},
        )

    workflows = SecureWorkflowRuntimeService(
        ExecutionRuntimeService(action_policy=fixture.policy),
        fixture.security,
        fixture.policy,
        fixture.resolver,
        Path(fixture.temp_directory.name) / "timeout-workflows.sqlite3",
        plugins=fixture.service,
    )
    scheduler = SecureSchedulerRuntimeService(
        workflows,
        fixture.security,
        fixture.policy,
        Path(fixture.temp_directory.name) / "timeout-scheduler.sqlite3",
    )
    token = fixture.owner_session.token
    spec = WorkflowSpec(
        "timeout-plugin-workflow",
        "1",
        (
            WorkflowStep(
                "slow",
                "echo",
                TaskInput(
                    b'{"args":[],"kwargs":{"message":"__sleep__"},"metadata":{}}'
                ),
                plugin_id="secure-test",
                plugin_version="1.0.0",
            ),
        ),
    )
    workflows.register(token, spec)
    workflow_run = workflows.submit(token, spec.workflow_id, spec.version)
    assert workflow_run.status is WorkflowRunStatus.UNCERTAIN

    schedule = scheduler.create(token, spec.workflow_id, spec.version, 60)
    with closing(scheduler._connect()) as connection, connection:  # noqa: SLF001
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=200)).isoformat(),
                schedule.schedule_id,
            ),
        )
    assert scheduler.run_due_once() == 1
    occurrence = scheduler.list_occurrences(token, schedule.schedule_id)[0]
    assert occurrence.run_id is not None
    scheduled_run = workflows.wait(token, occurrence.run_id)
    assert scheduled_run.status is WorkflowRunStatus.UNCERTAIN
    assert len(processes) == 3
    assert all(process.poll() is not None for process in processes)
    assert all(
        process.stdout is not None and process.stdout.closed
        for process in processes
    )
    assert sum(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "failed"
        for event in fixture.audit.events
    ) >= 3


def test_plugin_operation_cancellation_terminates_running_worker(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    marker = tmp_path / "plugin-worker-started.txt"
    cancel = Event()
    processes: list[subprocess.Popen[bytes]] = []
    start_worker = fixture.worker._start_worker  # noqa: SLF001

    def capture_worker(**kwargs: Any) -> subprocess.Popen[bytes]:
        process = start_worker(**kwargs)
        processes.append(process)
        return process

    fixture.worker._start_worker = capture_worker  # type: ignore[method-assign]  # noqa: SLF001
    message = f"__sleep_marker__:{marker}"
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            fixture.service.execute_operation,
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": message},
            cancel_event=cancel,
        )
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), "plugin callback did not start"
        cancel.set()
        with pytest.raises(TaskCancelledError) as cancelled:
            future.result(timeout=5)

    assert cancelled.value.side_effect_possible is True
    assert len(processes) == 1
    assert processes[0].poll() is not None
    assert processes[0].stdout is not None and processes[0].stdout.closed
    assert any(
        event.operation == "plugin:secure-test:operation:echo@1.0.0"
        and event.phase == "cancelled"
        and event.detail == "cancelled"
        for event in fixture.audit.events
    )


def test_cancellation_during_output_validation_does_not_publish_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    import sentinel.plugins.secure_runtime as secure_runtime

    validation_entered = Event()
    continue_validation = Event()
    cancel = Event()
    processes: list[subprocess.Popen[bytes]] = []
    start_worker = fixture.worker._start_worker  # noqa: SLF001
    validate_output = secure_runtime._validate_operation_output

    def capture_worker(**kwargs: Any) -> subprocess.Popen[bytes]:
        process = start_worker(**kwargs)
        processes.append(process)
        return process

    def pause_output_validation(
        schema: Mapping[str, object],
        result: object,
    ) -> object:
        validation_entered.set()
        assert continue_validation.wait(timeout=5)
        return validate_output(schema, result)

    monkeypatch.setattr(fixture.worker, "_start_worker", capture_worker)
    monkeypatch.setattr(
        secure_runtime,
        "_validate_operation_output",
        pause_output_validation,
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            fixture.service.execute_operation,
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": "validated but not published"},
            cancel_event=cancel,
        )
        try:
            assert validation_entered.wait(timeout=10)
            assert len(processes) == 1
            assert processes[0].poll() == 0
            cancel.set()
        finally:
            continue_validation.set()
        with pytest.raises(TaskCancelledError) as cancelled:
            future.result(timeout=5)

    assert cancelled.value.side_effect_possible is True
    assert len(processes) == 1
    assert processes[0].poll() is not None
    assert processes[0].stdout is not None and processes[0].stdout.closed
    assert processes[0].stdin is not None and processes[0].stdin.closed
    operation_events = tuple(
        event
        for event in fixture.audit.events
        if event.operation == "plugin:operation:echo@1"
    )
    assert any(
        event.phase == "cancelled" and event.detail == "cancelled"
        for event in operation_events
    )
    assert not any(event.phase == "completed" for event in operation_events)


def test_revocation_blocks_new_admission_but_admitted_operation_finishes() -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    token = fixture.owner_session.token
    message = "admitted before revocation"
    admitted = Event()
    release_worker = Event()
    revocation_persisted = Event()
    execute_operation = fixture.worker._execute_plugin_operation  # noqa: SLF001
    persist_trust_revocation = fixture.trust_store.revoke

    def pause_after_admission(*args: Any, **kwargs: Any) -> object:
        admitted.set()
        assert release_worker.wait(timeout=5)
        return execute_operation(*args, **kwargs)

    def signal_trust_revocation(plugin_id: str, version: str) -> None:
        revocation_persisted.set()
        persist_trust_revocation(plugin_id, version)

    fixture.worker._execute_plugin_operation = pause_after_admission  # type: ignore[method-assign]  # noqa: SLF001
    fixture.trust_store.revoke = signal_trust_revocation  # type: ignore[method-assign]  # noqa: SLF001

    with ThreadPoolExecutor(max_workers=2) as executor:
        running = executor.submit(
            fixture.service.execute_operation,
            token,
            "secure-test",
            "echo",
            {"message": message},
        )
        revocation = None
        try:
            assert admitted.wait(timeout=5), "operation did not reach worker dispatch"
            revocation = executor.submit(
                fixture.service.revoke,
                token,
                "secure-test",
                "concurrent test revocation",
            )
            assert revocation_persisted.wait(timeout=5)
            assert fixture.state_store.is_revoked("secure-test", "1.0.0")
        finally:
            release_worker.set()
        assert running.result(timeout=5) == {"echo": message}
        assert revocation is not None
        assert revocation.result(timeout=5).trust_classification == "revoked"
        assert fixture.state_store.records()[0].state == "revoked"
        with pytest.raises(PermissionError, match="quarantined|revoked"):
            fixture.service.execute_operation(
                token,
                "secure-test",
                "echo",
                {"message": "after revocation"},
            )

    assert any(
        event.operation == "plugin:revoke@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    )
    assert any(
        event.operation == "plugin:operation:echo@1"
        and event.phase == "completed"
        for event in fixture.audit.events
    )


def test_prelaunch_plugin_cancellation_does_not_start_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    cancel = Event()
    cancel.set()
    monkeypatch.setattr(
        fixture.worker,
        "_start_worker",
        lambda **kwargs: pytest.fail("cancelled operation launched a worker"),
    )

    with pytest.raises(TaskCancelledError) as cancelled:
        fixture.service.execute_operation(
            fixture.owner_session.token,
            "secure-test",
            "echo",
            {"message": "prelaunch cancellation"},
            cancel_event=cancel,
        )
    assert cancelled.value.side_effect_possible is False


def test_scheduled_plugin_cancellation_reaches_running_worker(tmp_path: Path) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    workflows = SecureWorkflowRuntimeService(
        ExecutionRuntimeService(action_policy=fixture.policy),
        fixture.security,
        fixture.policy,
        fixture.resolver,
        Path(fixture.temp_directory.name) / "cancel-workflows.sqlite3",
        plugins=fixture.service,
    )
    scheduler = SecureSchedulerRuntimeService(
        workflows,
        fixture.security,
        fixture.policy,
        Path(fixture.temp_directory.name) / "cancel-scheduler.sqlite3",
    )
    token = fixture.owner_session.token
    marker = tmp_path / "scheduled-worker-started.txt"
    message = f"__sleep_marker__:{marker}"
    spec = WorkflowSpec(
        "cancel-scheduled-plugin-workflow",
        "1",
        (
            WorkflowStep(
                "slow",
                "echo",
                TaskInput(
                    json.dumps(
                        {"args": [], "kwargs": {"message": message}, "metadata": {}},
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ),
                plugin_id="secure-test",
                plugin_version="1.0.0",
            ),
        ),
    )
    workflows.register(token, spec)
    schedule = scheduler.create(token, spec.workflow_id, spec.version, 60)
    with closing(scheduler._connect()) as connection, connection:  # noqa: SLF001
        connection.execute(
            "UPDATE secure_schedules SET next_run_at=? WHERE schedule_id=?",
            (
                (datetime.now(UTC) - timedelta(milliseconds=200)).isoformat(),
                schedule.schedule_id,
            ),
        )
    assert scheduler.run_due_once() == 1
    occurrence = scheduler.list_occurrences(token, schedule.schedule_id)[0]
    assert occurrence.run_id is not None
    deadline = time.monotonic() + 10
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert marker.exists(), "scheduled plugin callback did not start"

    assert scheduler.cancel(token, schedule.schedule_id)
    run = workflows.wait(token, occurrence.run_id)
    assert run.status is WorkflowRunStatus.UNCERTAIN
    assert (
        scheduler.list_occurrences(token, schedule.schedule_id)[0].status
        == "uncertain"
    )


def test_workflow_shutdown_cancels_plugin_worker_and_records_uncertain(
    tmp_path: Path,
) -> None:
    fixture = _build_fixture(include_operation=True)
    _register_plugin(fixture)
    fixture.service.load(fixture.owner_session.token, "secure-test")
    fixture.service.enable(fixture.owner_session.token, "secure-test")
    workflows = SecureWorkflowRuntimeService(
        ExecutionRuntimeService(action_policy=fixture.policy),
        fixture.security,
        fixture.policy,
        fixture.resolver,
        Path(fixture.temp_directory.name) / "shutdown-workflows.sqlite3",
        plugins=fixture.service,
    )
    token = fixture.owner_session.token
    marker = tmp_path / "shutdown-worker-started.txt"
    message = f"__sleep_marker__:{marker}"
    spec = WorkflowSpec(
        "shutdown-plugin-workflow",
        "1",
        (
            WorkflowStep(
                "slow",
                "echo",
                TaskInput(
                    json.dumps(
                        {"args": [], "kwargs": {"message": message}, "metadata": {}},
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ),
                plugin_id="secure-test",
                plugin_version="1.0.0",
            ),
        ),
    )
    workflows.register(token, spec)
    run = workflows.prepare(token, spec.workflow_id, spec.version)
    assert workflows.dispatch(token, run.run_id)
    deadline = time.monotonic() + 10
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert marker.exists(), "workflow plugin callback did not start"

    workflows.shutdown()
    stopped = workflows.get_run(token, run.run_id)
    assert stopped is not None
    assert stopped.status is WorkflowRunStatus.UNCERTAIN

def test_restart_quarantines_second_persisted_version_of_same_plugin_id() -> None:
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    publisher_trust = PublisherTrustStore(
        (
            TrustedPublisherKey(
                "test-publisher",
                "duplicate-version-key",
                public_key,
                ("secure-test",),
            ),
        )
    )
    fixture = _build_fixture(
        publisher_trust_store=publisher_trust,
        publisher_only=True,
    )
    digest = hash_module_source("tests.execution.worker_fixtures")
    try:
        first = sign_manifest(
            PluginManifest(
                "secure-test",
                "Secure Test",
                "1.0.0",
                {"load": "tests.execution.worker_fixtures:plugin_hook"},
                hook_hashes={"load": digest},
            ),
            publisher_id="test-publisher",
            key_id="duplicate-version-key",
            private_key=private_key,
        )
        fixture.service.register_manifest(fixture.owner_session.token, first)
        second = sign_manifest(
            PluginManifest(
                "secure-test",
                "Secure Test",
                "2.0.0",
                {"load": "tests.execution.worker_fixtures:plugin_hook"},
                hook_hashes={"load": digest},
            ),
            publisher_id="test-publisher",
            key_id="duplicate-version-key",
            private_key=private_key,
        )
        fixture.state_store.register(second, fixture.owner_session.identity.id)

        restored = _fresh_service(
            fixture,
            publisher_trust_store=publisher_trust,
        )
        try:
            restored.initialize()
            records = {
                (record.plugin_id, record.version): record.state
                for record in fixture.state_store.records()
            }
            assert records[("secure-test", "1.0.0")] == PluginState.REGISTERED.value
            assert records[("secure-test", "2.0.0")] == "invalid"
            assert restored.health()["restore_errors"] == 1
            metadata = restored.get_plugin(
                fixture.owner_session.token,
                "secure-test",
            )
            assert metadata is not None
            assert metadata.version == "1.0.0"
        finally:
            restored.shutdown()
    finally:
        fixture.service.shutdown()
        fixture.temp_directory.cleanup()


