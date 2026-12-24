"""Licence family classifier: labels the licence, its family and openness."""

from __future__ import annotations

from typing import ClassVar

from source_discovery.classification.base import Classifier, ClassifierContext
from source_discovery.core.models import Label
from source_discovery.core.plugin import EmptyParams


class LicenseFamilyClassifier(Classifier):
    """Adds ``license``, ``license_family`` and ``openness`` labels from licence evidence."""

    name: ClassVar[str] = "license_family"
    version: ClassVar[str] = "1.0.0"
    Params = EmptyParams

    def classify(self, ctx: ClassifierContext) -> list[Label]:
        data = ctx.data("license")
        if not data:
            return [self.label("license_family", "unknown", confidence=0.5, reason="no licence evidence")]
        primary = data.get("primary")
        if not primary:
            return [self.label("license_family", "unknown", confidence=0.5, reason="no licence found")]
        kb = ctx.knowledge.licenses
        definition = kb.get(primary["id"])
        confidence = float(primary.get("confidence", 0.5))
        reason = f"{primary.get('method')} ({primary.get('location')})"
        labels = [
            self.label("license", primary["id"], confidence=confidence, reason=reason),
            self.label("license_family", primary.get("family") or "unknown", confidence=confidence, reason=reason),
            self.label("openness", kb.openness(definition), confidence=confidence, reason=reason),
        ]
        if primary.get("review"):
            labels.append(self.label("needs_review", True, reason=f"licence {primary['id']} needs review"))
        return labels
