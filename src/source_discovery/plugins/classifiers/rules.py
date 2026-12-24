"""Rule-based classifier: labels defined in the profile with conditions."""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from source_discovery.classification.base import Classifier, ClassifierContext
from source_discovery.core.errors import ConfigError, ExpressionError
from source_discovery.core.models import Label
from source_discovery.core.plugin import Params
from source_discovery.rules.conditions import Condition, compile_condition
from source_discovery.rules.context import CLASSIFICATION_NAMES
from source_discovery.rules.expr import Expression, is_unknown


class LabelRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    when: Any = True
    value: Any = True
    value_expr: str | None = None
    confidence: float = 1.0
    reason: str = ""


class RulesParams(Params):
    rules: list[LabelRule] = Field(default_factory=list)
    mode: Literal["all", "first"] = Field(
        default="all", description="'first' stops at the first matching rule for each label."
    )


class RulesClassifier(Classifier):
    """Adds a label whenever its condition holds."""

    name: ClassVar[str] = "rules"
    version: ClassVar[str] = "1.0.0"
    Params = RulesParams
    params: RulesParams

    def setup(self) -> None:
        super().setup()
        self._rules: list[tuple[LabelRule, Condition, Expression | None]] = []
        for rule in self.params.rules:
            try:
                condition = compile_condition(rule.when, allowed_names=CLASSIFICATION_NAMES)
                value = Expression(rule.value_expr, allowed_names=CLASSIFICATION_NAMES) if rule.value_expr else None
            except ExpressionError as exc:
                raise ConfigError(f"classifier {self.id!r}, label {rule.label!r}: {exc}") from exc
            self._rules.append((rule, condition, value))

    def classify(self, ctx: ClassifierContext) -> list[Label]:
        context = ctx.rule_context()
        labels: dict[str, Label] = {}
        for rule, condition, value_expr in self._rules:
            if self.params.mode == "first" and rule.label in labels:
                continue
            if not condition.holds(context):
                continue
            value = rule.value
            if value_expr is not None:
                value = value_expr.evaluate(context)
                if is_unknown(value):
                    continue
            labels[rule.label] = self.label(
                rule.label, value, confidence=rule.confidence, reason=rule.reason or condition.source
            )
        return list(labels.values())
