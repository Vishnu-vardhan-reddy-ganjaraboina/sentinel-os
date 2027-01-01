from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from sentinel.memory import (
    BaseMemoryEntry,
    MemoryMaintenanceAuthorizer,
    MemoryMaintenanceOperation,
    MemoryMaintenanceService,
    PersistentMemoryStore,
)
from sentinel.memory.encrypted_store import EncryptedStorageBackend
from sentinel.memory.ownership import MemoryOwnershipStatus, MemoryOwnerType
from sentinel.security.action_policy import (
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
from sentinel.security.manager import SecurityManager
from sentinel.storage.backends.sqlite import SQLiteBackend


def _service(owner_id: str = "owner-a"):
    security = SecurityManager()
    security.grant(Role.ADMIN, {Permission.CONFIGURE, Permission.DELETE})
    identity = SecurityIdentity(owner_id, owner_id, {Role.ADMIN})
    credentials = SecurityCredentials(owner_id, f"{owner_id}-secret")
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None

    audit = InMemoryActionAuditRecorder()
    rules = tuple(
        ActionRule(
            action_type=ActionType.WORKFLOW,
            operation=operation.policy_operation,
            risk=ActionRisk.LOW,
            permission=(
                Permission.DELETE
                if operation is MemoryMaintenanceOperation.CLEAR_SYSTEM
                else Permission.CONFIGURE
            ),
            resource_prefix="memory:",
        )
        for operation in MemoryMaintenanceOperation
    )
    policy = ActionPolicy(security, rules, audit_recorder=audit)
    service = MemoryMaintenanceService(MemoryMaintenanceAuthorizer(policy))
    return session, audit, service


def _add_user_memory(
    store: PersistentMemoryStore,
    owner_id: str,
    memory_id: str,
    value: str,
) -> None:
    store.add(
        BaseMemoryEntry(
            memory_id,
            {"value": value},
            ttl=None,
            owner_id=owner_id,
            owner_type=MemoryOwnerType.USER,
            ownership_status=MemoryOwnershipStatus.ASSIGNED,
        )
    )


def test_owner_export_import_round_trip_isolated_to_session_owner(tmp_path):
    session, audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "source.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_backend = SQLiteBackend(tmp_path / "destination.sqlite3")
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(source_store, session.identity.id, "owned-1", "private")
        _add_user_memory(source_store, "owner-b", "other-1", "other-owner")
        source_store.add(BaseMemoryEntry("system-1", {"value": "system"}, ttl=None))

        export_path = tmp_path / "owner-export.json"
        assert service.export_owner(session, source_store, export_path) == export_path

        document = json.loads(export_path.read_text(encoding="utf-8"))
        assert document["owner_id"] == session.identity.id
        assert [record["id"] for record in document["records"]] == ["owned-1"]

        assert service.import_owner(session, destination_store, export_path) == 1
        imported = destination_store.list_for_owner(session.identity.id)
        assert len(imported) == 1
        assert imported[0].id == "owned-1"
        assert imported[0].content == {"value": "private"}
        assert imported[0].owner_type is MemoryOwnerType.USER
        assert imported[0].ownership_status is MemoryOwnershipStatus.ASSIGNED
        assert destination_store.list_for_owner("owner-b") == []
        assert destination_store.list() == []

        assert [event.phase for event in audit.events if event.allowed] == [
            "authorized",
            "completed",
            "authorized",
            "completed",
        ]
    finally:
        source_backend.close()
        destination_backend.close()





def test_owner_import_rejects_checksum_tampering(tmp_path):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "checksum-source.sqlite3")
    destination_backend = SQLiteBackend(tmp_path / "checksum-destination.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(source_store, session.identity.id, "checksum-1", "private")
        export_path = tmp_path / "checksum-export.json"
        service.export_owner(session, source_store, export_path)

        raw = export_path.read_bytes()
        needle = b'"value":"private"'
        if raw.count(needle) != 1:
            raise AssertionError("Expected exactly one serialized private value.")

        export_path.write_bytes(raw.replace(needle, b'"value":"tampered"', 1))

        with pytest.raises(ValueError):
            service.import_owner(session, destination_store, export_path)

        assert destination_store.list_for_owner(session.identity.id) == []
    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_import_rejects_duplicate_record_ids_with_valid_checksum(tmp_path):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "duplicate-id-source.sqlite3")
    destination_backend = SQLiteBackend(tmp_path / "duplicate-id-destination.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(source_store, session.identity.id, "same-id", "private")
        export_path = tmp_path / "duplicate-record-id.json"
        service.export_owner(session, source_store, export_path)

        document = json.loads(export_path.read_text(encoding="utf-8"))
        body = {key: value for key, value in document.items() if key != "sha256"}
        body["records"].append(dict(body["records"][0]))

        document["sha256"] = hashlib.sha256(
            json.dumps(
                body,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()

        export_path.write_text(
            json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
            encoding="utf-8",
            newline="",
        )

        with pytest.raises(ValueError):
            service.import_owner(session, destination_store, export_path)

        assert destination_store.list_for_owner(session.identity.id) == []
    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_export_import_round_trip_with_encrypted_backends(tmp_path):
    session, _audit, service = _service()
    source_raw = SQLiteBackend(tmp_path / "encrypted-source.sqlite3")
    destination_raw = SQLiteBackend(tmp_path / "encrypted-destination.sqlite3")

    source_store = PersistentMemoryStore(
        EncryptedStorageBackend(
            source_raw,
            EncryptedStorageBackend.generate_key(),
        )
    )
    destination_store = PersistentMemoryStore(
        EncryptedStorageBackend(
            destination_raw,
            EncryptedStorageBackend.generate_key(),
        )
    )

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "encrypted-owner-record",
            "encrypted-private-value",
        )

        export_path = tmp_path / "encrypted-owner-export.json"
        service.export_owner(session, source_store, export_path)

        assert service.import_owner(session, destination_store, export_path) == 1

        imported = destination_store.list_for_owner(session.identity.id)
        assert len(imported) == 1
        assert imported[0].id == "encrypted-owner-record"
        assert imported[0].content == {"value": "encrypted-private-value"}
        assert destination_store.list_for_owner("owner-b") == []
    finally:
        source_raw.close()
        destination_raw.close()




def test_owner_import_approval_is_invalidated_when_source_bytes_change(tmp_path):
    security = SecurityManager()
    security.grant(Role.ADMIN, {Permission.CONFIGURE, Permission.APPROVE})

    requester = SecurityIdentity(
        "import-requester", "Import Requester", {Role.ADMIN}
    )
    approver = SecurityIdentity(
        "import-approver", "Import Approver", {Role.ADMIN}
    )
    requester_credentials = SecurityCredentials(
        "import-requester", "requester-secret"
    )
    approver_credentials = SecurityCredentials(
        "import-approver", "approver-secret"
    )
    security.register_identity(requester, requester_credentials)
    security.register_identity(approver, approver_credentials)

    session = security.create_session(requester_credentials)
    assert session is not None

    approval_db = tmp_path / "import-approval.sqlite3"
    audit = SQLiteActionAuditRecorder(approval_db)
    provider = SQLiteApprovalService(approval_db, security, audit)

    export_rule = ActionRule(
        action_type=ActionType.WORKFLOW,
        operation=MemoryMaintenanceOperation.EXPORT_OWNER.policy_operation,
        risk=ActionRisk.LOW,
        permission=Permission.CONFIGURE,
        resource_prefix="memory:",
    )
    import_rule = ActionRule(
        action_type=ActionType.WORKFLOW,
        operation=MemoryMaintenanceOperation.IMPORT_OWNER.policy_operation,
        risk=ActionRisk.HIGH,
        permission=Permission.CONFIGURE,
        resource_prefix="memory:",
    )
    policy = ActionPolicy(
        security,
        (export_rule, import_rule),
        audit_recorder=audit,
        approval_verifier=provider,
    )
    service = MemoryMaintenanceService(MemoryMaintenanceAuthorizer(policy))

    source_backend = SQLiteBackend(tmp_path / "approval-source.sqlite3")
    destination_backend = SQLiteBackend(tmp_path / "approval-destination.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "approval-bound-record",
            "approved-content",
        )
        export_path = tmp_path / "approval-bound-export.json"
        service.export_owner(session, source_store, export_path)
        original_bytes = export_path.read_bytes()

        proposal = service.prepare_import_owner_action(
            session, destination_store, export_path
        )
        approval = policy.request_approval(session.identity, proposal)

        decided = provider.decide(
            approval.approval_id,
            approver,
            approved=True,
        )
        assert decided.status is ApprovalState.APPROVED

        # Even harmless byte changes must not match the approved fingerprint.
        export_path.write_bytes(original_bytes + b"\n")

        with pytest.raises(
            ActionPolicyError,
            match="Explicit action approval is required",
        ):
            service.import_owner(
                session,
                destination_store,
                export_path,
                approval=approval,
            )

        assert provider.get_request(
            approval.approval_id, session.identity
        ).status is ApprovalState.APPROVED
        assert destination_store.list_for_owner(session.identity.id) == []

        # Restoring the exact approved bytes allows the same approval once.
        export_path.write_bytes(original_bytes)

        assert service.import_owner(
            session,
            destination_store,
            export_path,
            approval=approval,
        ) == 1

        assert provider.get_request(
            approval.approval_id, session.identity
        ).status is ApprovalState.CONSUMED
        imported = destination_store.list_for_owner(session.identity.id)
        assert [entry.id for entry in imported] == ["approval-bound-record"]
    finally:
        source_backend.close()
        destination_backend.close()


@pytest.mark.parametrize("location", ["envelope", "record"])
def test_owner_import_rejects_duplicate_json_keys(tmp_path, location):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "duplicate-source.sqlite3")
    destination_backend = SQLiteBackend(tmp_path / "duplicate-destination.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(source_store, session.identity.id, "owned-1", "private")
        export_path = tmp_path / "duplicate-export.json"
        service.export_owner(session, source_store, export_path)

        raw = export_path.read_bytes()
        document = json.loads(raw.decode("utf-8"))

        if location == "envelope":
            duplicate = (
                b'{"format":'
                + json.dumps(document["format"]).encode("utf-8")
                + b","
                + raw[1:]
            )
        else:
            needle = b'"id":"owned-1"'
            if raw.count(needle) != 1:
                raise AssertionError("Expected exactly one serialized record ID.")
            duplicate = raw.replace(
                needle,
                needle + b',"id":"owned-1"',
                1,
            )

        export_path.write_bytes(duplicate)

        with pytest.raises(ValueError, match="duplicate JSON object keys"):
            service.import_owner(session, destination_store, export_path)

        assert destination_store.list_for_owner(session.identity.id) == []
    finally:
        source_backend.close()
        destination_backend.close()

def test_owner_import_rejects_export_for_a_different_session_owner(tmp_path):
    owner_a, _audit_a, service_a = _service("owner-a")
    owner_b, _audit_b, service_b = _service("owner-b")
    source_backend = SQLiteBackend(tmp_path / "source.sqlite3")
    destination_backend = SQLiteBackend(tmp_path / "destination.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(source_store, owner_a.identity.id, "owned-a", "secret")
        export_path = tmp_path / "owner-a.json"
        service_a.export_owner(owner_a, source_store, export_path)

        with pytest.raises(PermissionError, match="different owner"):
            service_b.import_owner(owner_b, destination_store, export_path)

        assert destination_store.list_for_owner(owner_b.identity.id) == []
    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_import_rejects_existing_ids_without_overwriting_or_partial_import(
    tmp_path,
):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "source.sqlite3")
    destination_backend = SQLiteBackend(tmp_path / "destination.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(source_store, session.identity.id, "duplicate-id", "exported")
        _add_user_memory(source_store, session.identity.id, "new-id", "new")
        export_path = tmp_path / "owner-export.json"
        service.export_owner(session, source_store, export_path)

        _add_user_memory(
            destination_store, session.identity.id, "duplicate-id", "keep-existing"
        )

        with pytest.raises(ValueError, match="already exists"):
            service.import_owner(session, destination_store, export_path)

        imported = destination_store.list_for_owner(session.identity.id)
        assert [entry.id for entry in imported] == ["duplicate-id"]
        assert imported[0].content == {"value": "keep-existing"}
        assert not destination_store.exists("new-id", owner_id=session.identity.id)
    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_import_rolls_back_all_records_after_mid_import_failure(
    tmp_path, monkeypatch
):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "source.sqlite3")
    destination_backend = SQLiteBackend(tmp_path / "destination.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(source_store, session.identity.id, "first-id", "first")
        _add_user_memory(source_store, session.identity.id, "second-id", "second")
        export_path = tmp_path / "owner-export.json"
        service.export_owner(session, source_store, export_path)

        original_add = destination_store.add
        calls = 0

        def fail_on_second_add(entry):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("simulated storage failure")
            original_add(entry)

        monkeypatch.setattr(destination_store, "add", fail_on_second_add)

        with pytest.raises(RuntimeError, match="simulated storage failure"):
            service.import_owner(session, destination_store, export_path)

        assert calls == 2
        assert destination_store.list_for_owner(session.identity.id) == []
    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_import_retries_success_audit_without_duplicate_records(tmp_path):
    session, _audit, service = _service()

    source_backend = SQLiteBackend(
        tmp_path / "audit-retry-source.sqlite3"
    )
    destination_backend = SQLiteBackend(
        tmp_path / "audit-retry-destination.sqlite3"
    )

    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    class FailCompletedOnce:
        def __init__(self) -> None:
            self.events: list[object] = []
            self.failed = False

        def record(self, event: object) -> None:
            if (
                getattr(event, "phase", None) == "completed"
                and not self.failed
            ):
                self.failed = True
                raise OSError("simulated audit outage")

            self.events.append(event)

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "retry-1",
            "recoverable",
        )

        export_path = tmp_path / "audit-retry-export.json"
        service.export_owner(session, source_store, export_path)

        recorder = FailCompletedOnce()
        service._authorizer.policy._audit = recorder

        with pytest.raises(
            ActionPolicyError,
            match="outcome audit recording failed",
        ):
            service.import_owner(
                session,
                destination_store,
                export_path,
            )

        # Import and receipt should commit together before outcome auditing.
        assert len(
            destination_store.list_for_owner(session.identity.id)
        ) == 1
        assert recorder.failed is True

        # Retry the identical operation without duplicate records.
        assert (
            service.import_owner(
                session,
                destination_store,
                export_path,
            )
            == 1
        )

        imported = destination_store.list_for_owner(
            session.identity.id
        )

        assert len(imported) == 1
        assert imported[0].id == "retry-1"

        assert [
            getattr(event, "phase", None)
            for event in recorder.events
        ] == [
            "authorized",
            "authorized",
            "completed",
        ]

    finally:
        source_backend.close()
        destination_backend.close()

def test_owner_import_recovers_audit_failure_with_fresh_high_risk_approval(
    tmp_path,
):
    security = SecurityManager()
    security.grant(Role.ADMIN, {Permission.CONFIGURE, Permission.APPROVE})

    requester = SecurityIdentity(
        "recovery-requester", "Recovery Requester", {Role.ADMIN}
    )
    approver = SecurityIdentity(
        "recovery-approver", "Recovery Approver", {Role.ADMIN}
    )
    requester_credentials = SecurityCredentials(
        "recovery-requester", "requester-secret"
    )
    approver_credentials = SecurityCredentials(
        "recovery-approver", "approver-secret"
    )
    security.register_identity(requester, requester_credentials)
    security.register_identity(approver, approver_credentials)

    session = security.create_session(requester_credentials)
    assert session is not None

    approval_db = tmp_path / "recovery-approval.sqlite3"
    audit = SQLiteActionAuditRecorder(approval_db)
    provider = SQLiteApprovalService(approval_db, security, audit)

    class FailCompletedOnce:
        def __init__(self):
            self.events = []
            self.armed = False
            self.failed = False

        def record(self, event):
            if (
                self.armed
                and getattr(event, "phase", None) == "completed"
                and not self.failed
            ):
                self.failed = True
                raise OSError("simulated completion audit outage")

            self.events.append(event)
            audit.record(event)

    recorder = FailCompletedOnce()

    rules = (
        ActionRule(
            action_type=ActionType.WORKFLOW,
            operation=MemoryMaintenanceOperation.EXPORT_OWNER.policy_operation,
            risk=ActionRisk.LOW,
            permission=Permission.CONFIGURE,
            resource_prefix="memory:",
        ),
        ActionRule(
            action_type=ActionType.WORKFLOW,
            operation=MemoryMaintenanceOperation.IMPORT_OWNER.policy_operation,
            risk=ActionRisk.HIGH,
            permission=Permission.CONFIGURE,
            resource_prefix="memory:",
        ),
    )

    policy = ActionPolicy(
        security,
        rules,
        audit_recorder=recorder,
        approval_verifier=provider,
    )
    service = MemoryMaintenanceService(MemoryMaintenanceAuthorizer(policy))

    source_backend = SQLiteBackend(
        tmp_path / "high-risk-source.sqlite3"
    )
    destination_backend = SQLiteBackend(
        tmp_path / "high-risk-destination.sqlite3"
    )
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "high-risk-recovery-1",
            "recoverable approved content",
        )

        export_path = tmp_path / "high-risk-recovery-export.json"
        service.export_owner(session, source_store, export_path)

        def obtain_approval():
            proposal = service.prepare_import_owner_action(
                session, destination_store, export_path
            )
            approval = policy.request_approval(session.identity, proposal)
            decided = provider.decide(
                approval.approval_id,
                approver,
                approved=True,
            )
            assert decided.status is ApprovalState.APPROVED
            return approval

        first_approval = obtain_approval()
        recorder.armed = True

        with pytest.raises(
            ActionPolicyError,
            match="outcome audit recording failed",
        ):
            service.import_owner(
                session,
                destination_store,
                export_path,
                approval=first_approval,
            )

        # The database commit survives the completion-audit outage.
        assert len(
            destination_store.list_for_owner(session.identity.id)
        ) == 1
        assert provider.get_request(
            first_approval.approval_id, session.identity
        ).status is ApprovalState.CONSUMED

        # The consumed approval must not authorize another attempt.
        with pytest.raises(ActionPolicyError):
            service.import_owner(
                session,
                destination_store,
                export_path,
                approval=first_approval,
            )

        # A fresh approval for the identical operation recovers the receipt.
        second_approval = obtain_approval()
        assert service.import_owner(
            session,
            destination_store,
            export_path,
            approval=second_approval,
        ) == 1

        assert provider.get_request(
            second_approval.approval_id, session.identity
        ).status is ApprovalState.CONSUMED

        imported = destination_store.list_for_owner(session.identity.id)
        assert len(imported) == 1
        assert imported[0].id == "high-risk-recovery-1"

        assert [
            getattr(event, "phase", None) for event in recorder.events
        ] == [
            "authorized",
            "completed",
            "authorized",
            "denied",
            "authorized",
            "completed",
        ]

    finally:
        source_backend.close()
        destination_backend.close()


@pytest.mark.parametrize(
    "corruption",
    [
        "invalid_json",
        "duplicate_json_keys",
        "wrong_owner",
        "wrong_fingerprint",
        "wrong_record_count",
    ],
)
def test_owner_import_rejects_corrupt_receipts(tmp_path, corruption):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "receipt-source.sqlite3")
    destination_backend = SQLiteBackend(
        tmp_path / "receipt-destination.sqlite3"
    )
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "receipt-corruption-1",
            "receipt validation",
        )
        export_path = tmp_path / "receipt-corruption-export.json"
        service.export_owner(session, source_store, export_path)

        assert service.import_owner(
            session, destination_store, export_path
        ) == 1

        receipt_keys = [
            key
            for key in destination_backend.keys()
            if key.startswith("sentinel:memory:owner-import:v1:")
        ]
        assert len(receipt_keys) == 1
        receipt_key = receipt_keys[0]

        original = destination_backend.get(receipt_key)
        assert isinstance(original, str)
        receipt = json.loads(original)

        if corruption == "invalid_json":
            corrupted = "{invalid-json"
        elif corruption == "duplicate_json_keys":
            corrupted = (
                '{"version":1,"version":1,'
                f'"owner_id":{json.dumps(session.identity.id)},'
                f'"fingerprint":{json.dumps(receipt["fingerprint"])},'
                '"record_count":1}'
            )
        else:
            if corruption == "wrong_owner":
                receipt["owner_id"] = "different-owner"
            elif corruption == "wrong_fingerprint":
                receipt["fingerprint"] = "0" * 64
            elif corruption == "wrong_record_count":
                receipt["record_count"] += 1

            corrupted = json.dumps(
                receipt,
                sort_keys=True,
                separators=(",", ":"),
            )

        destination_backend.set(receipt_key, corrupted)

        with pytest.raises(ValueError):
            service.import_owner(
                session, destination_store, export_path
            )

        imported = destination_store.list_for_owner(session.identity.id)
        assert len(imported) == 1
        assert imported[0].id == "receipt-corruption-1"

    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_import_retry_does_not_restore_deleted_records(tmp_path):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "deleted-source.sqlite3")
    destination_backend = SQLiteBackend(
        tmp_path / "deleted-destination.sqlite3"
    )
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "receipt-deleted-1",
            "original import",
        )
        export_path = tmp_path / "deleted-record-export.json"
        service.export_owner(session, source_store, export_path)

        assert service.import_owner(
            session, destination_store, export_path
        ) == 1

        assert destination_store.exists(
            "receipt-deleted-1", owner_id=session.identity.id
        )

        destination_store.remove(
            "receipt-deleted-1", owner_id=session.identity.id
        )

        # A receipt represents historical completion, not restoration.
        assert service.import_owner(
            session, destination_store, export_path
        ) == 1

        assert not destination_store.exists(
            "receipt-deleted-1", owner_id=session.identity.id
        )
        assert destination_store.list_for_owner(session.identity.id) == []

    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_import_rolls_back_when_receipt_write_fails(
    tmp_path, monkeypatch
):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "rollback-source.sqlite3")
    destination_backend = SQLiteBackend(
        tmp_path / "rollback-destination.sqlite3"
    )
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    original_set = destination_backend.set

    def fail_receipt_write(key, value):
        if key.startswith("sentinel:memory:owner-import:v1:"):
            raise OSError("simulated receipt write failure")
        original_set(key, value)

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "receipt-rollback-1",
            "must roll back",
        )
        export_path = tmp_path / "receipt-rollback-export.json"
        service.export_owner(session, source_store, export_path)

        monkeypatch.setattr(destination_backend, "set", fail_receipt_write)

        with pytest.raises(OSError, match="receipt write failure"):
            service.import_owner(
                session, destination_store, export_path
            )

        assert destination_store.list_for_owner(session.identity.id) == []

        assert not any(
            key.startswith("sentinel:memory:owner-import:v1:")
            for key in destination_backend.keys()
        )

    finally:
        source_backend.close()
        destination_backend.close()

