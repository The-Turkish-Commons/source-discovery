"""Licence: is the content offered under an acceptable licence?"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.plugins.criteria.overrides import (
    CriterionException,
    compile_exceptions,
    matching,
    referenced,
)
from source_discovery.verification.base import Criterion, CriterionContext

Outcome = Literal["pass", "warn", "fail", "unknown"]


class LicenseParams(Params):
    allowed_families: list[str] = Field(default_factory=lambda: ["public_domain", "permissive", "copyleft"])
    denied_families: list[str] = Field(default_factory=lambda: ["proprietary"])
    allowed: list[str] = Field(default_factory=list, description="Licence ids always accepted.")
    denied: list[str] = Field(default_factory=list, description="Licence ids always rejected.")
    require_attributes: dict[str, Any] = Field(
        default_factory=dict, description="Licence attributes that must match, e.g. {commercial_use: true}."
    )
    min_confidence: float = 0.5
    on_unknown: Outcome = "unknown"
    on_review: Outcome = "warn"
    on_conflict: Outcome = "warn"
    on_other: Outcome = Field(default="warn", description="Licence found but neither allowed nor denied.")
    use_declared: bool = True
    score: Literal["openness", "binary"] = "openness"
    exceptions: list[CriterionException] = Field(
        default_factory=list,
        description=(
            "Outcomes that replace the criterion's own when a condition holds, e.g. official works "
            "(FSEK art. 31) behind an 'all rights reserved' footer: "
            "{name, when, status: warn, applies_to: [fail, unknown], message}."
        ),
    )


class LicenseCriterion(Criterion):
    """Checks the primary licence against allowed/denied families and ids."""

    name: ClassVar[str] = "license"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("license",)
    Params = LicenseParams
    params: LicenseParams

    def setup(self) -> None:
        super().setup()
        self._exceptions = compile_exceptions(self.id, self.params.exceptions)

    def required_evidence(self) -> set[str]:
        return super().required_evidence() | referenced(getattr(self, "_exceptions", []), "evidence")

    def depends_on(self) -> set[str]:
        return super().depends_on() | referenced(getattr(self, "_exceptions", []), "criteria")

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        result = self._judge(ctx)
        exception = matching(self._exceptions, ctx, result.status)
        if exception is None:
            return result
        details = {
            **result.details,
            "exception": exception.name,
            "review": exception.review,
            "replaced": {"status": result.status.value, "message": result.message},
        }
        return self.result(
            exception.status,
            score=0.5 if exception.status in ("pass", "warn") else (0.0 if exception.status == "fail" else None),
            confidence=0.6,
            details=details,
            evidence=result.evidence,
            message=exception.message or f"exception applies: {exception.name} ({result.message})",
        )

    def _judge(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "license")
        if missing:
            return missing
        data = ctx.data("license") or {}
        cite = ctx.ids("license")
        candidates = [
            c for c in data.get("candidates", []) if self.params.use_declared or c.get("method") != "declared"
        ]
        primary = data.get("primary")
        if primary is not None and not self.params.use_declared and primary.get("method") == "declared":
            primary = max(candidates, key=lambda c: c.get("confidence", 0.0)) if candidates else None
        if primary is None:
            return self.result(
                self.params.on_unknown,
                score=0.0 if self.params.on_unknown == "fail" else None,
                confidence=0.5,
                evidence=cite,
                message="no licence statement found",
                details={"candidates": 0},
            )
        kb = ctx.knowledge.licenses
        license_id = primary["id"]
        definition = kb.get(license_id)
        family = primary.get("family") or (definition.family if definition else "unknown")
        openness = kb.openness(definition)
        details = {
            "license": license_id,
            "family": family,
            "method": primary.get("method"),
            "location": primary.get("location"),
            "openness": openness,
            "others": sorted({c["id"] for c in candidates if c["id"] != license_id}),
            "conflict": data.get("conflict", False),
        }
        score = openness if self.params.score == "openness" else None
        confidence = float(primary.get("confidence", 0.5))
        label = f"{license_id} ({family})"
        if license_id in self.params.denied or family in self.params.denied_families:
            return self.result(
                Status.FAIL,
                score=0.0,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=f"licence not acceptable: {label}",
            )
        accepted = license_id in self.params.allowed or family in self.params.allowed_families
        if accepted and self.params.require_attributes:
            attributes = primary.get("attributes") or {}
            mismatched = {
                k: attributes.get(k) for k, v in self.params.require_attributes.items() if attributes.get(k) != v
            }
            if mismatched:
                details["attribute_mismatch"] = mismatched
                return self.result(
                    Status.FAIL,
                    score=min(score or 0.0, 0.3),
                    confidence=confidence,
                    details=details,
                    evidence=cite,
                    message=f"licence {license_id} lacks required attributes: {sorted(mismatched)}",
                )
        if not accepted:
            return self.result(
                self.params.on_other,
                score=score,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=f"licence not in the allowed list: {label}",
            )
        if confidence < self.params.min_confidence:
            message = f"{label} found with low confidence ({primary.get('method')})"
            if primary.get("uploader_declared"):
                details["uploader_declared"] = True
                message = f"{label} stated by the uploader of the record, not necessarily the rights holder: verify"
            return self.result(
                Status.WARN,
                score=score,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=message,
            )
        if primary.get("review"):
            return self.result(
                self.params.on_review,
                score=score,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=f"{label} requires manual review",
            )
        if data.get("conflict"):
            return self.result(
                self.params.on_conflict,
                score=score,
                confidence=confidence * 0.8,
                details=details,
                evidence=cite,
                message=f"{label}; conflicting statements: {', '.join(details['others'][:4])}",
            )
        return self.result(
            Status.PASS,
            score=score if score is not None else 1.0,
            confidence=confidence,
            details=details,
            evidence=cite,
            message=f"{label} via {primary.get('method')}",
        )
