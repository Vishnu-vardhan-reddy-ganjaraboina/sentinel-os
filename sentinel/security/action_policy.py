"""Policy boundary for operations that can cause privileged side effects.

The policy treats a proposed action as data. It never derives authority from
the action's contents or from a model supplied caller identity.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from threading import RLock
from types import MappingProxyType
from typing import Any, Protocol, TypeVar
from uuid import uuid4

from jsonschema import Draft202012Validator, ValidationError

from sentinel.security.constants import Permission
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager

_ResultT = TypeVar("_ResultT")
_MAX_PENDING_RECEIPTS = 4096


class ExecutionAdmissionReceipt:
    """Opaque, policy-issued proof for one normalized execution admission.

    This in-process receipt coordinates trusted Sentinel code. It is not an
    operating-system sandbox against arbitrary Python code in this process.
    """

    __slots__ = ("_token",)

    def __new__(cls) -> ExecutionAdmissionReceipt:
        raise TypeError("Admission receipts can only be issued by ActionPolicy.")

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Admission receipts are immutable.")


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


class ActionType(StrEnum):
    """Kinds of effectful operations evaluated by the policy boundary."""

    COMMAND = "command"
    PROCESS = "process"
    TASK = "task"
    CAPABILITY = "capability"
    WORKER = "worker"
    PLUGIN = "plugin"
    DEVICE = "device"
    WORKFLOW = "workflow"
    SCHEDULE = "schedule"
    PROVIDER = "provider"


class ActionRisk(StrEnum):
    """Risk classification supplied by trusted policy configuration."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ActionOrigin(StrEnum):
    """Trusted caller classification attached outside model output."""

    USER = "user"
    SYSTEM = "system"
    MODEL = "model"


class ActionPolicyError(PermissionError):
    """Raised when policy, approval, or required audit checks fail."""


