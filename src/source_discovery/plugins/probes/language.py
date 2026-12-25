"""Language probe: detects the language of sampled pages and collects declarations."""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.core.langdetect import detect_page_language, prose_text
from source_discovery.core.languages import normalize_language, normalize_languages
from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Probe, ProbeContext


class LanguageParams(Params):
    backend: Literal["auto", "builtin", "py3langid"] = "auto"
    min_chars: int = 100
    max_chars_per_page: int = 20_000
    sample_pages: int | None = Field(default=None, description="Defaults to verification.sample_pages.")
    candidates: list[str] = Field(default_factory=list, description="Restrict detection to these languages.")


class LanguageProbe(Probe):
    """Detects languages on the landing page and sampled internal pages."""

    name: ClassVar[str] = "language"
    provides: ClassVar[str] = "language"
    version: ClassVar[str] = "1.0.0"
    Params = LanguageParams
    params: LanguageParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        samples = await ctx.samples(self.params.sample_pages)
        meta = await ctx.require("html_meta")
        declared_ev = await ctx.require("declared")
        candidates = {c for c in (normalize_language(x) for x in self.params.candidates) if c} or None
        shares: dict[str, float] = {}
        per_page: list[dict[str, Any]] = []
        total_chars = 0
        confidence_sum = 0.0
        for sample in samples:
            text = prose_text(sample.text[: self.params.max_chars_per_page], min_chars=self.params.min_chars)
            if len(text.strip()) < self.params.min_chars:
                per_page.append({"url": sample.url, "language": None, "chars": len(text), "note": "too little text"})
                continue
            detection = detect_page_language(
                text, ctx.knowledge.stopwords, backend=self.params.backend, candidates=candidates
            )
            chars = len(text)
            entry: dict[str, Any] = {
                "url": sample.url,
                "language": detection.language,
                "confidence": round(detection.confidence, 3),
                "chars": chars,
                "method": detection.method,
            }
            if sample.ocr:
                entry["ocr"] = True  # read from scanned pages
            per_page.append(entry)
            if detection.language:
                weight = chars * max(detection.confidence, 0.1)
                shares[detection.language] = shares.get(detection.language, 0.0) + weight
                total_chars += chars
                confidence_sum += detection.confidence * chars
        total_weight = sum(shares.values())
        ordered = sorted(shares.items(), key=lambda item: -item[1]) if total_weight else []
        detected: list[dict[str, Any]] = [
            {"lang": lang, "share": round(weight / total_weight, 4)} for lang, weight in ordered
        ]

        declared: list[str] = []
        if meta is not None and not meta.is_error:
            declared.extend(normalize_languages(meta.data.get("languages", [])))
        declared_claims: list[str] = []
        if declared_ev is not None and not declared_ev.is_error:
            declared_claims = list(declared_ev.data.get("languages", []))
        primary = detected[0]["lang"] if detected else None
        declared_primary = declared[0] if declared else (declared_claims[0] if declared_claims else None)
        data: dict[str, Any] = {
            "detected": detected,
            "shares": {item["lang"]: item["share"] for item in detected},
            "primary": primary,
            "primary_share": detected[0]["share"] if detected else 0.0,
            "chars": total_chars,
            "pages": len(samples),
            "pages_detected": sum(1 for p in per_page if p.get("language")),
            "per_page": per_page,
            "declared": list(dict.fromkeys(declared)),
            "declared_claims": declared_claims,
            "declared_primary": declared_primary,
            "agreement": None if not (primary and declared_primary) else primary == declared_primary,
            "backend": self.params.backend,
            # Versions of the landing page in other languages (hreflang), and the one sampled.
            "alternates": sorted(ctx.scratch.get("alternates") or {}),
            "alternate_sampled": ctx.scratch.get("alternate_sampled"),
            "render": ctx.render_state(),
            "sitemap_sampled": ctx.scratch.get("sitemap_sampled", 0),
            "ocr_samples": sum(1 for s in samples if s.ocr),
            "scope": ctx.scope,
            "basis": "content" if any(s.kind == "content" for s in samples) else "pages",
        }
        confidence = (confidence_sum / total_chars) if total_chars else 0.0
        artifacts = [s.artifact for s in samples]
        derived = [e.id for e in (meta, declared_ev) if e is not None]
        return self.draft(
            ctx, data, artifacts=artifacts, derived_from=derived, confidence=confidence, method="heuristic"
        )
