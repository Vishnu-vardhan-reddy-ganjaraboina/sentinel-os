from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from sentinel.control_plane.callers import ControlCallerType
from sentinel.security.identity import SecurityIdentity


@dataclass(frozen=True, slots=True)
class ControlContext:
    caller_id: str
    caller_type: ControlCallerType | str
    metadata: Mapping[str, Any] = field(default_factory=dict)
    authenticated_identity: SecurityIdentity | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    request_id: str = field(
        default_factory=lambda: uuid4().hex,
        compare=False,
    )
    session_id: str | None = None

    def __post_init__(self) -> None:
        if not self.caller_id.strip():
            raise ValueError("caller_id must not be empty.")

        caller_type: ControlCallerType | str

        if isinstance(self.caller_type, ControlCallerType):
            caller_type = self.caller_type
        elif isinstance(self.caller_type, str):
            if not self.caller_type.strip():
                raise ValueError("caller_type must not be empty.")

            try:
                caller_type = ControlCallerType(self.caller_type)
            except ValueError:
                caller_type = self.caller_type
        else:
            raise TypeError(
                "caller_type must be a ControlCallerType or string."
            )

        object.__setattr__(self, "caller_type", caller_type)
        object.__setattr__(self, "metadata", dict(self.metadata))
        if self.authenticated_identity is not None and not isinstance(
            self.authenticated_identity,
            SecurityIdentity,
        ):
            raise TypeError(
                "authenticated_identity must be a SecurityIdentity or None."
            )
        if not isinstance(self.request_id, str) or not self.request_id.strip():
            raise ValueError("request_id must be a non-empty string.")
        if self.session_id is not None and (
            not isinstance(self.session_id, str) or not self.session_id.strip()
        ):
            raise ValueError("session_id must be a non-empty string or None.")
