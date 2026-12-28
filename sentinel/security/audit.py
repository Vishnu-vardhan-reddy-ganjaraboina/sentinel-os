"""Durable SQLite audit recording for ActionPolicy decisions and outcomes."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import RLock
from uuid import uuid4

from sentinel.security.action_policy import ActionAuditEvent

_SAFE_DETAILS = frozenset(
    {
        "Action denied by policy.",
        "An authenticated identity is required.",
        "Action principal does not match the authenticated identity.",
        "No matching action rule is configured.",
        "Action arguments do not match the policy schema.",
        "Identity lacks the required permission.",
        "Explicit action approval is required.",
        "Invalid action proposal.",
        "invalid_receipt",
        "receipt_binding_invalid",
        "authorization_revoked_before_admission",
        "completed",
        "task_failed",
        "capability_failed",
        "launch_error",
        "timeout",
        "terminated",
        "cancelled",
        "expired",
        "submission_failed",
        "execution_failed",
        "invalid_arguments",
        "authentication_failed",
    }
)


class SQLiteActionAuditRecorder:
    """Append-only audit rows with a verifiable SHA-256 hash chain.

    Records contain action metadata and a fingerprint, never action arguments
    or results. The chain detects row edits, middle deletion and reordering.
    It cannot detect suffix truncation or a full rewrite without an external
    checkpoint/key; an attacker able to rewrite the database can recompute it.
    """

    def __init__(self, database: str | Path) -> None:
        self.database = Path(database).expanduser().resolve()
        if self.database.exists() and self.database.is_dir():
            raise ValueError("audit database path must name a file")
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        with closing(self._connect()) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS action_audit (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_json TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL UNIQUE
                )
                """
            )

    def record(self, event: ActionAuditEvent) -> None:
        """Persist one redacted audit event; errors are fail-closed to caller."""
        if not isinstance(event, ActionAuditEvent):
            raise TypeError("event must be an ActionAuditEvent")
        with self._lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if not self.verify_in_transaction(connection):
                    raise RuntimeError(
                        "Action audit integrity verification failed."
                    )
                self.record_in_transaction(connection, event)
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()

    def record_in_transaction(
        self,
        connection: sqlite3.Connection,
        event: ActionAuditEvent,
    ) -> None:
        """Append an event using a caller-owned transaction on this database."""
        if not isinstance(connection, sqlite3.Connection):
            raise TypeError("connection must be a sqlite3.Connection.")
        if not connection.in_transaction:
            raise RuntimeError("connection must already have a transaction.")
        if not isinstance(event, ActionAuditEvent):
            raise TypeError("event must be an ActionAuditEvent")
        database_path = next(
            (
                Path(row[2]).resolve()
                for row in connection.execute("PRAGMA database_list")
                if row[1] == "main" and row[2]
            ),
            None,
        )
        if database_path != self.database:
            raise ValueError("connection does not target this audit database.")
        event_json = json.dumps(
            _event_payload(event),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        row = connection.execute(
            "SELECT event_hash FROM action_audit ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous_hash = "" if row is None else str(row[0])
        event_hash = _hash_event(previous_hash, event_json)
        connection.execute(
            "INSERT INTO action_audit"
            "(event_json, previous_hash, event_hash) VALUES (?, ?, ?)",
            (event_json, previous_hash, event_hash),
        )

    def verify_in_transaction(self, connection: sqlite3.Connection) -> bool:
        """Verify the existing chain using a caller-owned SQLite transaction."""
        if not isinstance(connection, sqlite3.Connection):
            raise TypeError("connection must be a sqlite3.Connection.")
        if not connection.in_transaction:
            raise RuntimeError("connection must already have a transaction.")
        previous = ""
        for event_json, stored_previous, stored_hash in connection.execute(
            "SELECT event_json, previous_hash, event_hash "
            "FROM action_audit ORDER BY sequence"
        ):
            if stored_previous != previous:
                return False
            expected = _hash_event(previous, event_json)
            if not hmac.compare_digest(expected, str(stored_hash)):
                return False
            previous = str(stored_hash)
        return True

    def verify_integrity(self) -> bool:
        """Verify every event hash and chain link without returning event data."""
        return self._verify_path(self.database)

    def backup_to(self, destination: str | Path) -> Path:
        """Create a consistent, integrity-verified backup without overwriting."""
        target = Path(destination).expanduser().resolve()
        self._restore_verified(self.database, target)
        return target

    @classmethod
    def restore_from(
        cls,
        backup: str | Path,
        destination: str | Path,
    ) -> SQLiteActionAuditRecorder:
        """Restore a verified backup to a new path, refusing replacement."""
        source = Path(backup).expanduser().resolve()
        target = Path(destination).expanduser().resolve()
        cls._restore_verified(source, target)
        return cls(target)

    @staticmethod
    def _verify_path(database: Path) -> bool:
        if not database.is_file():
            return False
        try:
            with closing(sqlite3.connect(database, timeout=5.0)) as connection:
                rows = connection.execute(
                    "SELECT event_json, previous_hash, event_hash "
                    "FROM action_audit ORDER BY sequence"
                ).fetchall()
        except sqlite3.Error:
            return False
        expected_previous = ""
        for event_json, previous_hash, event_hash in rows:
            if previous_hash != expected_previous:
                return False
            expected_hash = _hash_event(previous_hash, event_json)
            if not hmac.compare_digest(expected_hash, event_hash):
                return False
            expected_previous = event_hash
        return True

    @classmethod
    def _restore_verified(cls, source: Path, target: Path) -> None:
        if source == target:
            raise ValueError("audit backup and destination must differ")
        if not cls._verify_path(source):
            raise ValueError("audit backup is missing or failed integrity checks")
        if target.exists():
            raise FileExistsError(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        source_connection: sqlite3.Connection | None = None
        target_connection: sqlite3.Connection | None = None
        try:
            source_connection = sqlite3.connect(source, timeout=5.0)
            target_connection = sqlite3.connect(temporary, timeout=5.0)
            source_connection.backup(target_connection)
            target_connection.close()
            target_connection = None
            source_connection.close()
            source_connection = None
            if not cls._verify_path(temporary):
                raise RuntimeError("audit backup failed post-copy integrity checks")
            if os.name == "nt":
                # Windows rename fails when the destination already exists.
                os.rename(temporary, target)
            else:
                # Hard-link creation is atomic and never replaces a target.
                os.link(temporary, target)
                temporary.unlink()
        except Exception:
            if target_connection is not None:
                target_connection.close()
            if source_connection is not None:
                source_connection.close()
            temporary.unlink(missing_ok=True)
            raise

    @property
    def events(self) -> tuple[ActionAuditEvent, ...]:
        """Return persisted event metadata in append order."""
        if not self.verify_integrity():
            raise RuntimeError("Action audit integrity verification failed.")
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT event_json FROM action_audit ORDER BY sequence"
            ).fetchall()
        return tuple(_event_from_payload(json.loads(row[0])) for row in rows)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database, timeout=5.0)


def _event_payload(event: ActionAuditEvent) -> dict[str, object]:
    return {
        "timestamp": event.timestamp.isoformat(),
        "principal_id": event.principal_id,
        "action_type": event.action_type,
        "operation": event.operation,
        "resource": event.resource,
        "action_fingerprint": event.action_fingerprint,
        "phase": event.phase,
        "allowed": event.allowed,
        "detail": _safe_detail(event.detail),
        "correlation_id": event.correlation_id,
        "actor_id": event.actor_id,
        "approval_reference": event.approval_reference,
        "rule_fingerprint": event.rule_fingerprint,
    }


def _event_from_payload(payload: dict[str, object]) -> ActionAuditEvent:
    allowed = payload.get("allowed")
    if not isinstance(allowed, bool):
        raise ValueError("Persisted audit event has an invalid decision value.")
    if not isinstance(payload.get("principal_id"), str):
        raise ValueError("Persisted audit event has an invalid principal.")
    return ActionAuditEvent(
        timestamp=datetime.fromisoformat(str(payload["timestamp"])),
        principal_id=str(payload["principal_id"]),
        action_type=str(payload["action_type"]),
        operation=str(payload["operation"]),
        resource=(None if payload["resource"] is None else str(payload["resource"])),
        action_fingerprint=str(payload["action_fingerprint"]),
        phase=str(payload["phase"]),
        allowed=allowed,
        detail=None if payload["detail"] is None else str(payload["detail"]),
        correlation_id=str(payload.get("correlation_id", "")),
        actor_id=(
            None if payload.get("actor_id") is None else str(payload["actor_id"])
        ),
        approval_reference=(
            None
            if payload.get("approval_reference") is None
            else str(payload["approval_reference"])
        ),
        rule_fingerprint=(
            None
            if payload.get("rule_fingerprint") is None
            else str(payload["rule_fingerprint"])
        ),
    )


def _hash_event(previous_hash: str, event_json: str) -> str:
    digest = hashlib.sha256()
    digest.update(previous_hash.encode("ascii"))
    digest.update(b"\0")
    digest.update(event_json.encode("utf-8"))
    return digest.hexdigest()


def _safe_detail(detail: str | None) -> str | None:
    if detail in _SAFE_DETAILS:
        return detail
    if detail is not None and re.fullmatch(r"exit_code:-?\d+", detail):
        return detail
    return None
