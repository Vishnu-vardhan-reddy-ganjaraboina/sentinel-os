"""Memory ownership metadata and reserved system ownership identifiers.

Ownership metadata is descriptive, not an authorization credential. Access
control must be enforced by the memory service and storage boundary.
"""

from __future__ import annotations

from enum import StrEnum

SYSTEM_OWNER_ID = "__sentinel_system__"


class MemoryOwnerType(StrEnum):
    USER = "user"
    SYSTEM = "system"


class MemoryOwnershipStatus(StrEnum):
    ASSIGNED = "assigned"
    LEGACY = "legacy"
