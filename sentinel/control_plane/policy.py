"""
Authorization policy for Sentinel Kernel Control Plane commands.
"""

from __future__ import annotations

from sentinel.control_plane.commands import KernelCommand
from sentinel.control_plane.permissions import ControlPermission


class ControlPolicy:
    """Map Kernel Control Plane commands to required permissions."""

    __slots__ = ()

    _UNAUTHENTICATED_READ_ONLY_COMMANDS = frozenset(
        {
            KernelCommand.SYSTEM_STATUS,
            KernelCommand.SYSTEM_HEALTH,
            KernelCommand.SERVICE_LIST,
            KernelCommand.SERVICE_STATUS,
        }
    )

    @classmethod
    def is_read_only_command(cls, command: KernelCommand) -> bool:
        """Return whether a command is safe in the read-only Control Plane."""
        return command in cls._UNAUTHENTICATED_READ_ONLY_COMMANDS

    @classmethod
    def is_unauthenticated_read_only(
        cls,
        command: KernelCommand,
    ) -> bool:
        """Return whether a command is explicitly public and read-only."""
        return cls.is_read_only_command(command)

    _COMMAND_PERMISSIONS = {
        KernelCommand.SYSTEM_STATUS: ControlPermission.READ,
        KernelCommand.SYSTEM_HEALTH: ControlPermission.READ,
        KernelCommand.SERVICE_LIST: ControlPermission.READ,
        KernelCommand.SERVICE_STATUS: ControlPermission.READ,
        KernelCommand.SERVICE_START: ControlPermission.CONTROL,
        KernelCommand.SERVICE_STOP: ControlPermission.CONTROL,
        KernelCommand.SERVICE_RESTART: ControlPermission.CONTROL,
        KernelCommand.SESSION_CREATE: ControlPermission.READ,
        KernelCommand.SESSION_REVOKE: ControlPermission.READ,
        KernelCommand.APPROVAL_LIST: ControlPermission.APPROVE,
        KernelCommand.APPROVAL_GET: ControlPermission.READ,
        KernelCommand.APPROVAL_DECIDE: ControlPermission.APPROVE,
    }

    @classmethod
    def required_permission(
        cls,
        command: KernelCommand,
    ) -> ControlPermission:
        """Return the permission required for a command."""
        return cls._COMMAND_PERMISSIONS[command]
