"""Access modes for application-facing memory services."""

from __future__ import annotations

from enum import StrEnum


class MemoryAccessMode(StrEnum):
    """Controls whether unscoped system-memory operations are permitted."""

    SECURE = "secure"
    LOCAL_ONLY = "local_only"
