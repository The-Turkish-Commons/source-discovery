"""Access: how easily and legitimately can the content be obtained?"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Criterion, CriterionContext

DEFAULT_METHOD_SCORES = {
    "bulk_download": 1.0,
    "api": 0.9,
    "oai_pmh": 0.9,
    "ckan": 0.9,
    "git": 0.9,
    "sitemap": 0.7,
    "feed": 0.6,
    "html": 0.5,
    "file": 0.6,
}
DEFAULT_PENALTIES = {
    "login_required": 0.6,
    "paywall": 0.6,
    "captcha": 0.5,
    "js_required": 0.3,
    "gated": 0.3,
    "no_https": 0.1,
}


class AccessParams(Params):
    method_scores: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_METHOD_SCORES))
    penalties: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_PENALTIES))
    fail_on: list[str] = Field(default_factory=lambda: ["login_required", "paywall"])
    pass_score: float = 0.6
    probable_factor: float = Field(
        default=0.8, ge=0.0, le=1.0, description="Weight of methods inferred from the platform only."
    )


class AccessCriterion(Criterion):
    """Scores the best available access method minus penalties for barriers."""

    name: ClassVar[str] = "access"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("access",)
    Params = AccessParams
    params: AccessParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "access")
        if missing:
            return missing
        data = ctx.data("access") or {}
        cite = ctx.ids("access")
        methods = list(data.get("methods", []))
        probable = list(data.get("probable_methods", []))
        best = max(
            [self.params.method_scores.get(m, 0.3) for m in methods]
            + [self.params.method_scores.get(m, 0.3) * self.params.probable_factor for m in probable],
            default=0.0,
        )
        barriers = [name for name in ("login_required", "paywall", "captcha", "js_required", "gated") if data.get(name)]
        if not data.get("https"):
            barriers.append("no_https")
        score = best - sum(self.params.penalties.get(b, 0.0) for b in barriers)
        score = max(0.0, min(1.0, score))
        details = {
            "methods": methods,
            "probable_methods": probable,
            "barriers": barriers,
            "platform": data.get("platform"),
            "best_method_score": round(best, 4),
        }
        blocking = [b for b in barriers if b in self.params.fail_on]
        if not methods and data.get("landing_error"):
            return self.result(
                Status.UNKNOWN,
                confidence=0.2,
                details={**details, "landing_error": data.get("landing_error")},
                evidence=cite,
                message=f"landing page not fetched ({data['landing_error']})",
            )
        if not methods:
            return self.result(Status.FAIL, score=0.0, details=details, evidence=cite, message="no access method found")
        if blocking:
            return self.result(
                Status.FAIL,
                score=score,
                details=details,
                evidence=cite,
                message=f"access barrier: {', '.join(blocking)}",
            )
        message = f"methods: {', '.join(methods)}"
        if probable:
            message += f" (probably also {', '.join(probable)})"
        if barriers:
            message += f"; barriers: {', '.join(barriers)}"
        status = Status.PASS if score >= self.params.pass_score else Status.WARN
        return self.result(status, score=score, confidence=0.7, details=details, evidence=cite, message=message)
