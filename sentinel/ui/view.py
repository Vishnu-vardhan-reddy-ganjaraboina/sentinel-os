"""
View implementation for the Sentinel UI subsystem.
"""

from __future__ import annotations

from typing import Any

from sentinel.ui.constants import ViewState
from sentinel.ui.interfaces import View


class UIView(View):
    """Default implementation of a UI view with accessible metadata."""

    def __init__(
        self,
        name: str,
        *,
        accessible_name: str | None = None,
        description: str | None = None,
    ) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name cannot be empty")
        if accessible_name is not None and (
            not isinstance(accessible_name, str) or not accessible_name.strip()
        ):
            raise ValueError("accessible_name must be a non-empty string")
        if description is not None and (
            not isinstance(description, str) or not description.strip()
        ):
            raise ValueError("description must be a non-empty string")

        self._name = name
        self._accessible_name = accessible_name or name
        self._description = description
        self._state = ViewState.CREATED
        self._focused = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def accessible_name(self) -> str:
        """Human-readable name suitable for assistive technologies."""
        return self._accessible_name

    @property
    def description(self) -> str | None:
        """Optional explanatory text for assistive technologies."""
        return self._description

    @property
    def state(self) -> ViewState:
        return self._state

    @property
    def focused(self) -> bool:
        """Whether this view currently owns logical keyboard focus."""
        return self._focused

    def focus(self) -> None:
        """Move logical focus to this view when it is visible."""
        if self._state is not ViewState.ACTIVE:
            raise ValueError("only an active view can receive focus")
        self._focused = True

    def blur(self) -> None:
        """Clear logical keyboard focus from this view."""
        self._focused = False

    def show(self) -> None:
        self._state = ViewState.ACTIVE

    def hide(self) -> None:
        self._focused = False
        self._state = ViewState.HIDDEN

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "accessible_name": self.accessible_name,
            "description": self.description,
            "role": "region",
            "focusable": True,
            "focused": self.focused,
            "state": self.state.value,
        }

    def __repr__(self) -> str:
        return (
            f"UIView("
            f"name={self.name!r}, "
            f"state={self.state.value!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, UIView):
            return False
        return self.name == other.name

    def __hash__(self) -> int:
        return hash(self.name)
