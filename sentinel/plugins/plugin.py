"""
Plugin implementation for the Sentinel Plugin subsystem.
"""

from __future__ import annotations

from threading import RLock
from typing import Any

from sentinel.plugins.constants import (
    DEFAULT_PLUGIN_VERSION,
    PluginState,
    PluginType,
)
from sentinel.plugins.exceptions import (
    PluginDisableError,
    PluginEnableError,
    PluginLoadError,
    PluginUnloadError,
)
from sentinel.plugins.interfaces import Plugin
from sentinel.security.action_policy import ActionApproval, ActionOrigin
from sentinel.security.identity import SecurityIdentity


class SentinelPlugin(Plugin):
    """
    Default implementation of a Sentinel plugin.

    The plugin owns its lifecycle state machine and synchronizes every
    lifecycle transition so concurrent callers cannot corrupt state.
    """

    def __init__(
        self,
        name: str,
        plugin_type: PluginType = PluginType.USER,
        version: str = DEFAULT_PLUGIN_VERSION,
    ) -> None:
        if not isinstance(name, str):
            raise TypeError("name must be a string")

        if not name.strip():
            raise ValueError("name cannot be empty")

        if not isinstance(plugin_type, PluginType):
            raise TypeError("plugin_type must be a PluginType")

        if not isinstance(version, str):
            raise TypeError("version must be a string")

        if not version.strip():
            raise ValueError("version cannot be empty")

        self._name = name
        self._plugin_type = plugin_type
        self._version = version
        self._state = PluginState.REGISTERED
        self._lock = RLock()

    @property
    def name(self) -> str:
        return self._name

    @property
    def version(self) -> str:
        return self._version

    @property
    def plugin_type(self) -> PluginType:
        return self._plugin_type

    @property
    def state(self) -> PluginState:
        with self._lock:
            return self._state

    def load(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        """
        Transition REGISTERED -> LOADED atomically.
        """
        with self._lock:
            if self._state != PluginState.REGISTERED:
                raise PluginLoadError(
                    f"Cannot load plugin in state "
                    f"'{self._state.value}'."
                )

            self._state = PluginState.LOADED

    def enable(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        """
        Transition LOADED -> ENABLED atomically.
        """
        with self._lock:
            if self._state != PluginState.LOADED:
                raise PluginEnableError(
                    f"Cannot enable plugin in state "
                    f"'{self._state.value}'."
                )

            self._state = PluginState.ENABLED

    def disable(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        """
        Transition ENABLED -> DISABLED atomically.
        """
        with self._lock:
            if self._state != PluginState.ENABLED:
                raise PluginDisableError(
                    f"Cannot disable plugin in state "
                    f"'{self._state.value}'."
                )

            self._state = PluginState.DISABLED

    def unload(
        self,
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
    ) -> None:
        """
        Transition LOADED or DISABLED -> UNLOADED atomically.
        """
        with self._lock:
            if self._state not in (
                PluginState.LOADED,
                PluginState.DISABLED,
            ):
                raise PluginUnloadError(
                    f"Cannot unload plugin in state "
                    f"'{self._state.value}'."
                )

            self._state = PluginState.UNLOADED

    def to_dict(self) -> dict[str, Any]:
        """
        Return a consistent snapshot of plugin metadata.
        """
        with self._lock:
            return {
                "name": self._name,
                "version": self._version,
                "plugin_type": self._plugin_type.value,
                "state": self._state.value,
            }

    def __repr__(self) -> str:
        with self._lock:
            return (
                f"SentinelPlugin("
                f"name={self._name!r}, "
                f"version={self._version!r}, "
                f"state={self._state.value!r})"
            )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SentinelPlugin):
            return False

        return (
            self.name == other.name
            and self.version == other.version
            and self.plugin_type == other.plugin_type
        )

    def __hash__(self) -> int:
        return hash(
            (
                self.name,
                self.version,
                self.plugin_type,
            )
        )
