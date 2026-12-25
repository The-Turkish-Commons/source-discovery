"""Rule-based exceptions that criteria share.

An exception replaces a criterion's outcome when its condition holds, for example to send
official works (laws, court decisions: FSEK art. 31) to legal review instead of excluding
them because their site carries an "all rights reserved" notice.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from source_discovery.core.errors import ConfigError, ExpressionError
from source_discovery.core.models import Status
from source_discovery.rules.conditions import Condition, compile_condition
from source_discovery.rules.context import VERIFICATION_NAMES
from source_discovery.verification.base import CriterionContext

Outcome = Literal["pass", "warn", "fail", "unknown"]


class CriterionException(BaseModel):
    """An outcome that replaces the criterion's own when ``when`` holds."""

    model_config = ConfigDict(extra="forbid")

    name: str
    when: Any
    status: Outcome = "warn"
    message: str = ""
    review: bool = True
    applies_to: list[Outcome] | None = Field(
        default=None, description="Replace only these outcomes of the criterion (default: any outcome)."
    )


Compiled = list[tuple[CriterionException, Condition]]


def compile_exceptions(owner: str, exceptions: Sequence[CriterionException]) -> Compiled:
    try:
        return [(item, compile_condition(item.when, allowed_names=VERIFICATION_NAMES)) for item in exceptions]
    except ExpressionError as exc:
        raise ConfigError(f"criterion {owner!r}: {exc}") from exc


def referenced(compiled: Compiled, namespace: str) -> set[str]:
    """Evidence kinds (``evidence``) or criteria (``criteria``) the conditions read."""
    names: set[str] = set()
    for _, condition in compiled:
        names.update(condition.references(namespace))
    return names


def matching(compiled: Compiled, ctx: CriterionContext, status: Status | None = None) -> CriterionException | None:
    """The first exception that applies to an outcome of *status* (any outcome when ``None``)."""
    if not compiled:
        return None
    context = ctx.rule_context()
    for item, condition in compiled:
        if status is not None and item.applies_to is not None and status.value not in item.applies_to:
            continue
        if condition.holds(context):
            return item
    return None
