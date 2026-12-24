"""Language: is the content (mostly) in one of the wanted languages?"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.core.languages import normalize_language
from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Criterion, CriterionContext


class LanguageParams(Params):
    languages: list[str] = Field(default_factory=lambda: ["en"])
    min_share: float = Field(default=0.5, ge=0.0, le=1.0)
    warn_share: float = Field(
        default=0.2, ge=0.0, le=1.0, description="Between warn_share and min_share the result is a warning."
    )
    min_chars: int = 200
    use_declared: bool = True
    catalog_kinds: list[str] = Field(
        default_factory=lambda: ["dataset", "collection", "document", "repository", "api", "file"],
        description=(
            "Kinds whose landing page describes the content instead of containing it (records on data "
            "platforms, archives and repositories): languages declared in their catalogue metadata take "
            "precedence over the language of the page text."
        ),
    )
    declared_match: Literal["any", "majority"] = Field(
        default="any",
        description=(
            "Catalogue declarations: 'any' passes when a wanted language is declared; 'majority' applies "
            "min_share / warn_share to the share of wanted languages among the declared ones."
        ),
    )
    on_insufficient_text: Literal["unknown", "warn", "fail"] = "unknown"


class LanguageCriterion(Criterion):
    """Passes when the wanted languages make up at least ``min_share`` of sampled text."""

    name: ClassVar[str] = "language"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("language",)
    Params = LanguageParams
    params: LanguageParams

    def setup(self) -> None:
        super().setup()
        self._wanted = {code for code in (normalize_language(x) for x in self.params.languages) if code}

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "language")
        if missing:
            return missing
        data = ctx.data("language") or {}
        cite = ctx.ids("language")
        wanted = self._wanted
        detected = data.get("detected", [])
        share = sum(item["share"] for item in detected if item["lang"] in wanted)
        claims = list(dict.fromkeys(data.get("declared_claims", [])))
        declared = list(dict.fromkeys([*data.get("declared", []), *claims]))
        declared_match = [code for code in declared if code in wanted]
        details: dict[str, Any] = {
            "wanted": sorted(wanted),
            "share": round(share, 4),
            "primary": data.get("primary"),
            "detected": detected[:5],
            "declared": declared[:10],
            "chars": data.get("chars", 0),
            "basis": "text",
        }
        if self.params.use_declared and claims and ctx.source.kind in self.params.catalog_kinds:
            return self._judge_catalogue(claims, details, cite)
        if int(data.get("chars") or 0) < self.params.min_chars:
            if self.params.use_declared and declared:
                return self.result(
                    Status.WARN if declared_match else Status.FAIL,
                    score=1.0 if declared_match else 0.0,
                    confidence=0.6,
                    details={**details, "basis": "declared"},
                    evidence=cite,
                    message=f"declared language(s): {', '.join(declared[:5])}",
                )
            return self.result(
                self.params.on_insufficient_text,
                confidence=0.2,
                details=details,
                evidence=cite,
                message="not enough text to detect the language",
            )
        confidence = 0.9 if (data.get("pages_detected") or 0) > 1 else 0.7
        if share >= self.params.min_share:
            return self.result(
                Status.PASS,
                score=share,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=f"{share:.0%} of sampled text in {', '.join(sorted(wanted))}",
            )
        if share >= self.params.warn_share:
            return self.result(
                Status.WARN,
                score=share,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=f"only {share:.0%} in {', '.join(sorted(wanted))}; primary language {data.get('primary')}",
            )
        return self.result(
            Status.FAIL,
            score=share,
            confidence=confidence,
            details=details,
            evidence=cite,
            message=f"primary language {data.get('primary')} ({share:.0%} wanted)",
        )

    def _judge_catalogue(self, claims: list[str], details: dict[str, Any], cite: list[str]) -> CriterionResult:
        """Judge a catalogue record by the languages its metadata declares (not by the platform's page)."""
        matched = [code for code in claims if code in self._wanted]
        share = len(matched) / len(claims)
        if self.params.declared_match == "majority":
            if share >= self.params.min_share:
                status = Status.PASS
            elif share >= self.params.warn_share:
                status = Status.WARN
            else:
                status = Status.FAIL
        else:
            status = Status.PASS if matched else Status.FAIL
        listed = ", ".join(claims[:6]) + ("…" if len(claims) > 6 else "")
        page = f"; page text: {details['primary']}" if details.get("primary") else ""
        return self.result(
            status,
            score=share,
            confidence=0.7,
            details={**details, "basis": "catalogue", "declared_share": round(share, 4)},
            evidence=cite,
            message=f"catalogue declares {listed} ({len(matched)} of {len(claims)} wanted){page}",
        )
