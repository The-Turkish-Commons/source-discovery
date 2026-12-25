"""Language: is the content (mostly) in one of the wanted languages?"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.core.languages import normalize_languages
from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.render import render_note
from source_discovery.verification.base import Criterion, CriterionContext


class LanguageParams(Params):
    languages: list[str] | None = Field(
        default=None,
        description=(
            "The wanted languages. Default: the profile's vars.languages, the languages pages are "
            "read in where a site offers a choice; without them, en."
        ),
    )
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
    separable_parts: bool = Field(
        default=True,
        description=(
            "A record whose part in a wanted language is published separately (e.g. a dataset "
            "configuration per language) passes whatever that part's share: it can be collected on "
            "its own. The volume criterion's 'languages' then counts only that part."
        ),
    )
    min_sized_share: float = Field(
        default=0.5,
        description=(
            "Sizes per language are used only when the parts named after languages make up at least "
            "this share of the record."
        ),
    )


class LanguageCriterion(Criterion):
    """Passes when the wanted languages make up at least ``min_share`` of sampled text."""

    name: ClassVar[str] = "language"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("language",)
    Params = LanguageParams
    params: LanguageParams

    def setup(self) -> None:
        super().setup()
        self._own = set(normalize_languages(self.params.languages))

    def wanted(self, ctx: CriterionContext) -> set[str]:
        """Its own languages, else the profile's (``vars.languages``), else English."""
        return self._own or set(normalize_languages(ctx.variables.get("languages"))) or {"en"}

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "language")
        if missing:
            return missing
        data = ctx.data("language") or {}
        cite = ctx.ids("language")
        wanted = self.wanted(ctx)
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
        enough_text = int(data.get("chars") or 0) >= self.params.min_chars
        if ctx.source.kind in self.params.catalog_kinds:
            # A record: sizes per language describe all of it; a content sample only part of it;
            # the catalogue's claims are the last resort (the platform's page text never counts).
            content = ctx.data("content") or {}
            sized = self._judge_sizes(content, details, cite + ctx.ids("content"), wanted)
            if sized is not None:
                return sized
            if self.params.use_declared and claims and not (data.get("basis") == "content" and enough_text):
                return self._judge_catalogue(claims, details, cite, wanted)
        if data.get("basis") == "content":
            details["basis"] = "content"
        if not enough_text:
            rendering = render_note(data.get("render"))
            note = f" ({rendering})" if rendering else ""
            if self.params.use_declared and declared:
                return self.result(
                    Status.WARN if declared_match else Status.FAIL,
                    score=1.0 if declared_match else 0.0,
                    confidence=0.6,
                    details={**details, "basis": "declared"},
                    evidence=cite,
                    message=f"declared language(s): {', '.join(declared[:5])}{note}",
                )
            return self.result(
                self.params.on_insufficient_text,
                confidence=0.2,
                details=details,
                evidence=cite,
                message=f"not enough text to detect the language{note}",
            )
        confidence = 0.9 if (data.get("pages_detected") or 0) > 1 else 0.7
        alternates = list(data.get("alternates") or [])
        notes: list[str] = []
        rendered = render_note(data.get("render"))
        if rendered and (data.get("render") or {}).get("rendered"):
            details["rendered"] = data["render"]["rendered"]
            notes.append(rendered)
        if len(alternates) > 1:
            # A multilingual site was sampled in the wanted language where it offers one.
            details["alternates"] = alternates
            notes.append(f"the site is published in {', '.join(alternates[:8])}{'…' if len(alternates) > 8 else ''}")
        volume = ctx.data("volume") or {}
        site_parts: dict[str, Any] = volume.get("by_language") or {} if volume.get("scope") == "site" else {}
        if site_parts:
            # How much of the site its wanted-language section is, by its sitemaps.
            site_share = sum(float(part.get("share") or 0) for code, part in site_parts.items() if code in wanted)
            details["site_share"] = round(site_share, 4)
            details["site_languages"] = list(site_parts)[:10]
            notes.append(f"{', '.join(sorted(wanted))}: {site_share:.0%} of its pages")
        suffix = f" ({'; '.join(notes)})" if notes else ""
        if share >= self.params.min_share:
            return self.result(
                Status.PASS,
                score=share,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=f"{share:.0%} of sampled text in {', '.join(sorted(wanted))}{suffix}",
            )
        if share >= self.params.warn_share:
            return self.result(
                Status.WARN,
                score=share,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=(
                    f"only {share:.0%} in {', '.join(sorted(wanted))}; primary language {data.get('primary')}{suffix}"
                ),
            )
        primary = data.get("primary")
        multilingual = len(claims) > 1 and any(code in wanted for code in claims)
        if (
            ctx.source.kind in self.params.catalog_kinds
            and multilingual
            and self.params.use_declared
            and primary not in (None, "zxx", "und")
        ):
            # A multilingual record: the sample (the start of a file) need not reach its part
            # in a wanted language. The catalogue decides, but the sample keeps it from passing.
            judged = self._judge_catalogue(claims, details, cite, wanted, page=False)
            status = Status.FAIL if judged.status == Status.FAIL else Status.WARN
            return self.result(
                status,
                score=judged.score,
                confidence=0.5,
                details=judged.details,
                evidence=cite,
                message=f"sampled text in {primary}, the rest unsampled: {judged.message}",
            )
        return self.result(
            Status.FAIL,
            score=share,
            confidence=confidence,
            details=details,
            evidence=cite,
            message=f"primary language {data.get('primary')} ({share:.0%} wanted)",
        )

    def _judge_sizes(
        self, content: dict[str, Any], details: dict[str, Any], cite: list[str], wanted: set[str]
    ) -> CriterionResult | None:
        """Judge a record by the size of its parts per language (e.g. dataset configurations)."""
        by_language: dict[str, Any] = content.get("by_language") or {}
        key = "bytes" if content.get("data_bytes") else "rows"
        total = float(content.get("data_bytes") or content.get("records") or 0)
        sizes = {lang: float(part.get(key) or 0) for lang, part in by_language.items()}
        named = sum(sizes.values())
        part = sum(size for lang, size in sizes.items() if lang in wanted)
        separate = sorted(
            config for lang, item in by_language.items() if lang in wanted for config in item.get("separate", [])
        )
        listed = ", ".join(sorted(lang for lang in sizes if lang in wanted))
        unit = "bytes" if key == "bytes" else "rows"
        if self.params.separable_parts and separate and part:
            # A part in a wanted language that can be collected on its own: whether the other
            # parts are sized or not, the record offers it.
            known = bool(total) and named >= self.params.min_sized_share * total
            share = min(1.0, part / total) if total else None
            of_record = f", {share:.1%} of the record" if share is not None and known else ""
            return self.result(
                Status.PASS,
                score=1.0,
                confidence=0.85,
                details={
                    **details,
                    "basis": "sizes",
                    "size_share": round(share, 4) if share is not None else None,
                    "sized_languages": len(sizes),
                    "parts": separate,
                },
                evidence=cite,
                message=(
                    f"{listed} published as separate part(s) {', '.join(separate[:3])}: {part:,.0f} {unit}"
                    f"{of_record} ({len(by_language)} languages)"
                ),
            )
        if not total or not part or named < self.params.min_sized_share * total:
            return None  # the wanted languages are not sized separately: use other evidence
        share = min(1.0, part / total)
        extra = {"basis": "sizes", "size_share": round(share, 4), "sized_languages": len(sizes), "parts": separate}
        status = Status.PASS
        if share < self.params.warn_share:
            status = Status.FAIL
        elif share < self.params.min_share:
            status = Status.WARN
        return self.result(
            status,
            score=share,
            confidence=0.8,
            details={**details, **extra},
            evidence=cite,
            message=f"{share:.0%} of the record's data is in {listed} ({len(sizes)} languages sized separately)",
        )

    def _judge_catalogue(
        self, claims: list[str], details: dict[str, Any], cite: list[str], wanted: set[str], *, page: bool = True
    ) -> CriterionResult:
        """Judge a catalogue record by the languages its metadata declares (not by the platform's page)."""
        matched = [code for code in claims if code in wanted]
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
        suffix = f"; page text: {details['primary']}" if page and details.get("primary") else ""
        return self.result(
            status,
            score=share,
            confidence=0.7,
            details={**details, "basis": "catalogue", "declared_share": round(share, 4)},
            evidence=cite,
            message=f"catalogue declares {listed} ({len(matched)} of {len(claims)} wanted){suffix}",
        )
