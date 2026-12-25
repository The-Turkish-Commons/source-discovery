"""Usage rights: is the intended use (e.g. AI training, redistribution) permitted?

Combines the licence's attributes, the terms of use and AI opt-out results into one
decision per configured purpose. Exceptions (e.g. official works that are excluded
from copyright) can override the outcome or flag the source for legal review.
"""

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

DEFAULT_PURPOSE_ATTRIBUTES: dict[str, dict[str, Any]] = {
    "ai_training": {"open_definition": True},
    "redistribution": {"redistribution": True},
    "commercial": {"commercial_use": True},
    "derivatives": {"derivatives": True},
    "research": {},
}
DEFAULT_TERMS_FLAGS: dict[str, list[str]] = {
    "ai_training": ["prohibits_ai", "prohibits_scraping"],
    "redistribution": ["prohibits_reproduction"],
    "commercial": ["prohibits_commercial"],
    "derivatives": [],
    "research": [],
}


Exception_ = CriterionException  # kept for plugins that import the old name


class UsageRightsParams(Params):
    purposes: list[str] = Field(default_factory=lambda: ["ai_training"])
    purpose_attributes: dict[str, dict[str, Any]] = Field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_PURPOSE_ATTRIBUTES.items()}
    )
    terms_flags: dict[str, list[str]] = Field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_TERMS_FLAGS.items()}
    )
    use_terms: bool = True
    optout_criterion: str | None = Field(
        default="ai_optout", description="Criterion id whose failure forbids ai_training."
    )
    on_terms_restriction: Literal["fail", "warn"] = "warn"
    on_unknown_license: Literal["unknown", "warn", "fail"] = "unknown"
    min_license_confidence: float = Field(
        default=0.5,
        description=(
            "A licence found with less confidence (e.g. stated by the uploader of a record on an "
            "open platform) only gives a warning."
        ),
    )
    exceptions: list[CriterionException] = Field(default_factory=list)


class UsageRightsCriterion(Criterion):
    """Decides whether each configured purpose is permitted for the source."""

    name: ClassVar[str] = "usage_rights"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("license",)
    Params = UsageRightsParams
    params: UsageRightsParams

    def setup(self) -> None:
        super().setup()
        self._exceptions = compile_exceptions(self.id, self.params.exceptions)

    def required_evidence(self) -> set[str]:
        kinds = {"license"}
        if self.params.use_terms:
            kinds.add("terms")
        return kinds | referenced(getattr(self, "_exceptions", []), "evidence")

    def depends_on(self) -> set[str]:
        deps = {self.params.optout_criterion} if self.params.optout_criterion else set()
        return deps | referenced(getattr(self, "_exceptions", []), "criteria")

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "license")
        if missing:
            return missing
        license_data = ctx.data("license") or {}
        primary = license_data.get("primary")
        terms = ctx.data("terms") if self.params.use_terms else None
        cite = ctx.ids("license", "terms")
        decisions: dict[str, dict[str, Any]] = {}
        for purpose in self.params.purposes:
            decisions[purpose] = self._decide(ctx, purpose, primary, terms)

        statuses = [Status(d["status"]) for d in decisions.values()]
        overall = next(
            (s for s in (Status.FAIL, Status.UNKNOWN, Status.WARN) if s in statuses),
            Status.PASS,
        )
        exception = matching(self._exceptions, ctx, overall)
        if exception is not None:
            details = {"purposes": decisions, "exception": exception.name, "review": exception.review}
            return self.result(
                exception.status,
                score=0.5,
                confidence=0.6,
                details=details,
                evidence=cite,
                message=exception.message or f"exception applies: {exception.name}",
            )

        details = {"purposes": decisions}
        summary = "; ".join(f"{p}: {d['reason']}" for p, d in decisions.items())
        if Status.FAIL in statuses:
            return self.result(Status.FAIL, score=0.0, details=details, evidence=cite, message=summary)
        if Status.UNKNOWN in statuses:
            return self.result(Status.UNKNOWN, confidence=0.4, details=details, evidence=cite, message=summary)
        if Status.WARN in statuses:
            return self.result(Status.WARN, score=0.5, confidence=0.7, details=details, evidence=cite, message=summary)
        return self.result(Status.PASS, score=1.0, confidence=0.8, details=details, evidence=cite, message=summary)

    def _decide(
        self, ctx: CriterionContext, purpose: str, primary: dict[str, Any] | None, terms: dict[str, Any] | None
    ) -> dict[str, Any]:
        if purpose == "ai_training" and self.params.optout_criterion:
            optout = ctx.results.get(self.params.optout_criterion)
            if optout is not None and optout.status == Status.FAIL:
                return {"status": "fail", "reason": f"AI opt-out ({optout.message})"}
        if terms is not None:
            flags = [f for f in self.params.terms_flags.get(purpose, []) if terms.get(f)]
            if flags:
                # Say where the restriction is stated: a terms page, or the site's rules for
                # automated tools in its robots.txt comments or llms.txt.
                stated_in: dict[str, list[str]] = terms.get("stated_in") or {}
                where = [place for flag in flags for place in stated_in.get(flag, ["terms of use"])]
                stated = " and ".join(dict.fromkeys(where))
                return {"status": self.params.on_terms_restriction, "reason": f"{stated}: {', '.join(flags)}"}
        if primary is None:
            return {"status": self.params.on_unknown_license, "reason": "licence unknown"}
        required = self.params.purpose_attributes.get(purpose, {})
        attributes = primary.get("attributes") or {}
        lacking = [k for k, v in required.items() if attributes.get(k) != v]
        if lacking:
            return {"status": "fail", "reason": f"{primary['id']} does not grant {', '.join(lacking)}"}
        if primary.get("review"):
            return {"status": "warn", "reason": f"{primary['id']} needs review"}
        if float(primary.get("confidence", 1.0)) < self.params.min_license_confidence:
            who = "the uploader's statement" if primary.get("uploader_declared") else "a low-confidence finding"
            return {"status": "warn", "reason": f"{primary['id']} is only {who}: verify the rights"}
        conditions = [k for k in ("attribution", "share_alike") if attributes.get(k)]
        suffix = f" (conditions: {', '.join(conditions)})" if conditions else ""
        return {"status": "pass", "reason": f"permitted by {primary['id']}{suffix}"}