@dataclass(frozen=True, slots=True)
class ProposedAction:
    """Immutable action proposal with a stable approval fingerprint."""

    principal_id: str
    action_type: ActionType
    operation: str
    arguments: Mapping[str, Any]
    resource: str | None = None
    origin: ActionOrigin = ActionOrigin.USER
    correlation_id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self) -> None:
        if not isinstance(self.principal_id, str) or not self.principal_id.strip():
            raise ValueError("principal_id must be a non-empty string.")
        if not isinstance(self.action_type, ActionType):
            raise TypeError("action_type must be an ActionType.")
        if not isinstance(self.operation, str) or not self.operation.strip():
            raise ValueError("operation must be a non-empty string.")
        if self.resource is not None and not isinstance(self.resource, str):
            raise TypeError("resource must be a string or None.")
        if not isinstance(self.origin, ActionOrigin):
            raise TypeError("origin must be an ActionOrigin.")
        if not isinstance(self.correlation_id, str) or not self.correlation_id.strip():
            raise ValueError("correlation_id must be a non-empty string.")
        if not isinstance(self.arguments, Mapping):
            raise TypeError("arguments must be a mapping.")
        try:
            # Canonical JSON both rejects non-serializable payloads and severs
            # references to caller-owned mutable containers.
            normalized = json.loads(
                json.dumps(
                    dict(self.arguments),
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("Action arguments must be finite JSON data.") from exc
        object.__setattr__(self, "arguments", _freeze_json(normalized))

    @property
    def fingerprint(self) -> str:
        payload = {
            "principal_id": self.principal_id,
            "action_type": self.action_type.value,
            "operation": self.operation,
            "resource": self.resource,
            "origin": self.origin.value,
            "arguments": _thaw_json(self.arguments),
        }
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class ActionRule:
    """Trusted exact-match rule for an action type and operation.

    Command/process rules use stable operations and canonical executable paths
    as resources. Older basename or working-directory resource rules fail
    closed until migrated.
    """

    action_type: ActionType
    operation: str
    risk: ActionRisk = ActionRisk.HIGH
    resource: str | None = None
    argument_schema: Mapping[str, Any] | None = None
    permission: Permission = Permission.EXECUTE
    resource_prefix: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.action_type, ActionType):
            raise TypeError("action_type must be an ActionType.")
        if not isinstance(self.operation, str) or not self.operation.strip():
            raise ValueError("operation must be a non-empty string.")
        if not isinstance(self.risk, ActionRisk):
            raise TypeError("risk must be an ActionRisk.")
        if self.resource is not None and not isinstance(self.resource, str):
            raise TypeError("resource must be a string or None.")
        if self.resource_prefix is not None and (
            not isinstance(self.resource_prefix, str) or not self.resource_prefix
        ):
            raise TypeError("resource_prefix must be a non-empty string or None.")
        if self.resource is not None and self.resource_prefix is not None:
            raise ValueError("resource and resource_prefix are mutually exclusive.")
        if not isinstance(self.permission, Permission):
            raise TypeError("permission must be a Permission.")
        if self.argument_schema is not None:
            if not isinstance(self.argument_schema, Mapping):
                raise TypeError("argument_schema must be a mapping or None.")
            Draft202012Validator.check_schema(dict(self.argument_schema))
            object.__setattr__(
                self,
                "argument_schema",
                _freeze_json(dict(self.argument_schema)),
            )

    @property
    def fingerprint(self) -> str:
        """Stable identity for this immutable policy rule."""
        payload = {
            "action_type": self.action_type.value,
            "operation": self.operation,
            "risk": self.risk.value,
            "resource": self.resource,
            "resource_prefix": self.resource_prefix,
            "permission": self.permission.value,
            "argument_schema": (
                _thaw_json(self.argument_schema)
                if self.argument_schema is not None
                else None
            ),
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class _ReceiptRecord:
    identity: SecurityIdentity
    principal_id: str
    action_fingerprint: str
    action_type: ActionType
    operation: str
    resource: str | None
    origin: ActionOrigin
    correlation_id: str
    rule_fingerprint: str
    expires_at: float
    nonce: bytes


@dataclass(frozen=True, slots=True)
class ActionApproval:
    """Opaque reference to approval held by a trusted approval provider."""

    approval_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.approval_id, str) or not self.approval_id.strip():
            raise ValueError("approval_id must be a non-empty string.")


class ApprovalVerifier(Protocol):
    """Trusted approval provider; implementations must consume once."""

    def request(
        self,
        identity: SecurityIdentity,
        action: ProposedAction,
        *,
        rule_fingerprint: str,
        risk: ActionRisk,
        ttl_seconds: float,
        display_arguments: Mapping[str, Any],
    ) -> ActionApproval:
        """Create a pending request for a fully authorized proposal."""

    def consume(
        self,
        approval: ActionApproval,
        *,
        principal_id: str,
        action_fingerprint: str,
        rule_fingerprint: str,
    ) -> bool:
        """Consume an approval only for the exact principal and action."""


@dataclass(frozen=True, slots=True)
class ActionPolicyPreview:
    """Read-only policy simulation; it never admits or executes an action."""

    matched: bool
    permission_granted: bool
    approval_required: bool
    executable_without_approval: bool
    reason: str | None = None
    rule_fingerprint: str | None = None
    risk: ActionRisk | None = None


@dataclass(frozen=True, slots=True)
class ActionAuditEvent:
    """Minimal audit record that deliberately excludes arguments and output."""

    timestamp: datetime
    principal_id: str
    action_type: str
    operation: str
    resource: str | None
    action_fingerprint: str
    phase: str
    allowed: bool
    detail: str | None = None
    correlation_id: str = ""
    actor_id: str | None = None
    approval_reference: str | None = None
    rule_fingerprint: str | None = None


class ActionAuditRecorder(Protocol):
    """Audit sink required for an action decision to proceed."""

    def record(self, event: ActionAuditEvent) -> None:
        """Persist or otherwise record one policy event."""


class InMemoryActionAuditRecorder:
    """Thread-safe recorder for tests and explicitly lightweight runtimes."""

    def __init__(self) -> None:
        self._events: list[ActionAuditEvent] = []
        self._lock = RLock()

    @property
    def events(self) -> tuple[ActionAuditEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def record(self, event: ActionAuditEvent) -> None:
        if not isinstance(event, ActionAuditEvent):
            raise TypeError("event must be an ActionAuditEvent.")
        with self._lock:
            self._events.append(event)


class ActionPolicy:
    """Deny-by-default action authorization using Sentinel Security."""

    def __init__(
        self,
        security: SecurityManager,
        rules: tuple[ActionRule, ...],
        *,
        audit_recorder: ActionAuditRecorder,
        approval_verifier: ApprovalVerifier | None = None,
        receipt_ttl_seconds: float = 30.0,
    ) -> None:
        if not isinstance(security, SecurityManager):
            raise TypeError("security must be a SecurityManager.")
        if not isinstance(rules, tuple) or not all(
            isinstance(rule, ActionRule) for rule in rules
        ):
            raise TypeError("rules must be a tuple of ActionRule values.")
        if not callable(getattr(audit_recorder, "record", None)):
            raise TypeError("audit_recorder must provide record().")
        if approval_verifier is not None and not callable(
            getattr(approval_verifier, "consume", None)
        ):
            raise TypeError("approval_verifier must provide consume().")
        if (
            isinstance(receipt_ttl_seconds, bool)
            or not isinstance(receipt_ttl_seconds, (int, float))
            or not math.isfinite(receipt_ttl_seconds)
            or receipt_ttl_seconds <= 0
        ):
            raise ValueError("receipt_ttl_seconds must be finite and positive.")
        keys = [
            (rule.action_type, rule.operation, rule.resource, rule.resource_prefix)
            for rule in rules
        ]
        if len(keys) != len(set(keys)):
            raise ValueError("Action rules must have unique match keys.")
        self._security = security
        self._rules = rules
        self._audit = audit_recorder
        self._approval_verifier = approval_verifier
        self._receipt_ttl_seconds = float(receipt_ttl_seconds)
        self._clock = time.monotonic
        self._receipts: dict[int, tuple[ExecutionAdmissionReceipt, _ReceiptRecord]] = {}
        self._receipt_lock = RLock()

    @property
    def security(self) -> SecurityManager:
        """Return the Sentinel Security authority used by this policy."""
        return self._security

    @property
    def audit_recorder(self) -> ActionAuditRecorder:
        """Return the recorder used for required policy decisions."""
        return self._audit

    @property
    def approval_verifier(self) -> ApprovalVerifier | None:
        """Return the configured trusted approval provider, if present."""
        return self._approval_verifier

    @property
    def rules(self) -> tuple[ActionRule, ...]:
        """Return the immutable policy rule set."""
        return self._rules

    def request_approval(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
        *,
        ttl_seconds: float = 300,
    ) -> ActionApproval:
        """Request one approval for an exact high-risk normalized action."""
        if not isinstance(identity, SecurityIdentity):
            raise ActionPolicyError("An authenticated identity is required.")
        if not isinstance(action, ProposedAction):
            raise ActionPolicyError("Invalid action proposal.")
        if action.principal_id != identity.id:
            raise ActionPolicyError(
                "Action principal does not match the authenticated identity."
            )
        if action.origin is ActionOrigin.MODEL and action.action_type in {
            ActionType.COMMAND,
            ActionType.PROCESS,
            ActionType.TASK,
            ActionType.WORKER,
            ActionType.PLUGIN,
            ActionType.DEVICE,
            ActionType.WORKFLOW,
            ActionType.SCHEDULE,
            ActionType.PROVIDER,
        }:
            raise ActionPolicyError("Model-proposed host execution is not permitted.")
        rule = self._matching_rule(action)
        if rule is None:
            raise ActionPolicyError("No matching action rule is configured.")
        if rule.risk not in {ActionRisk.HIGH, ActionRisk.CRITICAL}:
            raise ActionPolicyError("Approval is only available for high-risk actions.")
        if rule.argument_schema is not None:
            try:
                Draft202012Validator(_thaw_json(rule.argument_schema)).validate(
                    _thaw_json(action.arguments)
                )
            except ValidationError as exc:
                raise ActionPolicyError(
                    "Action arguments do not match the policy schema."
                ) from exc
        if not self._security.authorize(identity, rule.permission):
            raise ActionPolicyError("Identity lacks the required permission.")

        requester = getattr(self._approval_verifier, "request", None)
        if not callable(requester):
            raise ActionPolicyError("Trusted approval service is unavailable.")
        try:
            schema = (
                _thaw_json(rule.argument_schema)
                if rule.argument_schema is not None
                else {}
            )
            properties = schema.get("properties", {})
            visible_fields = schema.get("x-approval-display", [])
            if (
                not isinstance(properties, dict)
                or not isinstance(visible_fields, list)
                or any(
                    not isinstance(key, str) or key not in properties
                    for key in visible_fields
                )
            ):
                raise ActionPolicyError(
                    "Approval display fields are invalid in the policy schema."
                )
            display_arguments: dict[str, Any] = {}
            for key, value in action.arguments.items():
                if key not in visible_fields or isinstance(value, (dict, list)):
                    display_arguments[key] = "[REDACTED]"
                else:
                    display_arguments[key] = value
            approval = requester(
                identity,
                action,
                rule_fingerprint=rule.fingerprint,
                risk=rule.risk,
                ttl_seconds=ttl_seconds,
                display_arguments=display_arguments,
            )
        except Exception as exc:
            raise ActionPolicyError("Approval request could not be recorded.") from exc
        if not isinstance(approval, ActionApproval):
            raise ActionPolicyError("Approval service returned an invalid reference.")
        return approval

    def preview(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
    ) -> ActionPolicyPreview:
        """Simulate an action decision without consuming approval or writing audit.

        This method is suitable for a Policy Simulator UI. A positive preview is
        informational only: execution must still use normal authorization,
        one-use admission receipts, and execution-start auditing.
        """
        if not isinstance(action, ProposedAction):
            return ActionPolicyPreview(
                False, False, False, False, "Invalid action proposal."
            )
        if not isinstance(identity, SecurityIdentity):
            return ActionPolicyPreview(
                False, False, False, False, "An authenticated identity is required."
            )
        if action.principal_id != identity.id:
            return ActionPolicyPreview(
                False, False, False, False,
                "Action principal does not match the authenticated identity.",
            )
        if (
            action.origin is ActionOrigin.MODEL
            and action.action_type in {
                ActionType.COMMAND,
                ActionType.PROCESS,
                ActionType.TASK,
                ActionType.WORKER,
                ActionType.PLUGIN,
                ActionType.DEVICE,
                ActionType.WORKFLOW,
                ActionType.SCHEDULE,
                ActionType.PROVIDER,
            }
        ):
            return ActionPolicyPreview(
                False, False, False, False,
                "Model-proposed host execution is not permitted.",
            )
        rule = self._matching_rule(action)
        if rule is None:
            return ActionPolicyPreview(
                False, False, False, False, "No matching action rule is configured."
            )
        if rule.argument_schema is not None:
            try:
                Draft202012Validator(
                    _thaw_json(rule.argument_schema)
                ).validate(_thaw_json(action.arguments))
            except ValidationError:
                return ActionPolicyPreview(
                    True, False, False, False,
                    "Action arguments do not match the policy schema.",
                    rule.fingerprint,
                    rule.risk,
                )
        permission_granted = self._security.authorize(identity, rule.permission)
        if not permission_granted:
            return ActionPolicyPreview(
                True, False, False, False,
                "Identity lacks the required permission.",
                rule.fingerprint,
                rule.risk,
            )
        approval_required = rule.risk in {ActionRisk.HIGH, ActionRisk.CRITICAL}
        return ActionPolicyPreview(
            True,
            True,
            approval_required,
            not approval_required,
            "Explicit action approval is required." if approval_required else None,
            rule.fingerprint,
            rule.risk,
        )

    def authorize(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
        *,
        approval: ActionApproval | None = None,
    ) -> ActionRule:
        """Authorize and audit one exact action before its side effect."""
        return self._authorize_action(
            identity,
            action,
            approval=approval,
            phase="authorized",
            check_approval=True,
        )

    def authorize_queued_intent(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
    ) -> ActionRule:
        """Validate and audit a pending intent without consuming approval.

        This admits work to the queue only. Execution still requires a fresh
        receipt and permission check at worker start.
        """
        return self._authorize_action(
            identity,
            action,
            approval=None,
            phase="queued",
            check_approval=False,
        )

    def _authorize_action(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
        *,
        approval: ActionApproval | None,
        phase: str,
        check_approval: bool,
    ) -> ActionRule:
        reason = "Action denied by policy."
        rule: ActionRule | None = None
        allowed = False
        model_host_action = (
            isinstance(action, ProposedAction)
            and action.origin is ActionOrigin.MODEL
            and action.action_type
            in {
                ActionType.COMMAND,
                ActionType.PROCESS,
                ActionType.TASK,
                ActionType.WORKER,
                ActionType.PLUGIN,
                ActionType.DEVICE,
                ActionType.WORKFLOW,
                ActionType.SCHEDULE,
                ActionType.PROVIDER,
            }
        )
        if model_host_action:
            reason = "Model-proposed host execution is not permitted."
        elif not isinstance(identity, SecurityIdentity):
            reason = "An authenticated identity is required."
        elif isinstance(action, ProposedAction):
            if action.principal_id != identity.id:
                reason = "Action principal does not match the authenticated identity."
            else:
                rule = self._matching_rule(action)
                if rule is None:
                    reason = "No matching action rule is configured."
                else:
                    try:
                        if rule.argument_schema is not None:
                            Draft202012Validator(
                                _thaw_json(rule.argument_schema)
                            ).validate(_thaw_json(action.arguments))
                    except ValidationError:
                        reason = "Action arguments do not match the policy schema."
                    else:
                        if not self._security.authorize(identity, rule.permission):
                            reason = "Identity lacks the required permission."
                        elif check_approval and rule.risk in {
                            ActionRisk.HIGH,
                            ActionRisk.CRITICAL,
                        }:
                            try:
                                allowed = (
                                    approval is not None
                                    and self._approval_verifier is not None
                                    and self._approval_verifier.consume(
                                        approval,
                                        principal_id=identity.id,
                                        action_fingerprint=action.fingerprint,
                                        rule_fingerprint=rule.fingerprint,
                                    )
                                )
                            except Exception:
                                allowed = False
                            if not allowed:
                                reason = "Explicit action approval is required."
                        else:
                            allowed = True
        else:
            reason = "Invalid action proposal."
        try:
            self._audit.record(
                ActionAuditEvent(
                    timestamp=datetime.now(UTC),
                    principal_id=(
                        identity.id
                        if isinstance(identity, SecurityIdentity)
                        else "anonymous"
                    ),
                    action_type=(
                        action.action_type.value
                        if isinstance(action, ProposedAction)
                        else "invalid"
                    ),
                    operation=(
                        action.operation
                        if isinstance(action, ProposedAction)
                        else "invalid"
                    ),
                    resource=(
                        action.resource if isinstance(action, ProposedAction) else None
                    ),
                    action_fingerprint=(
                        action.fingerprint
                        if isinstance(action, ProposedAction)
                        else "invalid"
                    ),
                    phase=phase if allowed else "denied",
                    allowed=allowed,
                    detail=None if allowed else reason,
                    correlation_id=(
                        action.correlation_id
                        if isinstance(action, ProposedAction)
                        else ""
                    ),
                    actor_id=(
                        identity.id if isinstance(identity, SecurityIdentity) else None
                    ),
                    approval_reference=(
                        approval.approval_id
                        if isinstance(approval, ActionApproval)
                        else None
                    ),
                    rule_fingerprint=(rule.fingerprint if rule is not None else None),
                )
            )
        except Exception as exc:
            raise ActionPolicyError("Action audit recording failed.") from exc
        if not allowed or rule is None:
            raise ActionPolicyError(reason)
        return rule

    def authorize_and_admit(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
        admission: Callable[[], _ResultT],
        *,
        approval: ActionApproval | None = None,
    ) -> _ResultT:
        """Authorize, then admit work while permission state is locked."""
        rule = self.authorize(identity, action, approval=approval)
        if identity is None:
            raise ActionPolicyError("An authenticated identity is required.")
        admission_started = False

        def mark_admitted() -> _ResultT:
            nonlocal admission_started
            admission_started = True
            return admission()

        try:
            return self._security.authorize_and_admit(
                identity,
                rule.permission,
                mark_admitted,
            )
        except PermissionError as exc:
            if admission_started:
                raise
            self.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="authorization_revoked_before_admission",
            )
            raise ActionPolicyError(
                "Identity is not authorized to admit this action."
            ) from exc

    def authorize_and_issue_receipt(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
        *,
        approval: ActionApproval | None = None,
        validate: Callable[[], None] | None = None,
    ) -> ExecutionAdmissionReceipt:
        """Authorize an invocation and issue a short-lived one-use receipt."""
        if not isinstance(action, ProposedAction) or action.action_type not in {
            ActionType.COMMAND,
            ActionType.PROCESS,
            ActionType.TASK,
            ActionType.CAPABILITY,
            ActionType.WORKER,
            ActionType.PLUGIN,
            ActionType.DEVICE,
            ActionType.WORKFLOW,
            ActionType.SCHEDULE,
            ActionType.PROVIDER,
        }:
            raise ActionPolicyError(
                "Admission receipts are limited to supported execution actions."
            )
        rule = self.authorize(identity, action, approval=approval)
        if identity is None:
            raise ActionPolicyError("An authenticated identity is required.")
        if validate is not None:
            validate()

        def issue() -> ExecutionAdmissionReceipt:
            receipt = object.__new__(ExecutionAdmissionReceipt)
            nonce = secrets.token_bytes(32)
            object.__setattr__(receipt, "_token", nonce)
            record = _ReceiptRecord(
                identity=identity,
                principal_id=identity.id,
                action_fingerprint=action.fingerprint,
                action_type=action.action_type,
                operation=action.operation,
                resource=action.resource,
                origin=action.origin,
                correlation_id=action.correlation_id,
                rule_fingerprint=rule.fingerprint,
                expires_at=self._clock() + self._receipt_ttl_seconds,
                nonce=nonce,
            )
            with self._receipt_lock:
                now = self._clock()
                self._receipts = {
                    receipt_id: entry
                    for receipt_id, entry in self._receipts.items()
                    if entry[1].expires_at > now
                }
                if len(self._receipts) >= _MAX_PENDING_RECEIPTS:
                    raise ActionPolicyError(
                        "Too many execution admission receipts are pending."
                    )
                self._receipts[id(receipt)] = (receipt, record)
            return receipt

        try:
            return self._security.authorize_and_admit(identity, rule.permission, issue)
        except PermissionError as exc:
            self.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="authorization_revoked_before_admission",
            )
            raise ActionPolicyError(
                "Identity is not authorized to admit this action."
            ) from exc

    def consume_receipt(
        self,
        receipt: ExecutionAdmissionReceipt,
        identity: SecurityIdentity | None,
        action: ProposedAction,
        *,
        on_admitted: Callable[[], bool] | None = None,
    ) -> bool:
        """Consume once, audit outside locks, then recheck permission and commit.

        The admission callback is deliberately limited to the caller's atomic
        state transition. SecurityManager holds its permission lock only while
        that callback runs; configured audit recorders are always called before
        acquiring that lock.
        """
        if not isinstance(identity, SecurityIdentity):
            self._burn_receipt(receipt)
            raise ActionPolicyError("An authenticated identity is required.")
        rule = self._matching_rule(action)
        if rule is None:
            self._burn_receipt(receipt)
            if isinstance(action, ProposedAction):
                self._record_receipt_event(identity, action, False, "no_matching_rule")
            raise ActionPolicyError("No matching action rule is configured.")
        with self._receipt_lock:
            stored = self._receipts.pop(id(receipt), None)
        if stored is None or stored[0] is not receipt:
            self._record_receipt_event(identity, action, False, "invalid_receipt")
            raise ActionPolicyError("Execution admission receipt is invalid.")
        record = stored[1]
        valid = (
            record.identity is identity
            and record.principal_id == identity.id
            and record.action_fingerprint == action.fingerprint
            and record.action_type is action.action_type
            and record.operation == action.operation
            and record.resource == action.resource
            and record.origin is action.origin
            and record.correlation_id == action.correlation_id
            and record.rule_fingerprint == rule.fingerprint
            and record.expires_at > self._clock()
            and hmac.compare_digest(
                record.nonce,
                getattr(receipt, "_token", b""),
            )
        )
        if not valid:
            self._record_receipt_event(
                identity, action, False, "receipt_binding_invalid"
            )
            raise ActionPolicyError(
                "Execution admission receipt is invalid or expired."
            )

        try:
            # Fail closed before admission: this user-supplied recorder runs
            # with neither the receipt lock nor SecurityManager's lock held.
            self._record_receipt_event(
                identity, action, True, None, phase="admission_authorized"
            )
        except ActionPolicyError:
            raise

        def commit() -> bool:
            return True if on_admitted is None else on_admitted()

        try:
            return self._security.authorize_and_admit(identity, rule.permission, commit)
        except PermissionError as exc:
            self.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="authorization_revoked_before_admission",
            )
            raise ActionPolicyError(
                "Identity is not authorized to admit this action."
            ) from exc

    def _burn_receipt(self, receipt: ExecutionAdmissionReceipt) -> None:
        with self._receipt_lock:
            self._receipts.pop(id(receipt), None)

    def _matching_rule(self, action: ProposedAction) -> ActionRule | None:
        if not isinstance(action, ProposedAction):
            return None
        return next(
            (
                rule
                for rule in self._rules
                if rule.action_type is action.action_type
                and rule.operation == action.operation
                and (
                    rule.resource == action.resource
                    or (
                        rule.resource_prefix is not None
                        and action.resource is not None
                        and action.resource.startswith(rule.resource_prefix)
                    )
                )
            ),
            None,
        )

    def _record_receipt_event(
        self,
        identity: SecurityIdentity,
        action: ProposedAction,
        allowed: bool,
        detail: str | None,
        *,
        phase: str = "admitted",
    ) -> None:
        try:
            self._audit.record(
                ActionAuditEvent(
                    timestamp=datetime.now(UTC),
                    principal_id=identity.id,
                    action_type=action.action_type.value,
                    operation=action.operation,
                    resource=action.resource,
                    action_fingerprint=action.fingerprint,
                    phase=phase if allowed else "denied",
                    allowed=allowed,
                    detail=detail,
                    correlation_id=action.correlation_id,
                )
            )
        except Exception as exc:
            raise ActionPolicyError("Action audit recording failed.") from exc

    def record_outcome(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
        *,
        succeeded: bool,
        detail: str | None = None,
        approval: ActionApproval | None = None,
    ) -> None:
        """Record a result without recording command output or arguments."""
        safe_details = {
            "completed",
            "task_failed",
            "capability_failed",
            "launch_error",
            "execution_failed",
            "timeout",
            "terminated",
            "cancelled",
            "expired",
            "submission_failed",
            "authorization_revoked_before_admission",
        }
        if detail not in safe_details and not (
            detail is not None and re.fullmatch(r"exit_code:-?\d+", detail)
        ):
            detail = None
        try:
            phase = (
                detail
                if detail in {"cancelled", "expired"}
                else "completed"
                if succeeded
                else "failed"
            )
            rule = self._matching_rule(action)
            self._audit.record(
                ActionAuditEvent(
                    timestamp=datetime.now(UTC),
                    principal_id=(
                        identity.id
                        if isinstance(identity, SecurityIdentity)
                        else "anonymous"
                    ),
                    action_type=action.action_type.value,
                    operation=action.operation,
                    resource=action.resource,
                    action_fingerprint=action.fingerprint,
                    phase=phase,
                    allowed=True,
                    detail=detail,
                    correlation_id=action.correlation_id,
                    actor_id=(
                        identity.id if isinstance(identity, SecurityIdentity) else None
                    ),
                    approval_reference=(
                        approval.approval_id if approval is not None else None
                    ),
                    rule_fingerprint=(None if rule is None else rule.fingerprint),
                )
            )
        except Exception as exc:
            raise ActionPolicyError(
                "Action outcome audit recording failed; the side effect may "
                "have occurred."
            ) from exc

    def record_execution_started(
        self,
        identity: SecurityIdentity | None,
        action: ProposedAction,
        *,
        approval: ActionApproval | None = None,
    ) -> None:
        """Persist the execution boundary before invoking a side effect."""
        if (
            not isinstance(identity, SecurityIdentity)
            or not isinstance(action, ProposedAction)
            or identity.id != action.principal_id
        ):
            raise ActionPolicyError("Invalid execution identity or action.")
        rule = self._matching_rule(action)
        if rule is None:
            raise ActionPolicyError("No matching action rule is configured.")
        try:
            self._audit.record(
                ActionAuditEvent(
                    timestamp=datetime.now(UTC),
                    principal_id=identity.id,
                    action_type=action.action_type.value,
                    operation=action.operation,
                    resource=action.resource,
                    action_fingerprint=action.fingerprint,
                    phase="execution_started",
                    allowed=True,
                    correlation_id=action.correlation_id,
                    actor_id=identity.id,
                    approval_reference=(
                        approval.approval_id if approval is not None else None
                    ),
                    rule_fingerprint=rule.fingerprint,
                )
            )
        except Exception as exc:
            raise ActionPolicyError("Execution start audit recording failed.") from exc
