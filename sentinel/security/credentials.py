"""
Credentials implementation for the Sentinel Security subsystem.
"""

from __future__ import annotations

import hmac

from sentinel.security.interfaces import Credentials

_MAX_USERNAME_BYTES = 256
_MAX_SECRET_BYTES = 4096


class SecurityCredentials(Credentials):
    """
    Represents authentication credentials.
    """

    def __init__(
        self,
        username: str,
        secret: str,
    ) -> None:
        if not isinstance(username, str):
            raise ValueError("username must be a string")

        if not isinstance(secret, str):
            raise ValueError("secret must be a string")

        try:
            username_size = len(username.encode("utf-8"))
            secret_size = len(secret.encode("utf-8"))
        except UnicodeEncodeError:
            raise ValueError("credentials must contain valid Unicode") from None

        if username_size > _MAX_USERNAME_BYTES:
            raise ValueError("username exceeds the maximum UTF-8 length")

        if secret_size > _MAX_SECRET_BYTES:
            raise ValueError("secret exceeds the maximum UTF-8 length")

        if not username.strip():
            raise ValueError("username cannot be empty.")

        if not secret.strip():
            raise ValueError("secret cannot be empty.")

        self._username = username
        self._secret = secret

    @property
    def username(self) -> str:
        return self._username

    @property
    def secret(self) -> str:
        return self._secret

    def verify(
        self,
        secret: str,
    ) -> bool:
        """
        Verify the supplied secret using constant-time comparison.
        """
        if not isinstance(secret, str):
            return False

        try:
            candidate = secret.encode("utf-8")
        except UnicodeEncodeError:
            return False

        return hmac.compare_digest(
            self._secret.encode("utf-8"),
            candidate,
        )

    def to_dict(self) -> dict[str, str]:
        """
        Serialize credentials without exposing the secret.
        """
        return {
            "username": self.username,
        }

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SecurityCredentials):
            return NotImplemented

        return self.username == other.username and self.secret == other.secret

    def __hash__(self) -> int:
        return hash((self.username, self.secret))

    def __repr__(self) -> str:
        return f"SecurityCredentials(username={self.username!r})"