def test_concurrent_owner_imports_share_database_lock(tmp_path):
    session, _audit, service = _service()

    source_backend = SQLiteBackend(tmp_path / "concurrent-source.sqlite3")
    destination_path = tmp_path / "concurrent-destination.sqlite3"
    destination_backend_a = SQLiteBackend(destination_path)
    destination_backend_b = SQLiteBackend(destination_path)

    source_store = PersistentMemoryStore(source_backend)
    destination_store_a = PersistentMemoryStore(destination_backend_a)
    destination_store_b = PersistentMemoryStore(destination_backend_b)

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "concurrent-import-1",
            "concurrent import content",
        )

        export_path = tmp_path / "concurrent-import-export.json"
        service.export_owner(session, source_store, export_path)

        barrier = Barrier(2)

        def run_import(store):
            barrier.wait(timeout=10)
            return service.import_owner(session, store, export_path)

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(run_import, destination_store_a)
            second = executor.submit(run_import, destination_store_b)

            assert first.result(timeout=20) == 1
            assert second.result(timeout=20) == 1

        imported = destination_store_a.list_for_owner(session.identity.id)

        assert len(imported) == 1
        assert imported[0].id == "concurrent-import-1"

        receipts = [
            key
            for key in destination_backend_a.keys()
            if key.startswith("sentinel:memory:owner-import:v1:")
        ]
        assert len(receipts) == 1

    finally:
        source_backend.close()
        destination_backend_a.close()
        destination_backend_b.close()

