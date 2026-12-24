"""Weighted prioritizer: configurable weighted average with gates and adjustments.

score = 100 * Σ(wᵢ·sᵢ) / Σ(wᵢ) over counted criteria, where sᵢ is the criterion's own
score (or a per-status score), optionally shrunk towards a neutral value by the
criterion's confidence. Gates exclude a source outright; adjustments apply rule-based
multipliers or offsets. Every step is recorded so that a ranking can be explained.
"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from source_discovery.core.errors import ConfigError, ExpressionError
from source_discovery.core.models import Contribution, PriorityResult, Status
from source_discovery.core.plugin import Params
from source_discovery.prioritization.base import Prioritizer, PriorityInput
from source_discovery.rules.conditions import Condition, compile_condition
from source_discovery.rules.context import PRIORITIZATION_NAMES

DEFAULT_STATUS_SCORES: dict[str, float | None] = {
    "pass": 1.0,
    "warn": 0.5,
    "fail": 0.0,
    "unknown": None,
    "error": None,
    "skipped": None,
}
DEFAULT_TIERS = {"A": 80.0, "B": 60.0, "C": 40.0, "D": 0.0}


class Adjustment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    when: Any
    multiply: float = 1.0
    add: float = 0.0
    exclude: bool = False
    reason: str = ""


class WeightedParams(Params):
    weights: dict[str, float] = Field(default_factory=dict, description="Criterion id → weight.")
    default_weight: float = Field(default=1.0, description="Weight of criteria not listed in weights.")
    status_scores: dict[str, float | None] = Field(default_factory=lambda: dict(DEFAULT_STATUS_SCORES))
    use_criterion_scores: bool = True
    unknown_policy: Literal["neutral", "zero", "ignore"] = "neutral"
    neutral_score: float = Field(default=0.5, ge=0.0, le=1.0)
    confidence_policy: Literal["shrink", "weight", "ignore"] = "shrink"
    gates: list[str] = Field(default_factory=list, description="Criteria that exclude a source when they fail.")
    gate_statuses: list[str] = Field(default_factory=lambda: ["fail"])
    gate_unknown: Literal["keep", "exclude", "penalize"] = "keep"
    gate_unknown_penalty: float = Field(default=0.7, ge=0.0, le=1.0)
    adjustments: list[Adjustment] = Field(default_factory=list)
    tiers: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_TIERS))
    hint_weight: float = Field(default=0.0, ge=0.0, description="Weight of the discovery priority hint.")


class WeightedPrioritizer(Prioritizer):
    """Weighted average of criterion scores with gates, adjustments and tiers."""

    name: ClassVar[str] = "weighted"
    version: ClassVar[str] = "1.0.0"
    Params = WeightedParams
    params: WeightedParams

    def setup(self) -> None:
        super().setup()
        self._adjustments: list[tuple[Adjustment, Condition]] = []
        for adjustment in self.params.adjustments:
            try:
                condition = compile_condition(adjustment.when, allowed_names=PRIORITIZATION_NAMES)
            except ExpressionError as exc:
                raise ConfigError(f"prioritizer {self.id!r}: {exc}") from exc
            self._adjustments.append((adjustment, condition))
        self._tiers = sorted(self.params.tiers.items(), key=lambda item: -item[1])

    def weight(self, criterion: str) -> float:
        return float(self.params.weights.get(criterion, self.params.default_weight))

    def score(self, item: PriorityInput) -> PriorityResult:
        params = self.params
        contributions: list[Contribution] = []
        reasons: list[str] = []
        adjustments: list[str] = []
        excluded = False
        total_weight = 0.0
        total = 0.0
        penalty = 1.0
        for criterion, result in sorted(item.results.items()):
            weight = self.weight(criterion)
            status = result.status
            if criterion in params.gates:
                if status.value in params.gate_statuses:
                    excluded = True
                    reasons.append(f"gate {criterion}: {status.value} – {result.message}")
                elif status in (Status.UNKNOWN, Status.ERROR):
                    if params.gate_unknown == "exclude":
                        excluded = True
                        reasons.append(f"gate {criterion}: {status.value} – {result.message}")
                    elif params.gate_unknown == "penalize":
                        penalty *= params.gate_unknown_penalty
                        adjustments.append(f"×{params.gate_unknown_penalty} gate {criterion} undecided")
            raw = result.score if (params.use_criterion_scores and result.score is not None) else None
            if raw is None:
                raw = params.status_scores.get(status.value)
            counted = weight > 0 and status != Status.SKIPPED
            effective: float | None = raw
            if raw is None:
                if params.unknown_policy == "ignore" or status == Status.SKIPPED:
                    counted = False
                elif params.unknown_policy == "zero":
                    effective = 0.0
                else:
                    effective = params.neutral_score
            elif params.confidence_policy == "shrink":
                effective = params.neutral_score + (raw - params.neutral_score) * result.confidence
            used_weight = weight * (result.confidence if params.confidence_policy == "weight" else 1.0)
            weighted = used_weight * effective if counted and effective is not None else 0.0
            if counted and effective is not None:
                total += weighted
                total_weight += used_weight
            contributions.append(
                Contribution(
                    criterion=criterion,
                    weight=weight,
                    status=status,
                    raw_score=raw,
                    confidence=result.confidence,
                    effective_score=effective,
                    weighted=round(weighted, 6),
                    counted=counted and effective is not None,
                )
            )
        if params.hint_weight > 0:
            hint = max(0.0, min(1.0, item.source.priority_hint))
            total += params.hint_weight * hint
            total_weight += params.hint_weight
            contributions.append(
                Contribution(
                    criterion="discovery_hint",
                    weight=params.hint_weight,
                    status=Status.PASS,
                    raw_score=hint,
                    confidence=1.0,
                    effective_score=hint,
                    weighted=params.hint_weight * hint,
                )
            )
        score = 100.0 * total / total_weight if total_weight > 0 else 0.0
        if total_weight == 0:
            reasons.append("no criterion could be scored")
        score *= penalty
        if self._adjustments:
            context = item.rule_context()
            for adjustment, condition in self._adjustments:
                if not condition.holds(context):
                    continue
                label = adjustment.reason or condition.source
                if adjustment.exclude:
                    excluded = True
                    reasons.append(f"excluded: {label}")
                    continue
                score = score * adjustment.multiply + adjustment.add
                parts = []
                if adjustment.multiply != 1.0:
                    parts.append(f"×{adjustment.multiply:g}")
                if adjustment.add:
                    parts.append(f"{adjustment.add:+g}")
                adjustments.append(f"{' '.join(parts) or '±0'} {label}")
        score = max(0.0, min(100.0, score))
        tier = None if excluded else next((name for name, low in self._tiers if score >= low), None)
        if not excluded:
            strongest = sorted((c for c in contributions if c.counted), key=lambda c: -c.weighted)[:3]
            reasons.extend(f"{c.criterion}: {c.status.value}" for c in strongest)
        return PriorityResult(
            source_id=item.source.id,
            score=round(score, 4),
            tier=tier,
            excluded=excluded,
            reasons=reasons,
            contributions=contributions,
            adjustments=adjustments,
        )
