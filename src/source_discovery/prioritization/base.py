"""Prioritisation layer interfaces."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.models import CriterionResult, Label, PriorityResult, Source
from source_discovery.core.plugin import Plugin, PluginKind
from source_discovery.rules.context import build_context

__all__ = ["Prioritizer", "PriorityInput"]


@dataclass
class PriorityInput:
    source: Source
    results: dict[str, CriterionResult] = field(default_factory=dict)
    labels: dict[str, Label] = field(default_factory=dict)
    knowledge: KnowledgeBase = field(default_factory=KnowledgeBase.builtin)
    variables: dict[str, Any] = field(default_factory=dict)

    def rule_context(self) -> dict[str, Any]:
        return build_context(
            self.source,
            results=self.results,
            labels=self.labels,
            variables=self.variables,
            suffixes=self.knowledge.public_suffixes,
        )


class Prioritizer(Plugin):
    """Turns judgements into a score; ranking is done across all sources."""

    kind: ClassVar[PluginKind] = PluginKind.PRIORITIZER

    def score(self, item: PriorityInput) -> PriorityResult:  # pragma: no cover
        raise NotImplementedError

    def rank(self, results: list[PriorityResult]) -> list[PriorityResult]:
        """Order results (excluded last, then by score) and assign ranks."""
        ordered = sorted(results, key=lambda r: (r.excluded, -r.score, r.source_id))
        ranked = []
        for position, result in enumerate(ordered, start=1):
            ranked.append(result.model_copy(update={"rank": None if result.excluded else position}))
        return ranked