def _run_owner_import_process(
    destination_path,
    export_path,
    receipt_barrier,
    result_queue,
):
    import traceback

    backend = None

    try:
        result_queue.put(("stage", "worker_started"))
        session, _audit, service = _service()
        result_queue.put(("stage", "before_backend_init"))
        backend = SQLiteBackend(destination_path)
        result_queue.put(("stage", "after_backend_init"))
        store = PersistentMemoryStore(backend)

        result_queue.put(("stage", "ready_to_import"))
        receipt_barrier.wait(timeout=30)
        result_queue.put(("stage", "starting_import"))

        imported_count = service.import_owner(
            session,
            store,
            export_path,
        )

        result_queue.put(("ok", imported_count))

    except BaseException as exc:
        result_queue.put(
            ("error", repr(exc), traceback.format_exc())
        )

    finally:
        if backend is not None:
            backend.close()


def test_cross_process_owner_imports_share_database(
    tmp_path,
):
    import multiprocessing

    context = multiprocessing.get_context("spawn")

    session, _audit, service = _service()

    source_backend = SQLiteBackend(
        tmp_path / "cross-process-source.sqlite3"
    )
    source_store = PersistentMemoryStore(source_backend)

    destination_path = str(
        tmp_path / "cross-process-destination.sqlite3"
    )
    export_path = str(
        tmp_path / "cross-process-export.json"
    )

    try:
        _add_user_memory(
            source_store,
            session.identity.id,
            "cross-process-memory-1",
            "cross-process-value",
        )

        service.export_owner(
            session,
            source_store,
            export_path,
        )
    finally:
        source_backend.close()

    receipt_barrier = context.Barrier(2)
    result_queue = context.Queue()

    processes = [
        context.Process(
            target=_run_owner_import_process,
            args=(
                destination_path,
                export_path,
                receipt_barrier,
                result_queue,
            ),
        )
        for _ in range(2)
    ]

    try:
        for process in processes:
            process.start()

        for process in processes:
            process.join(timeout=40)

        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
                pytest.fail(
                    "Cross-process import worker timed out."
                )

        results = []
        stages = []

        while len(results) < len(processes):
            item = result_queue.get(timeout=10)

            if item[0] == "stage":
                stages.append(item)
            else:
                results.append(item)

        print("Worker progress:", stages)
        print("Worker results:", results)

        assert all(
            process.exitcode == 0
            for process in processes
        ), f"Worker exit codes: {[p.exitcode for p in processes]}"

        errors = [
            result
            for result in results
            if result[0] != "ok"
        ]

        assert not errors, (
            "At least one concurrent import failed:\n"
            + "\n".join(str(item) for item in errors)
        )

        assert sorted(result[1] for result in results) == [1, 1]

        destination_backend = SQLiteBackend(destination_path)

        try:
            destination_store = PersistentMemoryStore(
                destination_backend
            )

            imported = destination_store.list_for_owner(
                session.identity.id
            )

            assert len(imported) == 1
            assert imported[0].id == "cross-process-memory-1"

            receipts = [
                key
                for key in destination_backend.keys()
                if key.startswith(
                    "sentinel:memory:owner-import:v1:"
                )
            ]

            assert len(receipts) == 1

        finally:
            destination_backend.close()

    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)

        result_queue.close()
        result_queue.join_thread()

