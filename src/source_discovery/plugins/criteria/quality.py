"""Quality: does sampled text look like natural, substantive prose?"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.plugins.probes.quality import DEFAULT_THRESHOLDS, evaluate_thresholds
from source_discovery.render import render_note
from source_discovery.verification.base import Criterion, CriterionContext


class QualityParams(Params):
    thresholds: dict[str, float] | None = Field(
        default=None, description="Overrides the probe's thresholds (re-evaluated from stored metrics)."
    )
    pass_score: float = 0.75
    warn_score: float = 0.5
    applies_to_kinds: list[str] = Field(
        default_factory=lambda: ["website", "collection", "document", "feed", "dataset"]
    )
    on_not_applicable: Literal["skipped", "pass", "unknown"] = "skipped"
    records_need_content: bool = Field(
        default=True,
        description=(
            "A record (e.g. a dataset or an archived item) is only assessed when its content could "
            "be sampled: the text of its page on a platform says nothing about the content's quality."
        ),
    )


class QualityCriterion(Criterion):
    """Scores text quality heuristics (Gopher/C4/FineWeb style) against thresholds."""

    name: ClassVar[str] = "quality"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("quality",)
    Params = QualityParams
    params: QualityParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        if ctx.source.kind not in self.params.applies_to_kinds:
            return self.result(
                self.params.on_not_applicable, confidence=1.0, message=f"not applicable to kind {ctx.source.kind}"
            )
        missing = self.missing(ctx, "quality")
        if missing:
            return missing
        data = ctx.data("quality") or {}
        cite = ctx.ids("quality")
        if self.params.records_need_content and data.get("scope") == "record" and data.get("basis") != "content":
            return self.result(
                self.params.on_not_applicable,
                confidence=1.0,
                evidence=cite,
                message="no content sample for this record (its page text is not assessed)",
            )
        metrics = data.get("metrics") or {}
        if not metrics.get("words"):
            rendering = render_note(data.get("render"))
            message = "no text to assess" + (f" ({rendering})" if rendering else "")
            return self.result(Status.UNKNOWN, confidence=0.0, evidence=cite, message=message)
        if self.params.thresholds is not None:
            thresholds = {**DEFAULT_THRESHOLDS, **self.params.thresholds}
            score, failed = evaluate_thresholds(metrics, thresholds)
        else:
            score, failed = float(data.get("score") or 0.0), list(data.get("failed_checks", []))
        details = {
            "score": score,
            "failed_checks": failed,
            "words": metrics.get("words"),
            "language": data.get("language"),
        }
        confidence = min(1.0, float(metrics.get("words", 0)) / 500)
        message = f"quality score {score:.2f}" + (f"; failed: {', '.join(failed[:5])}" if failed else "")
        if score >= self.params.pass_score:
            return self.result(
                Status.PASS, score=score, confidence=confidence, details=details, evidence=cite, message=message
            )
        if score >= self.params.warn_score:
            return self.result(
                Status.WARN, score=score, confidence=confidence, details=details, evidence=cite, message=message
            )
        return self.result(
            Status.FAIL, score=score, confidence=confidence, details=details, evidence=cite, message=message
        )
