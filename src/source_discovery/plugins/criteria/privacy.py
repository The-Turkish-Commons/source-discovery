"""Privacy: does the content expose personal data or consist of user-generated profiles?"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Criterion, CriterionContext


class PrivacyParams(Params):
    max_density: float = Field(default=5.0, description="Personal data matches per 10k characters (fail above).")
    warn_density: float = 1.0
    zero_tolerance: list[str] = Field(
        default_factory=lambda: ["payment_card", "iban"],
        description="Detectors whose single validated match is a failure.",
    )
    ugc_warn: bool = True
    require_privacy_policy: bool = False


class PrivacyCriterion(Criterion):
    """Fails when personal data is dense or sensitive identifiers are present."""

    name: ClassVar[str] = "privacy"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("privacy",)
    Params = PrivacyParams
    params: PrivacyParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "privacy")
        if missing:
            return missing
        data = ctx.data("privacy") or {}
        cite = ctx.ids("privacy")
        if not data.get("chars"):
            return self.result(Status.UNKNOWN, confidence=0.0, evidence=cite, message="no text to assess")
        detectors = data.get("detectors") or {}
        counts = {name: int(info.get("count", 0) or 0) for name, info in detectors.items()}
        reported = data.get("density_per_10k")
        density = (
            float(reported) if reported is not None else round(sum(counts.values()) / float(data["chars"]) * 10_000, 3)
        )
        details = {
            "density_per_10k": density,
            "counts": counts,
            "ugc_signals": data.get("ugc_signals", []),
            "privacy_policy": data.get("privacy_policy"),
        }
        sensitive = [name for name in self.params.zero_tolerance if counts.get(name)]
        score = max(0.0, 1.0 - density / max(self.params.max_density, 0.001))
        if sensitive:
            return self.result(
                Status.FAIL,
                score=0.0,
                details=details,
                evidence=cite,
                message=f"sensitive identifiers found: {', '.join(sensitive)}",
            )
        if density > self.params.max_density:
            return self.result(
                Status.FAIL,
                score=0.0,
                details=details,
                evidence=cite,
                message=f"personal data density {density:.2f}/10k chars",
            )
        if self.params.require_privacy_policy and not data.get("privacy_policy"):
            return self.result(
                Status.WARN, score=score, details=details, evidence=cite, message="no privacy policy link found"
            )
        if density > self.params.warn_density:
            return self.result(
                Status.WARN,
                score=score,
                details=details,
                evidence=cite,
                message=f"personal data density {density:.2f}/10k chars",
            )
        if self.params.ugc_warn and data.get("ugc_signals"):
            return self.result(
                Status.WARN,
                score=min(score, 0.7),
                details=details,
                evidence=cite,
                message="user-generated content: " + "; ".join(data["ugc_signals"][:2]),
            )
        return self.result(
            Status.PASS,
            score=score,
            confidence=0.7,
            details=details,
            evidence=cite,
            message=f"low personal data density ({density:.2f}/10k chars)",
        )