def test_owner_import_rejects_non_integer_version_even_when_checksum_is_valid(
    tmp_path,
):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "version-source.sqlite3")
    destination_backend = SQLiteBackend(tmp_path / "version-destination.sqlite3")
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(source_store, session.identity.id, "version-1", "private")
        export_path = tmp_path / "version-export.json"
        service.export_owner(session, source_store, export_path)

        document = json.loads(export_path.read_text(encoding="utf-8"))
        body = {key: value for key, value in document.items() if key != "sha256"}
        body["version"] = 1.0
        document["version"] = 1.0
        document["sha256"] = hashlib.sha256(
            json.dumps(
                body,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        export_path.write_text(
            json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
            encoding="utf-8",
        )

        # Exercise the envelope validator directly so this regression test
        # isolates version typing from approval/fingerprint lifecycle behavior.
        with pytest.raises(ValueError, match="version"):
            service._validate_owner_import(
                export_path.read_bytes(), session.identity.id
            )

        assert destination_store.list_for_owner(session.identity.id) == []
    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_encrypted_export_import_round_trip(tmp_path):
    session, _audit, service = _service()
    source_backend = SQLiteBackend(tmp_path / "encrypted-export-source.sqlite3")
    destination_backend = SQLiteBackend(
        tmp_path / "encrypted-export-destination.sqlite3"
    )
    source_store = PersistentMemoryStore(source_backend)
    destination_store = PersistentMemoryStore(destination_backend)

    try:
        _add_user_memory(
            source_store, session.identity.id, "encrypted-round-trip", "private-value"
        )
        export_path = tmp_path / "encrypted-owner-export.json"
        service.export_owner(
            session,
            source_store,
            export_path,
            passphrase="correct horse battery staple",
        )

        raw = export_path.read_bytes()
        assert b"private-value" not in raw
        assert b'"ciphertext"' in raw

        with pytest.raises(ValueError, match="authentication failed"):
            service.import_owner(
                session,
                destination_store,
                export_path,
                passphrase="incorrect passphrase",
            )
        assert destination_store.list_for_owner(session.identity.id) == []

        assert service.import_owner(
            session,
            destination_store,
            export_path,
            passphrase="correct horse battery staple",
        ) == 1
        imported = destination_store.list_for_owner(session.identity.id)
        assert [(entry.id, entry.content) for entry in imported] == [
            ("encrypted-round-trip", {"value": "private-value"})
        ]
    finally:
        source_backend.close()
        destination_backend.close()


def test_owner_encrypted_export_rejects_empty_passphrase_without_publishing(tmp_path):
    session, _audit, service = _service()
    backend = SQLiteBackend(tmp_path / "encrypted-export-invalid.sqlite3")
    store = PersistentMemoryStore(backend)
    destination = tmp_path / "invalid-passphrase-export.json"

    try:
        _add_user_memory(store, session.identity.id, "one-record", "private")
        with pytest.raises(ValueError, match="passphrase length"):
            service.export_owner(
                session, store, destination, passphrase=""
            )
        assert not destination.exists()
        assert list(tmp_path.glob(".invalid-passphrase-export.json.*")) == []
    finally:
        backend.close()
