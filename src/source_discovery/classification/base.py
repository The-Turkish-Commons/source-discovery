"""Classification layer interfaces."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.models import CriterionResult, Evidence, Label, Source
from source_discovery.core.plugin import Plugin, PluginKind
from source_discovery.rules.context import build_context

__all__ = ["Classifier", "ClassifierContext"]


@dataclass
class ClassifierContext:
    source: Source
    evidence: dict[str, Evidence] = field(default_factory=dict)
    results: dict[str, CriterionResult] = field(default_factory=dict)
    labels: dict[str, Label] = field(default_factory=dict)
    knowledge: KnowledgeBase = field(default_factory=KnowledgeBase.builtin)
    variables: dict[str, Any] = field(default_factory=dict)

    def data(self, kind: str) -> dict[str, Any] | None:
        evidence = self.evidence.get(kind)
        if evidence is None or evidence.is_error:
            return None
        return evidence.data

    def rule_context(self) -> dict[str, Any]:
        return build_context(
            self.source,
            evidence=self.evidence,
            results=self.results,
            labels=self.labels,
            variables=self.variables,
            suffixes=self.knowledge.public_suffixes,
        )


class Classifier(Plugin):
    """Attaches labels to a source. Classifiers run in profile order and see earlier labels."""

    kind: ClassVar[PluginKind] = PluginKind.CLASSIFIER

    def classify(self, ctx: ClassifierContext) -> list[Label]:  # pragma: no cover
        raise NotImplementedError

    def label(self, name: str, value: Any = True, *, confidence: float = 1.0, reason: str = "") -> Label:
        return Label(
            name=name, value=value, confidence=max(0.0, min(1.0, confidence)), reason=reason, classifier=self.id
        )
