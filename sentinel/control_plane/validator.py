from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sentinel.control_plane.commands import KernelCommand


class ControlRequestValidator:
    """
    Validate command-specific Control Plane request data.
    """

    _COMMANDS_WITHOUT_DATA = {
        KernelCommand.SYSTEM_STATUS,
        KernelCommand.SYSTEM_HEALTH,
        KernelCommand.SERVICE_LIST,
        KernelCommand.APPROVAL_LIST,
    }

    _SERVICE_COMMANDS = {
        KernelCommand.SERVICE_STATUS,
        KernelCommand.SERVICE_START,
        KernelCommand.SERVICE_STOP,
        KernelCommand.SERVICE_RESTART,
    }

    @classmethod
    def validate(
        cls,
        command: KernelCommand,
        data: Mapping[str, Any],
    ) -> None:
        if not isinstance(command, KernelCommand):
            raise TypeError(
                "command must be a KernelCommand."
            )

        if not isinstance(data, Mapping):
            raise TypeError(
                "data must be a mapping."
            )

        if command in cls._COMMANDS_WITHOUT_DATA:
            if data:
                raise ValueError(
                    f"Command '{command.value}' does not accept request data."
                )
            return

        if command in cls._SERVICE_COMMANDS:
            cls._validate_service_command(data)
            return

        if command is KernelCommand.SESSION_CREATE:
            cls._validate_session_create(data)
            return

        if command is KernelCommand.SESSION_REVOKE:
            if data:
                raise ValueError("Session revoke does not accept request data.")
            return

        if command is KernelCommand.APPROVAL_GET:
            cls._validate_approval_get(data)
            return

        if command is KernelCommand.APPROVAL_DECIDE:
            cls._validate_approval_decide(data)
            return

        raise ValueError(
            f"Unsupported control command: '{command.value}'."
        )

    @staticmethod
    def _validate_service_command(
        data: Mapping[str, Any],
    ) -> None:
        unexpected_fields = set(data) - {"service"}
        if unexpected_fields:
            names = ", ".join(sorted(str(field) for field in unexpected_fields))
            raise ValueError(
                f"Unexpected service command field(s): {names}."
            )

        if "service" not in data:
            raise ValueError(
                "Command requires a non-empty 'service' value."
            )

        service = data["service"]

        if not isinstance(service, str):
            raise TypeError(
                "Service value must be a string."
            )

        if not service.strip():
            raise ValueError(
                "Command requires a non-empty 'service' value."
            )

    @staticmethod
    def _validate_session_create(data: Mapping[str, Any]) -> None:
        unexpected_fields = set(data) - {"ttl_seconds"}
        if unexpected_fields:
            names = ", ".join(sorted(str(field) for field in unexpected_fields))
            raise ValueError(f"Unexpected session field(s): {names}.")
        ttl = data.get("ttl_seconds", 3600)
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)):
            raise TypeError("ttl_seconds must be a number.")

    @staticmethod
    def _validate_approval_get(data: Mapping[str, Any]) -> None:
        if set(data) != {"approval_id"}:
            raise ValueError("Approval get requires only approval_id.")
        if not isinstance(data["approval_id"], str) or not data["approval_id"].strip():
            raise ValueError("approval_id must be a non-empty string.")

    @staticmethod
    def _validate_approval_decide(data: Mapping[str, Any]) -> None:
        if set(data) != {"approval_id", "approved"}:
            raise ValueError("Approval decision requires approval_id and approved.")
        if not isinstance(data["approval_id"], str) or not data["approval_id"].strip():
            raise ValueError("approval_id must be a non-empty string.")
        if not isinstance(data["approved"], bool):
            raise TypeError("approved must be a Boolean.")
