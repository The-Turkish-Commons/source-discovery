"""Rule criterion: a user-defined criterion written in the safe rule language.

Example::

    - id: official_works
      plugin: rule
      params:
        fail_when: "source.tld == 'tr' and contains(evidence.license.ids, 'LicenseRef-All-Rights-Reserved')"
        pass_when: "evidence.license.found"
        default: unknown
        messages: {fail: "all rights reserved"}
"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.core.errors import ConfigError, ExpressionError
from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.rules.conditions import Condition, compile_condition
from source_discovery.rules.context import VERIFICATION_NAMES
from source_discovery.rules.expr import Expression, is_unknown
from source_discovery.verification.base import Criterion, CriterionContext

StatusName = Literal["pass", "warn", "fail", "unknown", "skipped"]


class RuleParams(Params):
    fail_when: Any = None
    warn_when: Any = None
    pass_when: Any = None
    default: StatusName | None = Field(
        default=None,
        description=(
            "Status when no condition holds. Automatic: pass when there is no pass_when; "
            "fail when pass_when is the only condition; unknown when pass_when and fail/warn_when are both set."
        ),
    )
    on_unknown: StatusName = Field(default="unknown", description="Status when a condition cannot be decided.")
    score: float | str | None = Field(default=None, description="Number or expression in [0, 1].")
    confidence: float = 1.0
    messages: dict[str, str] = Field(default_factory=dict)
    requires: list[str] = Field(default_factory=list, description="Extra evidence kinds to collect.")
    review: bool = Field(default=False, description="Mark warn/fail/unknown results for human review.")


class RuleCriterion(Criterion):
    """Evaluates fail/warn/pass conditions in that order with three-valued logic."""

    name: ClassVar[str] = "rule"
    version: ClassVar[str] = "1.0.0"
    Params = RuleParams
    params: RuleParams

    def setup(self) -> None:
        super().setup()
        self._conditions: list[tuple[Status, Condition]] = []
        try:
            for status, spec in (
                (Status.FAIL, self.params.fail_when),
                (Status.WARN, self.params.warn_when),
                (Status.PASS, self.params.pass_when),
            ):
                if spec is not None:
                    self._conditions.append((status, compile_condition(spec, allowed_names=VERIFICATION_NAMES)))
            self._score = (
                Expression(self.params.score, allowed_names=VERIFICATION_NAMES)
                if isinstance(self.params.score, str)
                else None
            )
        except ExpressionError as exc:
            raise ConfigError(f"criterion {self.id!r}: {exc}") from exc
        if not self._conditions:
            raise ConfigError(f"criterion {self.id!r}: define at least one of fail_when, warn_when, pass_when")

    def _references(self, root: str) -> set[str]:
        found: set[str] = set()
        for _, condition in self._conditions:
            found |= condition.references(root)
        if self._score is not None:
            found |= self._score.references(root)
        return found

    def default_status(self) -> Status:
        if self.params.default is not None:
            return Status(self.params.default)
        if self.params.pass_when is None:
            return Status.PASS
        if self.params.fail_when is None and self.params.warn_when is None:
            return Status.FAIL
        return Status.UNKNOWN

    def required_evidence(self) -> set[str]:
        return self._references("evidence") | set(self.params.requires)

    def depends_on(self) -> set[str]:
        return self._references("criteria") - {self.id}

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        context = ctx.rule_context()
        evidence_ids = sorted({ctx.evidence[k].id for k in self._references("evidence") if k in ctx.evidence})
        undecided: list[str] = []
        outcome: Status | None = None
        matched = None
        for status, condition in self._conditions:
            value = condition.evaluate(context)
            if is_unknown(value):
                undecided.append(status.value)
                if status != Status.PASS:
                    # A restrictive condition could not be decided: do not let a later one pass.
                    outcome = Status(self.params.on_unknown)
                    matched = condition.source
                    break
                continue
            if value:
                outcome, matched = status, condition.source
                break
        if outcome is None:
            outcome = Status(self.params.on_unknown) if undecided else self.default_status()
        score: float | None = None
        if self._score is not None:
            value = self._score.evaluate(context)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                score = float(value)
        elif isinstance(self.params.score, (int, float)):
            score = float(self.params.score)
        elif outcome == Status.PASS:
            score = 1.0
        elif outcome == Status.FAIL:
            score = 0.0
        elif outcome == Status.WARN:
            score = 0.5
        message = self.params.messages.get(outcome.value) or (
            f"{outcome.value}: {matched}" if matched else f"{outcome.value} (default)"
        )
        details: dict[str, Any] = {"matched": matched, "undecided": undecided}
        if self.params.review and outcome in (Status.WARN, Status.FAIL, Status.UNKNOWN):
            details["review"] = True
        confidence = self.params.confidence if not undecided else min(self.params.confidence, 0.5)
        return self.result(
            outcome, score=score, confidence=confidence, message=message, details=details, evidence=evidence_ids
        )
