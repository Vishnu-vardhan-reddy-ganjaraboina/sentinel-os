"""
Factory for composing the Sentinel OS system from boot configuration.
"""

from __future__ import annotations

import os
import ssl
from pathlib import Path

from sentinel.application import Application
from sentinel.boot.configuration import BootConfiguration
from sentinel.control_plane.adapter import KernelAdapter
from sentinel.control_plane.audit import SQLiteControlAuditRecorder
from sentinel.control_plane.authorizer import ControlAuthorizer
from sentinel.control_plane.context import ControlContext
from sentinel.control_plane.controller import KernelController
from sentinel.control_plane.endpoint_registry import (
    ControlPlaneEndpointRegistry,
)
from sentinel.control_plane.interfaces import ControlAuthorizerProtocol
from sentinel.control_plane.security_authorizer import SecurityControlAuthorizer
from sentinel.control_plane.service import ControlPlane
from sentinel.control_plane.transport_server import (
    ControlPlaneTransportServer,
)
from sentinel.execution.task_invocation import TaskOperation
from sentinel.infrastructure.configuration import Configuration
from sentinel.infrastructure.data_paths import (
    require_explicit_production_environment,
    resolve_database_path,
)
from sentinel.kernel.bootstrap import Bootstrap
from sentinel.security.action_policy import (
    ActionPolicy,
    ActionRisk,
    ActionRule,
    ActionType,
    ApprovalVerifier,
)
from sentinel.security.approval import SQLiteApprovalService
from sentinel.security.audit import SQLiteActionAuditRecorder
from sentinel.security.constants import Permission
from sentinel.security.production_bootstrap import (
    create_production_action_policy,
    create_production_security_service,
)
from sentinel.security.service import SecurityService
from sentinel.system import System


