"""
Abstract interfaces for the Sentinel Plugin subsystem.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from sentinel.plugins.constants import PluginState, PluginType
from sentinel.security.action_policy import ActionApproval, ActionOrigin
from sentinel.security.identity import SecurityIdentity


class Plugin(ABC):
    """
    Base interface for all Sentinel plugins.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        ...

    @property
    @abstractmethod
    def version(self) -> str:
        ...

    @property
    @abstractmethod
    def plugin_type(self) -> PluginType:
        ...

    @property
    @abstractmethod
    def state(self) -> PluginState:
        ...

    @abstractmethod
    def load(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        ...

    @abstractmethod
    def enable(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        ...

    @abstractmethod
    def disable(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        ...

    @abstractmethod
    def unload(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        ...

    @abstractmethod
    def to_dict(self) -> dict[str, Any]:
        ...


class PluginRegistry(ABC):
    """
    Stores and manages plugins.
    """

    @abstractmethod
    def register(self, plugin: Plugin) -> None:
        ...

    @abstractmethod
    def unregister(self, name: str) -> None:
        ...

    @abstractmethod
    def get(self, name: str) -> Plugin:
        ...

    @abstractmethod
    def all(self) -> list[Plugin]:
        ...


class PluginLoader(ABC):
    """
    Loads and manages the lifecycle of plugins.
    """

    @abstractmethod
    def load(
        self,
        plugin: Plugin,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        ...

    @abstractmethod
    def enable(
        self,
        plugin: Plugin,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        ...

    @abstractmethod
    def disable(
        self,
        plugin: Plugin,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        ...

    @abstractmethod
    def unload(
        self,
        plugin: Plugin,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        ...
