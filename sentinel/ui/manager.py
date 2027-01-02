"""
Manager for the Sentinel UI subsystem.
"""

from __future__ import annotations

from typing import Any

from sentinel.ui.exceptions import (
    NoNavigableViewsError,
    ViewNotFoundError,
)
from sentinel.ui.interfaces import (
    UIManager,
    View,
    Window,
)


class SentinelUIManager(UIManager):
    """
    Coordinates windows and views.
    """

    def __init__(self) -> None:

        self._views: dict[str, View] = {}
        self._window: Window | None = None
        self._navigation_history: list[str] = []
        self._history_index = -1
        self._accessibility_events: list[dict[str, Any]] = []
        self._accessibility_sequence = 0

    @property
    def window(self) -> Window | None:
        return self._window

    def add_view(
        self,
        view: View,
    ) -> None:
        self._views[view.name] = view

    def remove_view(
        self,
        name: str,
    ) -> None:

        if name not in self._views:
            raise ViewNotFoundError(
                f"View '{name}' not found."
            )

        removed_view = self._views.pop(name)
        was_active = removed_view.state.value == "active"
        blur = getattr(removed_view, "blur", None)
        if callable(blur):
            blur()

        # Remove stale entries so registering a new view with the same name
        # cannot resurrect navigation history from the previous view instance.
        active_was_removed = removed_view.state.value == "active"
        retained_before_or_at_cursor = sum(
            1
            for index, entry in enumerate(self._navigation_history)
            if index <= self._history_index and entry != name
        )
        self._navigation_history = [
            entry for entry in self._navigation_history if entry != name
        ]
        # When the active entry is removed, leave the cursor immediately after
        # the preceding retained entry so go_back() can reach that view.
        self._history_index = (
            retained_before_or_at_cursor
            if was_active
            else retained_before_or_at_cursor - 1
        )

        # If the active view is removed before any other view has been visited,
        # retain a deterministic fallback target without activating it. This
        # lets keyboard Back recover to an available view while preserving the
        # manager's explicit "no active view" state.
        if active_was_removed and not self._navigation_history and self._views:
            fallback_name = next(iter(self._views))
            self._navigation_history.append(fallback_name)
            self._history_index = 0

    def get_view(
        self,
        name: str,
    ) -> View:

        if name not in self._views:
            raise ViewNotFoundError(
                f"View '{name}' not found."
            )

        return self._views[name]

    def activate_view(self, name: str) -> View:
        """Show one registered view and hide all other registered views."""
        active_view = self.get_view(name)
        # Removing the active view can leave the history cursor one past the
        # shortened list so go_back() can reach the preceding entry. Treat
        # that sentinel as an invalid current entry instead of indexing it.
        current_history_entry = (
            self._navigation_history[self._history_index]
            if 0 <= self._history_index < len(self._navigation_history)
            else None
        )
        if current_history_entry != name:
            self._navigation_history = self._navigation_history[
                : self._history_index + 1
            ]
            self._navigation_history.append(name)
            self._history_index = len(self._navigation_history) - 1
        for view_name, view in self._views.items():
            if view_name != name:
                view.hide()
        active_view.show()
        active_view.focus()
        self._announce_view_activation(active_view)
        return active_view

    def navigate(self, direction: int = 1) -> View:
        """Move focus to the next or previous registered view.

        Hidden views are included in registration order. Navigation wraps at
        either end and activates the destination view.
        """
        if direction not in (-1, 1):
            raise ValueError("direction must be -1 or 1")
        if not self._views:
            raise NoNavigableViewsError("no views are registered")

        names = list(self._views)
        active_names = [
            view_name
            for view_name, view in self._views.items()
            if view.state.value == "active"
        ]
        current_name = active_names[0] if active_names else None
        if current_name is None:
            target_index = 0 if direction == 1 else len(names) - 1
        else:
            target_index = (names.index(current_name) + direction) % len(names)
        return self.activate_view(names[target_index])

    def go_back(self) -> View:
        """Activate the previous still-registered view in navigation history."""
        active_name = next(
            (
                view_name
                for view_name, view in self._views.items()
                if view.state.value == "active"
            ),
            None,
        )
        # When the active view was removed, the cursor points at the first
        # retained fallback entry rather than at an active history entry.
        index = (
            self._history_index
            if active_name is None and self._history_index >= 0
            else self._history_index - 1
        )
        while index >= 0:
            name = self._navigation_history[index]
            if name in self._views:
                self._history_index = index
                return self._activate_history_entry(name)
            index -= 1
        raise NoNavigableViewsError("no previous view in navigation history")

    def go_forward(self) -> View:
        """Activate the next still-registered view in navigation history."""
        index = self._history_index + 1
        while index < len(self._navigation_history):
            name = self._navigation_history[index]
            if name in self._views:
                self._history_index = index
                return self._activate_history_entry(name)
            index += 1
        raise NoNavigableViewsError("no next view in navigation history")

    def _activate_history_entry(self, name: str) -> View:
        active_view = self.get_view(name)
        for view_name, view in self._views.items():
            if view_name != name:
                view.hide()
        active_view.show()
        active_view.focus()
        self._announce_view_activation(active_view)
        return active_view

    def handle_key(self, key: str) -> View | None:
        """Dispatch supported navigation shortcuts without handling text input."""
        if not isinstance(key, str):
            raise ValueError("key must be a string")
        normalized = key.strip().upper().replace(" ", "")
        actions = {
            "TAB": lambda: self.navigate(1),
            "SHIFT+TAB": lambda: self.navigate(-1),
            "ALT+LEFT": self.go_back,
            "ALT+RIGHT": self.go_forward,
        }
        action = actions.get(normalized)
        if action is None:
            return None
        return action()

    def _announce_view_activation(self, view: View) -> None:
        """Queue a semantic announcement for the platform accessibility adapter."""
        self._accessibility_sequence += 1
        self._accessibility_events.append(
            {
                "sequence": self._accessibility_sequence,
                "event": "view_activated",
                "role": "region",
                "name": getattr(view, "accessible_name", view.name),
                "description": getattr(view, "description", None),
            }
        )

    def drain_accessibility_events(self) -> list[dict[str, Any]]:
        """Return queued accessibility events once, preserving event order."""
        events = self._accessibility_events
        self._accessibility_events = []
        return [dict(event) for event in events]

    def clear_focus(self) -> None:
        """Remove logical focus from every registered view."""
        for view in self._views.values():
            blur = getattr(view, "blur", None)
            if callable(blur):
                blur()

    def views(self) -> list[View]:
        return list(self._views.values())

    def set_window(
        self,
        window: Window,
    ) -> None:
        self._window = window

    def get_window(self) -> Window | None:
        return self._window

    def clear(self) -> None:
        self.clear_focus()
        self._views.clear()
        self._window = None
        self._navigation_history.clear()
        self._history_index = -1
        self._accessibility_events.clear()

    def navigation_state(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of current navigation state."""
        active_name = next(
            (
                name
                for name, view in self._views.items()
                if view.state.value == "active"
            ),
            None,
        )
        visible_history = [
            (index, name)
            for index, name in enumerate(self._navigation_history)
            if name in self._views
        ]
        history = [name for _, name in visible_history]
        history_index = -1
        if active_name is not None:
            if (
                0 <= self._history_index < len(self._navigation_history)
                and self._navigation_history[self._history_index] == active_name
            ):
                history_index = sum(
                    1
                    for original_index, _ in visible_history
                    if original_index <= self._history_index
                ) - 1
        return {
            "active_view": active_name,
            "history": history,
            "history_index": history_index,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": (
                self._window.to_dict()
                if self._window
                else None
            ),
            "views": [
                view.to_dict()
                for view in self._views.values()
            ],
            "navigation": self.navigation_state(),
        }

    def __len__(self) -> int:
        return len(self._views)