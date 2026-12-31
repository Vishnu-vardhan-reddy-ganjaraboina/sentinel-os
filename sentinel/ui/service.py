"""
Service layer for the Sentinel UI subsystem.
"""

from __future__ import annotations

from typing import Any

from sentinel.ui.interfaces import View, Window
from sentinel.ui.manager import SentinelUIManager


class UIService:
    """
    High-level service for managing the Sentinel UI.
    """

    def __init__(
        self,
        manager: SentinelUIManager | None = None,
    ) -> None:
        self._manager = (
            manager if manager is not None else SentinelUIManager()
        )

    @property
    def manager(self) -> SentinelUIManager:
        return self._manager

    def add_view(
        self,
        view: View,
    ) -> None:
        self._manager.add_view(view)

    def remove_view(
        self,
        name: str,
    ) -> None:
        self._manager.remove_view(name)

    def get_view(
        self,
        name: str,
    ) -> View:
        return self._manager.get_view(name)

    def activate_view(self, name: str) -> View:
        """Activate a view and hide the other registered views."""
        return self._manager.activate_view(name)

    def navigate(self, direction: int = 1) -> View:
        """Move focus to the next or previous registered view."""
        return self._manager.navigate(direction)

    def go_back(self) -> View:
        """Activate the previous view in navigation history."""
        return self._manager.go_back()

    def go_forward(self) -> View:
        """Activate the next view in navigation history."""
        return self._manager.go_forward()

    def handle_key(self, key: str) -> View | None:
        """Dispatch a supported keyboard navigation shortcut."""
        return self._manager.handle_key(key)

    def drain_accessibility_events(self) -> list[dict[str, Any]]:
        """Return queued accessibility events for a platform adapter."""
        return self._manager.drain_accessibility_events()

    def clear_focus(self) -> None:
        """Clear logical keyboard focus from all registered views."""
        self._manager.clear_focus()

    def views(self) -> list[View]:
        return self._manager.views()

    def set_window(
        self,
        window: Window,
    ) -> None:
        self._manager.set_window(window)

    def get_window(self) -> Window | None:
        return self._manager.get_window()

    def clear(self) -> None:
        self._manager.clear()

    def navigation_state(self) -> dict[str, Any]:
        """Return the current navigation snapshot for the frontend."""
        return self._manager.navigation_state()

    def to_dict(self) -> dict[str, Any]:
        return self._manager.to_dict()

    def __len__(self) -> int:
        return len(self._manager)