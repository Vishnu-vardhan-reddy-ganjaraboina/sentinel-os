"""
Service layer for the Sentinel Plugin subsystem.
"""

from __future__ import annotations

from sentinel.plugins.interfaces import Plugin
from sentinel.plugins.manager import PluginManager
from sentinel.security.action_policy import ActionApproval, ActionOrigin
from sentinel.security.identity import SecurityIdentity


class PluginService:
    """
    Public service interface for the Plugin subsystem.
    """

    def __init__(
        self,
        manager: PluginManager | None = None,
    ) -> None:

        self._manager = (
            manager
            if manager is not None
            else PluginManager()
        )

    @property
    def manager(self) -> PluginManager:
        return self._manager

    def register(
        self,
        plugin: Plugin,
    ) -> None:
        self._manager.register(plugin)

    def unregister(
        self,
        name: str,
    ) -> None:
        self._manager.unregister(name)

    def get(
        self,
        name: str,
    ) -> Plugin:
        return self._manager.get(name)

    def load(
        self,
        name: str,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        self._manager.load(name, identity=identity, approval=approval, origin=origin)

    def enable(
        self,
        name: str,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        self._manager.enable(name, identity=identity, approval=approval, origin=origin)

    def disable(
        self,
        name: str,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        self._manager.disable(name, identity=identity, approval=approval, origin=origin)

    def unload(
        self,
        name: str,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        self._manager.unload(name, identity=identity, approval=approval, origin=origin)

    def plugins(self) -> list[Plugin]:
        return self._manager.plugins()

    def clear(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        self._manager.clear(identity=identity, approval=approval, origin=origin)

    def __len__(self) -> int:
        return len(self._manager)
