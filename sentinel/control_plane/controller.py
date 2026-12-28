"""
Kernel controller for the Sentinel Kernel Control Plane.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sentinel.control_plane.audit import (
    ControlAuditEvent,
    ControlAuditRecorder,
)
from sentinel.control_plane.authorizer import ControlAuthorizer
from sentinel.control_plane.callers import ControlCallerType
from sentinel.control_plane.commands import KernelCommand
from sentinel.control_plane.context import ControlContext
from sentinel.control_plane.interfaces import ControlAuthorizerProtocol
from sentinel.control_plane.policy import ControlPolicy
from sentinel.control_plane.request import ControlRequest
from sentinel.control_plane.result import ControlResult
from sentinel.control_plane.target import KernelControlTarget
from sentinel.control_plane.validator import ControlRequestValidator
from sentinel.kernel.exceptions import ServiceNotFoundError
from sentinel.security.approval import ApprovalRequest, SQLiteApprovalService
from sentinel.security.service import SecurityService

_SENSITIVE_AUDIT_KEYS = {
    "password",
    "passwd",
    "secret",
    "token",
    "access_token",
    "refresh_token",
    "authorization",
    "credential",
    "credentials",
    "private_key",
    "client_secret",
    "api_key",
    "encryption_key",
    "signing_key",
}


def _safe_audit_error(
    command: KernelCommand,
    error: str | None,
) -> str | None:
    """Return a safe, bounded error description for audit records."""
    if error is None:
        return None

    # Preserve known controller-generated messages that contain no
    # arbitrary exception details or credential values.
    if error == "Permission denied: 'control' permission required.":
        return error

    if error == "Control Plane is in read-only mode; command is disabled.":
        return error

    if error == "Service value must be a string.":
        return error

    return f"Command '{command.value}' failed."


def _sanitize_audit_value(value: Any) -> Any:
    """Redact sensitive fields in audit data without changing the request."""
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}

        for key, item in value.items():
            raw_key = str(key).replace("-", "_").replace(".", "_")
            normalized_key = "".join(
                "_" + char.lower()
                if char.isupper()
                and index > 0
                and (raw_key[index - 1].islower() or raw_key[index - 1].isdigit())
                else char.lower()
                for index, char in enumerate(raw_key)
            )
            key_parts = normalized_key.split("_")

            sensitive = normalized_key in _SENSITIVE_AUDIT_KEYS or any(
                part in _SENSITIVE_AUDIT_KEYS for part in key_parts
            )

            if sensitive:
                sanitized[key] = "[REDACTED]"
            else:
                sanitized[key] = _sanitize_audit_value(item)

        return sanitized

    if isinstance(value, (list, tuple)):
        return [_sanitize_audit_value(item) for item in value]

    return value


def _approval_payload(request: ApprovalRequest) -> dict[str, Any]:
    """Serialize only non-secret approval metadata for the control client."""
    return {
        "approval_id": request.approval_id,
        "principal_id": request.principal_id,
        "action_type": request.action_type.value,
        "operation": request.operation,
        "resource": request.resource,
        "arguments": dict(request.display_arguments),
        "origin": request.origin.value,
        "action_fingerprint": request.action_fingerprint,
        "rule_fingerprint": request.rule_fingerprint,
        "risk": request.risk.value,
        "status": request.status.value,
        "created_at": request.created_at.isoformat(),
        "expires_at": request.expires_at.isoformat(),
        "approver_id": request.approver_id,
        "decided_at": (
            None if request.decided_at is None else request.decided_at.isoformat()
        ),
    }


class KernelController:
    """
    Execute and authorize Kernel Control Plane requests.

    Responsibilities:

    1. Build ControlRequest objects.
    2. Validate requests.
    3. Authorize commands.
    4. Dispatch commands to the Kernel control target.
    5. Convert execution failures into ControlResult objects.
    6. Record audit events.

    The controller does not own Kernel lifecycle or service lifecycle.
    """

    __slots__ = (
        "_target",
        "_authorizer",
        "_context",
        "_audit_recorder",
        "_use_caller_policy",
        "_security_service",
        "_approval_service",
        "_read_only",
    )

    def __init__(
        self,
        target: KernelControlTarget,
        authorizer: ControlAuthorizerProtocol,
        context: ControlContext,
        audit_recorder: ControlAuditRecorder | None = None,
        use_caller_policy: bool = True,
        security_service: SecurityService | None = None,
        approval_service: SQLiteApprovalService | None = None,
        read_only: bool = False,
    ) -> None:
        if not isinstance(read_only, bool):
            raise TypeError("read_only must be a Boolean.")
        self._target = target
        self._authorizer = authorizer
        self._context = context
        self._audit_recorder = audit_recorder
        self._use_caller_policy = use_caller_policy
        self._security_service = security_service
        self._approval_service = approval_service
        self._read_only = read_only

    @property
    def target(self) -> KernelControlTarget:
        """Return the control target."""
        return self._target

    @property
    def authorizer(self) -> ControlAuthorizerProtocol:
        """Return the configured authorizer."""
        return self._authorizer

    @property
    def context(self) -> ControlContext:
        """Return the controller's default context."""
        return self._context

    @property
    def audit_recorder(self) -> ControlAuditRecorder | None:
        """Return the configured audit recorder."""
        return self._audit_recorder

    @property
    def use_caller_policy(self) -> bool:
        """Return whether caller-type policy resolution is enabled."""
        return self._use_caller_policy

    def execute(
        self,
        command: KernelCommand,
        data: Mapping[str, Any] | None = None,
    ) -> ControlResult:
        """
        Execute a command using the controller's default context.
        """
        request = ControlRequest(
            command=command,
            context=self._context,
            data={} if data is None else data,
        )

        return self.execute_request(request)

    def execute_request(
        self,
        request: ControlRequest,
    ) -> ControlResult:
        """
        Validate, authorize, execute, and audit a structured request.
        """
        try:
            ControlRequestValidator.validate(
                request.command,
                request.data,
            )

            self._authorize(request)

            return self._execute_and_audit(request)

        except PermissionError as exc:
            result = ControlResult(
                success=False,
                command=request.command.value,
                error=str(exc),
            )

            return self._audit_result(request, result)

        except (TypeError, ValueError) as exc:
            result = ControlResult(
                success=False,
                command=request.command.value,
                error=str(exc),
            )

            return self._audit_result(request, result)

        except Exception as exc:
            result = ControlResult(
                success=False,
                command=request.command.value,
                error=str(exc),
            )
        return self._audit_result(request, result)

    def execute_unauthenticated_read_only_request(
        self,
        request: ControlRequest,
    ) -> ControlResult:
        """Execute only explicitly permitted anonymous read-only commands."""
        readonly_context = ControlContext(
            caller_id="unauthenticated-read-only",
            caller_type=ControlCallerType.API,
            metadata=request.context.metadata,
            request_id=request.context.request_id,
        )
        readonly_request = ControlRequest(
            command=request.command,
            context=readonly_context,
            data=request.data,
        )

        if not ControlPolicy.is_unauthenticated_read_only(
            readonly_request.command
        ):
            result = ControlResult(
                success=False,
                command=readonly_request.command.value,
                error="Authentication is required for this operation.",
            )
            return self._audit_result(readonly_request, result)

        try:
            ControlRequestValidator.validate(
                readonly_request.command,
                readonly_request.data,
            )
            return self._execute_and_audit(readonly_request)

        except PermissionError as exc:
            result = ControlResult(
                success=False,
                command=readonly_request.command.value,
                error=str(exc),
            )
        except (TypeError, ValueError) as exc:
            result = ControlResult(
                success=False,
                command=readonly_request.command.value,
                error=str(exc),
            )
        except Exception as exc:
            result = ControlResult(
                success=False,
                command=readonly_request.command.value,
                error=str(exc),
            )

        return self._audit_result(readonly_request, result)

    def _authorize(
        self,
        request: ControlRequest,
    ) -> None:
        """
        Authorize the requested command.

        The required Control Plane permission is determined by
        ControlPolicy. The appropriate authorizer is then resolved
        for the request.
        """
        if self._read_only and not ControlPolicy.is_read_only_command(
            request.command
        ):
            raise PermissionError(
                "Control Plane is in read-only mode; command is disabled."
            )

        permission = ControlPolicy.required_permission(
            request.command,
        )

        authorizer = self._authorizer_for_request(request)

        authorizer.require(
            request.context,
            permission,
        )

    def _authorizer_for_request(
        self,
        request: ControlRequest,
    ) -> ControlAuthorizerProtocol:
        """
        Resolve the authorizer for a request.

        When caller-policy resolution is enabled, known Sentinel
        caller types use their caller-specific permissions.

        When caller-policy resolution is disabled, the configured
        authorizer is always used directly.

        The latter mode allows external authorization backends such
        as SecurityControlAuthorizer to remain authoritative.
        """
        if not self._use_caller_policy:
            return self._authorizer

        if request.context is self._context:
            return self._authorizer

        if isinstance(request.context.caller_type, ControlCallerType):
            return ControlAuthorizer.from_context(
                request.context,
            )

        return ControlAuthorizer(permissions=())

    def _execute_and_audit(
        self,
        request: ControlRequest,
    ) -> ControlResult:
        """
        Execute a validated and authorized request and audit the result.
        """
        preserve_error = False

        try:
            result = self._dispatch(
                request.command,
                request.data,
                request.context,
            )

        except PermissionError as exc:
            result = ControlResult(
                success=False,
                command=request.command.value,
                error=str(exc),
            )

        except ServiceNotFoundError as exc:
            preserve_error = True
            result = ControlResult(
                success=False,
                command=request.command.value,
                error=str(exc),
            )

        except (TypeError, ValueError) as exc:
            safe_validation_errors = {
                "Command requires a non-empty 'service' value.",
                "Service value must be a string.",
            }
            error = (
                str(exc)
                if str(exc) in safe_validation_errors
                else f"Command '{request.command.value}' failed."
            )
            result = ControlResult(
                success=False,
                command=request.command.value,
                error=error,
            )

        except Exception as exc:
            result = ControlResult(
                success=False,
                command=request.command.value,
                error=str(exc),
            )
        return self._audit_result(request, result, preserve_error=preserve_error)

    def _dispatch(
        self,
        command: KernelCommand,
        data: Mapping[str, Any],
        context: ControlContext,
    ) -> ControlResult:
        """
        Dispatch a validated and authorized command.
        """
        if command is KernelCommand.SYSTEM_STATUS:
            return self._system_status()

        if command is KernelCommand.SYSTEM_HEALTH:
            return self._system_health()

        if command is KernelCommand.SERVICE_LIST:
            return self._service_list()

        if command is KernelCommand.SERVICE_STATUS:
            return self._service_status(data)

        if command is KernelCommand.SERVICE_START:
            return self._service_start(data)

        if command is KernelCommand.SERVICE_STOP:
            return self._service_stop(data)

        if command is KernelCommand.SERVICE_RESTART:
            return self._service_restart(data)

        if command is KernelCommand.SESSION_CREATE:
            if self._security_service is None:
                raise PermissionError("Session management is unavailable.")
            identity = context.authenticated_identity
            if identity is None:
                raise PermissionError("An authenticated identity is required.")
            ttl_seconds = data.get("ttl_seconds", 3600)
            if isinstance(ttl_seconds, bool) or not isinstance(
                ttl_seconds,
                (int, float),
            ):
                raise ValueError("ttl_seconds must be a number.")
            session = self._security_service.create_session_for_identity(
                identity,
                ttl_seconds=ttl_seconds,
                correlation_id=context.request_id,
            )
            return ControlResult(
                success=True,
                command=command.value,
                data={
                    "session_id": session.session_id,
                    "session_token": session.token,
                    "expires_at": session.expires_at.isoformat(),
                },
            )

        if command is KernelCommand.SESSION_REVOKE:
            if self._security_service is None:
                raise PermissionError("Session management is unavailable.")
            identity = context.authenticated_identity
            if identity is None or context.session_id is None:
                raise PermissionError(
                    "Only the authenticated session can revoke itself."
                )
            if not self._security_service.revoke_session_for_identity(
                identity,
                context.session_id,
                correlation_id=context.request_id,
            ):
                raise PermissionError("Session is no longer active.")
            return ControlResult(
                success=True,
                command=command.value,
                data={"revoked": True},
            )

        if command is KernelCommand.APPROVAL_LIST:
            if self._approval_service is None:
                raise PermissionError("Approval service is unavailable.")
            identity = context.authenticated_identity
            if identity is None:
                raise PermissionError("An authenticated approver is required.")
            requests = self._approval_service.pending_requests(identity)
            return ControlResult(
                success=True,
                command=command.value,
                data={"requests": [_approval_payload(item) for item in requests]},
            )

        if command is KernelCommand.APPROVAL_GET:
            if self._approval_service is None:
                raise PermissionError("Approval service is unavailable.")
            identity = context.authenticated_identity
            approval_id = data.get("approval_id")
            if identity is None or not isinstance(approval_id, str):
                raise PermissionError(
                    "An authenticated identity and request ID are required."
                )
            request = self._approval_service.get_request(approval_id, identity)
            if request is None:
                raise PermissionError("Approval request is unavailable.")
            return ControlResult(
                success=True,
                command=command.value,
                data=_approval_payload(request),
            )

        if command is KernelCommand.APPROVAL_DECIDE:
            if self._approval_service is None:
                raise PermissionError("Approval service is unavailable.")
            identity = context.authenticated_identity
            approval_id = data.get("approval_id")
            approved = data.get("approved")
            if identity is None or not isinstance(approval_id, str):
                raise PermissionError(
                    "An authenticated approver and request ID are required."
                )
            if not isinstance(approved, bool):
                raise ValueError("approved must be a Boolean.")
            request = self._approval_service.decide(
                approval_id,
                identity,
                approved=approved,
            )
            return ControlResult(
                success=True,
                command=command.value,
                data=_approval_payload(request),
            )

        raise ValueError(f"Unsupported control command: '{command.value}'.")

    def _system_status(self) -> ControlResult:
        """
        Return the current Kernel service status.
        """
        services = self._target.service_names()

        return ControlResult(
            success=True,
            command=KernelCommand.SYSTEM_STATUS.value,
            data={
                "services": services,
                "service_count": len(services),
            },
        )

    def _system_health(self) -> ControlResult:
        """
        Return the current Kernel health information.

        An unhealthy system is still a successfully executed health
        command. The actual health state is represented by
        data["healthy"].
        """
        health = self._target.health()

        return ControlResult(
            success=True,
            command=KernelCommand.SYSTEM_HEALTH.value,
            data=dict(health),
        )

    def _service_list(self) -> ControlResult:
        """
        Return all registered service names.
        """
        services = self._target.service_names()

        return ControlResult(
            success=True,
            command=KernelCommand.SERVICE_LIST.value,
            data={
                "services": services,
            },
        )

    def _service_status(
        self,
        data: Mapping[str, Any],
    ) -> ControlResult:
        """
        Return the state of a specific service.
        """
        service = self._service_name(data)

        state = self._target.service_state(service)

        return ControlResult(
            success=True,
            command=KernelCommand.SERVICE_STATUS.value,
            data={
                "service": service,
                "state": state.value,
            },
        )

    def _service_start(
        self,
        data: Mapping[str, Any],
    ) -> ControlResult:
        """
        Start a specific service.
        """
        service = self._service_name(data)

        self._target.start_service(service)

        return ControlResult(
            success=True,
            command=KernelCommand.SERVICE_START.value,
            data={
                "service": service,
                "state": self._target.service_state(service).value,
            },
        )

    def _service_stop(
        self,
        data: Mapping[str, Any],
    ) -> ControlResult:
        """
        Stop a specific service.
        """
        service = self._service_name(data)

        self._target.stop_service(service)

        return ControlResult(
            success=True,
            command=KernelCommand.SERVICE_STOP.value,
            data={
                "service": service,
                "state": self._target.service_state(service).value,
            },
        )

    def _service_restart(
        self,
        data: Mapping[str, Any],
    ) -> ControlResult:
        """
        Restart a specific service.
        """
        service = self._service_name(data)

        self._target.restart_service(service)

        return ControlResult(
            success=True,
            command=KernelCommand.SERVICE_RESTART.value,
            data={
                "service": service,
                "state": self._target.service_state(service).value,
            },
        )

    @staticmethod
    def _service_name(
        data: Mapping[str, Any],
    ) -> str:
        """
        Extract a validated service name.
        """
        service = data["service"]

        if not isinstance(service, str):
            raise TypeError("Service value must be a string.")

        return service

    def _audit_result(
        self,
        request: ControlRequest,
        result: ControlResult,
        preserve_error: bool = False,
    ) -> ControlResult:
        """Preserve operation errors if audit recording fails."""
        try:
            self._record_audit(request, result)
        except Exception:
            return ControlResult(
                success=result.success,
                command=result.command,
                data=result.data,
                error=result.error,
                audit_error="Audit recording failed.",
            )

        if result.error is None:
            return result

        safe_service_errors = {
            "Command requires a non-empty 'service' value.",
            "Service value must be a string.",
        }

        if result.error in safe_service_errors or preserve_error:
            return result

        return ControlResult(
            success=result.success,
            command=result.command,
            data=result.data,
            error=_safe_audit_error(request.command, result.error),
            audit_error=result.audit_error,
        )

    def _record_audit(
        self,
        request: ControlRequest,
        result: ControlResult,
    ) -> None:
        """
        Record an audit event when an audit recorder is configured.
        """
        if self._audit_recorder is None:
            return

        event = ControlAuditEvent(
            caller_id=request.context.caller_id,
            caller_type=request.context.caller_type,
            command=request.command.value,
            success=result.success,
            data=_sanitize_audit_value(request.data),
            error=_safe_audit_error(request.command, result.error),
        )

        self._audit_recorder.record(event)
