"""Typed, secret-safe representation of an authenticated security session."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sentinel.security.identity import SecurityIdentity


@dataclass(frozen=True, slots=True)
class SecuritySession:
    """Authenticated session information; the bearer token is never repr'd."""

    session_id: str
    identity: SecurityIdentity = field(repr=False, compare=False)
    issued_at: datetime
    expires_at: datetime
    token: str = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ValueError("session_id must be a non-empty string.")
        if not isinstance(self.identity, SecurityIdentity):
            raise TypeError("identity must be a SecurityIdentity.")
        if not isinstance(self.issued_at, datetime) or not isinstance(
            self.expires_at,
            datetime,
        ):
            raise TypeError("session timestamps must be datetime values.")
        if (
            self.issued_at.tzinfo is None
            or self.expires_at.tzinfo is None
            or self.expires_at <= self.issued_at
        ):
            raise ValueError(
                "session timestamps must be ordered and timezone-aware."
            )
        if not isinstance(self.token, str) or not self.token:
            raise ValueError("token must be a non-empty string.")
