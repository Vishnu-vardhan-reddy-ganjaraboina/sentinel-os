"""Kernel runtime service for optional evidence-grounded reasoning."""

from __future__ import annotations

from typing import Any

from sentinel.brain.reasoning import (
    EvidenceGroundedReasoner,
    ReasoningProvider,
    ReasoningResult,
)
from sentinel.kernel.service import Service


class BrainRuntimeService(Service):
    """Expose explicitly configured, proposal-only reasoning to runtime users.

    The service has no provider by default. Its output is an answer and
    evidence summary; it cannot execute capabilities or authorize actions.
    """

    def __init__(self, provider: ReasoningProvider | None = None) -> None:
        super().__init__("brain", dependencies=("memory", "knowledge"))
        if provider is not None and not isinstance(provider, ReasoningProvider):
            raise TypeError("provider must implement ReasoningProvider or be None")
        self._reasoner = (
            EvidenceGroundedReasoner(provider) if provider is not None else None
        )
        self._initialized = False

    @property
    def enabled(self) -> bool:
        """Whether a model provider was explicitly configured."""
        return self._reasoner is not None

    def reason(
        self,
        question: str,
        *,
        memories: list[Any] | None = None,
        knowledge: list[Any] | None = None,
    ) -> ReasoningResult:
        """Return a validated answer grounded in caller-supplied evidence."""
        if self._reasoner is None:
            raise RuntimeError("Brain reasoning is not configured.")
        return self._reasoner.reason(
            question,
            memories=memories,
            knowledge=knowledge,
        )

    def initialize(self) -> None:
        self._initialized = True

    def shutdown(self) -> None:
        self._initialized = False

    def health(self) -> dict[str, bool]:
        return {"healthy": self._initialized, "reasoning_enabled": self.enabled}