class SystemFactory:
    """
    Compose the top-level Sentinel System without starting it.

    Composition responsibilities belong here. Lifecycle remains owned by
    Bootstrap, System, and BootManager respectively.
    """

    def __init__(
        self,
        configuration: BootConfiguration | None = None,
        *,
        security_service: SecurityService | None = None,
        action_policy: ActionPolicy | None = None,
        approval_verifier: ApprovalVerifier | None = None,
        task_operations: tuple[TaskOperation, ...] = (),
        max_active_tasks: int = 1024,
    ) -> None:
        if configuration is not None and not isinstance(
            configuration,
            BootConfiguration,
        ):
            raise TypeError("configuration must be a BootConfiguration instance.")

        if security_service is not None and not isinstance(
            security_service,
            SecurityService,
        ):
            raise TypeError("security_service must be a SecurityService instance.")

        if action_policy is not None and not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy instance.")
        if approval_verifier is not None and not callable(
            getattr(approval_verifier, "consume", None)
        ):
            raise TypeError("approval_verifier must provide consume().")
        if not isinstance(task_operations, tuple) or not all(
            isinstance(operation, TaskOperation) for operation in task_operations
        ):
            raise TypeError("task_operations must be a tuple of TaskOperation values.")

        self._configuration = configuration
        self._security_service = security_service
        self._action_policy = action_policy
        self._approval_verifier = approval_verifier
        self._task_operations = task_operations
        self._max_active_tasks = max_active_tasks
        self._bootstrap: Bootstrap | None = None
        self._system: System | None = None

    @property
    def configuration(self) -> BootConfiguration | None:
        """Return the boot configuration."""
        return self._configuration

    @property
    def bootstrap(self) -> Bootstrap:
        """
        Return the composed Bootstrap.

        Raises:
            RuntimeError:
                If composition has not been performed yet.
        """
        if self._bootstrap is None:
            raise RuntimeError("System has not been composed.")

        return self._bootstrap

    @property
    def system(self) -> System:
        """
        Return the composed System.

        Raises:
            RuntimeError:
                If composition has not been performed yet.
        """
        if self._system is None:
            raise RuntimeError("System has not been composed.")

        return self._system

    def create(self) -> System:
        """
        Compose and return a new Sentinel System.

        The system and its Control Plane transport are not started
        by this method.
        """
        if self._system is not None:
            raise RuntimeError("System has already been composed.")

        infrastructure_configuration: Configuration | None = None

        if self._configuration is not None:
            infrastructure_configuration = self._configuration.configuration
            infrastructure_configuration.validate()

        max_active_tasks = self._max_active_tasks
        if (
            infrastructure_configuration is not None
            and infrastructure_configuration.exists(
                "execution.max_active_tasks",
            )
        ):
            configured_capacity = infrastructure_configuration.get(
                "execution.max_active_tasks",
            )
            if (
                isinstance(configured_capacity, bool)
                or not isinstance(configured_capacity, int)
                or configured_capacity < 1
            ):
                raise ValueError(
                    "execution.max_active_tasks must be a positive integer."
                )
            max_active_tasks = configured_capacity

        authentication_enabled = False
        read_only_enabled = False
        if infrastructure_configuration is not None:
            read_only_enabled = infrastructure_configuration.get(
                "control_plane.read_only",
                False,
            )
            if not isinstance(read_only_enabled, bool):
                raise ValueError("control_plane.read_only must be a Boolean.")

            authentication_enabled = infrastructure_configuration.get(
                "control_plane.authentication.enabled",
                False,
            )
            if not isinstance(authentication_enabled, bool):
                raise ValueError(
                    "control_plane.authentication.enabled must be a Boolean."
                )

            if authentication_enabled:
                tls_enabled = infrastructure_configuration.get(
                    "control_plane.tls.enabled",
                    False,
                )
                if not tls_enabled:
                    raise RuntimeError(
                        "Production authentication requires Control Plane TLS."
                    )

        deny_all_enabled = False
        if infrastructure_configuration is not None:
            deny_all_enabled = infrastructure_configuration.get(
                "security.action_policy.deny_all",
                False,
            )
            if not isinstance(deny_all_enabled, bool):
                raise ValueError("security.action_policy.deny_all must be a Boolean.")

        if read_only_enabled and not authentication_enabled:
            raise RuntimeError("Control Plane read-only mode requires authentication.")
        if deny_all_enabled and not authentication_enabled:
            raise RuntimeError("Production deny-all policy requires authentication.")
        if read_only_enabled and not deny_all_enabled:
            raise RuntimeError(
                "Control Plane read-only mode requires "
                "security.action_policy.deny_all: true."
            )


        policy_rules_configured = (
            infrastructure_configuration is not None
            and infrastructure_configuration.exists(
                "security.action_policy.rules",
            )
        )
        if authentication_enabled or deny_all_enabled or policy_rules_configured:
            try:
                require_explicit_production_environment(infrastructure_configuration)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc

        if deny_all_enabled and policy_rules_configured:
            raise ValueError(
                "security.action_policy.deny_all cannot be combined with rules."
            )
        if (
            deny_all_enabled
            and self._action_policy is not None
            and self._action_policy.rules
        ):
            raise ValueError(
                "security.action_policy.deny_all cannot use a non-empty "
                "injected ActionPolicy."
            )
        configured_action_rules: tuple[ActionRule, ...] | None = None
        if policy_rules_configured:
            assert infrastructure_configuration is not None
            configured_action_rules = self._parse_action_rules(
                infrastructure_configuration.get(
                    "security.action_policy.rules",
                )
            )

        control_audit_database: Path | None = None
        if authentication_enabled or policy_rules_configured:
            assert infrastructure_configuration is not None
            configured_control_database = resolve_database_path(
                infrastructure_configuration,
                "control_plane.audit_database",
                "data/control-plane-audit.sqlite3",
            )
            if (
                not isinstance(configured_control_database, Path)
                or not str(configured_control_database).strip()
            ):
                raise ValueError(
                    "control_plane.audit_database must be a non-empty path."
                )
            control_audit_database = configured_control_database.expanduser().resolve()

        if (
            authentication_enabled
            and self._action_policy is None
            and configured_action_rules is None
            and not deny_all_enabled
        ):
            raise RuntimeError(
                "Production authentication requires explicit "
                "security.action_policy.rules."
            )

        audit_recorder: SQLiteActionAuditRecorder | None = None
        audit_database: str | None = None
        if authentication_enabled or policy_rules_configured:
            if infrastructure_configuration is None:
                raise RuntimeError(
                    "Durable security auditing requires boot configuration."
                )
            configured_database = resolve_database_path(
                infrastructure_configuration,
                "security.action_policy.audit_database",
                "data/action-audit.sqlite3",
            )
            if (
                not isinstance(configured_database, Path)
                or not str(configured_database).strip()
            ):
                raise ValueError(
                    "security.action_policy.audit_database must be a non-empty path."
                )
            audit_database = str(configured_database)
            if (
                control_audit_database is not None
                and control_audit_database
                == Path(audit_database).expanduser().resolve()
            ):
                raise ValueError(
                    "control_plane.audit_database must be separate from "
                    "security.action_policy.audit_database."
                )
            audit_recorder = SQLiteActionAuditRecorder(audit_database)

        security_service = self._security_service
        if authentication_enabled and security_service is None:
            security_service = create_production_security_service(
                audit_recorder=audit_recorder,
            )
        elif security_service is not None and audit_recorder is not None:
            security_service._bind_audit_recorder(audit_recorder)
        if authentication_enabled and security_service is not None:
            security_service._enable_production_mode()

        approval_service: SQLiteApprovalService | None = None
        approval_verifier = self._approval_verifier
        if (
            approval_verifier is None
            and self._action_policy is not None
            and self._action_policy.approval_verifier is not None
        ):
            approval_verifier = self._action_policy.approval_verifier
        if authentication_enabled:
            if (
                security_service is None
                or audit_recorder is None
                or audit_database is None
            ):
                raise RuntimeError(
                    "Production approval requires security and durable audit services."
                )
            if approval_verifier is None:
                approval_service = SQLiteApprovalService(
                    audit_database,
                    security_service.security_manager,
                    audit_recorder,
                )
                approval_verifier = approval_service
            elif isinstance(approval_verifier, SQLiteApprovalService):
                approval_service = approval_verifier
                if (
                    approval_service.security is not security_service.security_manager
                    or approval_service.database
                    != Path(audit_database).expanduser().resolve()
                ):
                    raise ValueError(
                        "ApprovalService must use the composed SecurityManager "
                        "and audit database."
                    )
            else:
                raise RuntimeError(
                    "Production approval provider must expose the authenticated "
                    "Control Plane workflow."
                )

        action_policy = self._action_policy
        if action_policy is None and (policy_rules_configured or deny_all_enabled):
            assert infrastructure_configuration is not None
            if security_service is None:
                raise RuntimeError(
                    "Configured ActionPolicy rules require an authenticated "
                    "SecurityService."
                )
            policy_rules = configured_action_rules or ()
            assert audit_database is not None
            assert audit_recorder is not None
            action_policy = create_production_action_policy(
                security_service.security_manager,
                policy_rules,
                audit_database,
                approval_verifier=approval_verifier,
                audit_recorder=audit_recorder,
                allow_empty=deny_all_enabled,
            )

        if (
            authentication_enabled
            and action_policy is not None
            and not action_policy.rules
            and not deny_all_enabled
        ):
            raise RuntimeError(
                "Production authentication requires a non-empty ActionPolicy "
                "unless security.action_policy.deny_all is enabled."
            )
        if deny_all_enabled and action_policy is not None and action_policy.rules:
            raise RuntimeError(
                "security.action_policy.deny_all requires an empty ActionPolicy."
            )
        if (
            action_policy is not None
            and security_service is not None
            and action_policy.security is not security_service.security_manager
        ):
            raise ValueError(
                "ActionPolicy and SecurityService must use the same SecurityManager."
            )

        if authentication_enabled and action_policy is None:
            raise RuntimeError("Production authentication requires an ActionPolicy.")

        if authentication_enabled and audit_recorder is not None:
            if action_policy is None or not isinstance(
                action_policy.audit_recorder,
                SQLiteActionAuditRecorder,
            ):
                raise RuntimeError(
                    "Production ActionPolicy requires SQLite action auditing."
                )
            if (
                action_policy.audit_recorder.database
                != Path(audit_database or "").expanduser().resolve()
            ):
                raise ValueError(
                    "Production ActionPolicy audit path does not match "
                    "security.action_policy.audit_database."
                )
            if (
                any(
                    rule.risk in {ActionRisk.HIGH, ActionRisk.CRITICAL}
                    for rule in action_policy.rules
                )
                and action_policy.approval_verifier is not approval_verifier
            ):
                raise RuntimeError(
                    "Production high-risk rules must use the composed "
                    "approval provider."
                )

        if (
            self._approval_verifier is not None
            and action_policy is not None
            and action_policy.approval_verifier is not self._approval_verifier
        ):
            raise ValueError("approval_verifier must be the policy's verifier.")

        ssl_context: ssl.SSLContext | None = None
        if infrastructure_configuration is not None:
            tls_enabled = infrastructure_configuration.get(
                "control_plane.tls.enabled",
                False,
            )
            if tls_enabled:
                cert_override = os.environ.get(
                    "SENTINEL_CONTROL_PLANE_TLS_CERTFILE",
                )
                key_override = os.environ.get(
                    "SENTINEL_CONTROL_PLANE_TLS_KEYFILE",
                )

                if (cert_override is None) != (key_override is None):
                    raise RuntimeError(
                        "Both SENTINEL_CONTROL_PLANE_TLS_CERTFILE and "
                        "SENTINEL_CONTROL_PLANE_TLS_KEYFILE must be set together."
                    )

                if cert_override is not None and key_override is not None:
                    certfile = cert_override.strip()
                    keyfile = key_override.strip()
                else:
                    certfile = infrastructure_configuration.get(
                        "control_plane.tls.certfile",
                    )
                    keyfile = infrastructure_configuration.get(
                        "control_plane.tls.keyfile",
                    )

                if not certfile or not keyfile:
                    raise RuntimeError(
                        "TLS is enabled but certificate or private-key path is missing."
                    )

                ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ssl_context.load_cert_chain(
                    certfile=certfile,
                    keyfile=keyfile,
                )

        runtime_approval_verifier = (
            action_policy.approval_verifier
            if action_policy is not None
            else approval_verifier
        )

        application = Application(
            configuration=infrastructure_configuration,
            security_service=security_service,
            action_policy=action_policy,
            approval_verifier=runtime_approval_verifier,
            task_operations=self._task_operations,
            max_active_tasks=max_active_tasks,
        )

        bootstrap = application._bootstrap
        kernel = application._create_kernel_for_composition()
        platform = application.platform

        adapter = KernelAdapter(kernel)

        context = ControlContext(
            caller_id="system",
            caller_type="system",
        )

        authorizer: ControlAuthorizerProtocol
        if security_service is not None:
            authorizer = SecurityControlAuthorizer(
                security_service,
            )
            use_caller_policy = False
        else:
            authorizer = ControlAuthorizer.from_context(
                context,
            )
            use_caller_policy = True

        control_audit_recorder = (
            None
            if control_audit_database is None
            else SQLiteControlAuditRecorder(control_audit_database)
        )

        controller = KernelController(
            target=adapter,
            authorizer=authorizer,
            context=context,
            audit_recorder=control_audit_recorder,
            use_caller_policy=use_caller_policy,
            security_service=security_service,
            approval_service=approval_service,
            read_only=read_only_enabled,
        )

        control_plane = ControlPlane(
            controller,
        )

        control_transport = ControlPlaneTransportServer(
            control_plane=control_plane,
            host="127.0.0.1",
            port=0,
            ssl_context=ssl_context,
            allow_unauthenticated_read_only=not read_only_enabled,
        )

        endpoint_registry = ControlPlaneEndpointRegistry()

        system = System(
            kernel=kernel,
            platform=platform,
            control_plane=control_plane,
            control_transport=control_transport,
            endpoint_registry=endpoint_registry,
            runtime=application.runtime,
        )

        self._bootstrap = bootstrap
        self._system = system
        self._resolved_security_service = security_service
        self._resolved_action_policy = action_policy
        self._resolved_approval_service = approval_service

        return system

    @property
    def security_service(self) -> SecurityService | None:
        """Return the security service resolved during composition."""
        return getattr(self, "_resolved_security_service", self._security_service)

    @property
    def action_policy(self) -> ActionPolicy | None:
        """Return the action policy resolved during composition."""
        return getattr(self, "_resolved_action_policy", self._action_policy)

    @property
    def approval_service(self) -> SQLiteApprovalService | None:
        """Return the approval service resolved during composition."""
        return getattr(self, "_resolved_approval_service", None)

    @staticmethod
    def _parse_action_rules(value: object) -> tuple[ActionRule, ...]:
        if not isinstance(value, list) or not value:
            raise ValueError("security.action_policy.rules must be a non-empty list.")

        rules: list[ActionRule] = []
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                raise ValueError(
                    f"security.action_policy.rules[{index}] must be a mapping."
                )
            try:
                action_type = ActionType(item["action_type"])
                operation = item["operation"]
                risk = ActionRisk(item["risk"])
                permission = Permission(
                    item.get("permission", Permission.EXECUTE.value)
                )
                resource = item.get("resource")
                resource_prefix = item.get("resource_prefix")
                argument_schema = item.get("argument_schema")
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"security.action_policy.rules[{index}] is invalid."
                ) from exc

            if not isinstance(operation, str):
                raise ValueError(
                    f"security.action_policy.rules[{index}].operation must be a string."
                )
            if resource is not None and not isinstance(resource, str):
                raise ValueError(
                    f"security.action_policy.rules[{index}].resource must be a string."
                )
            if resource_prefix is not None and not isinstance(resource_prefix, str):
                raise ValueError(
                    "security.action_policy.rules["
                    f"{index}].resource_prefix must be a string."
                )
            if argument_schema is not None and not isinstance(argument_schema, dict):
                raise ValueError(
                    "security.action_policy.rules["
                    f"{index}].argument_schema must be a mapping."
                )

            rules.append(
                ActionRule(
                    action_type=action_type,
                    operation=operation,
                    risk=risk,
                    permission=permission,
                    resource=resource,
                    resource_prefix=resource_prefix,
                    argument_schema=argument_schema,
                )
            )
        return tuple(rules)

    def __repr__(self) -> str:
        return f"SystemFactory(composed={self._system is not None})"
