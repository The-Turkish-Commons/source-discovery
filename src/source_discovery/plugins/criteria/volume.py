"""Volume: is there enough content to be worth collecting?"""

from __future__ import annotations

import math
from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.config.schema import parse_size
from source_discovery.core.languages import normalize_languages
from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Criterion, CriterionContext


def _formats(data: dict[str, Any]) -> str:
    formats = data.get("unopened_formats") or []
    return f" ({', '.join(formats)})" if formats else ""


class VolumeParams(Params):
    metric: Literal["text_bytes", "pages", "tokens"] = "text_bytes"
    languages: list[str] = Field(
        default_factory=list,
        description=(
            "When a record's size is known per language (e.g. a multilingual dataset with one "
            "configuration per language), only the part in these languages counts."
        ),
    )
    min: float | str = Field(default="100KB", description="Below this the result is a failure.")
    target: float | str = Field(default="1GB", description="Score reaches 1.0 at this volume.")
    on_unknown: Literal["unknown", "warn", "pass"] = "unknown"
    tokens_per_byte: float = 0.25


def _value(value: float | str) -> float:
    return float(parse_size(value)) if isinstance(value, str) else float(value)


class VolumeCriterion(Criterion):
    """Scores the estimated volume on a logarithmic scale between ``min`` and ``target``."""

    name: ClassVar[str] = "volume"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("volume",)
    Params = VolumeParams
    params: VolumeParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "volume")
        if missing:
            return missing
        data = ctx.data("volume") or {}
        cite = ctx.ids("volume")
        if self.params.metric == "pages":
            value = data.get("estimated_pages") or data.get("declared_records")
            minimum, target = float(self.params.min), float(self.params.target)
        elif self.params.metric == "tokens":
            value = data.get("estimated_tokens")
            minimum, target = float(self.params.min), float(self.params.target)
        else:
            if data.get("scope") == "record":
                # Declared sizes include binary files; once the files are sorted they are not used.
                declared = None if data.get("files_classified") else data.get("declared_bytes")
                value = data.get("text_bytes") or data.get("data_bytes") or declared
            else:
                value = data.get("declared_bytes") or data.get("estimated_text_bytes")
            minimum, target = _value(self.params.min), _value(self.params.target)
        details: dict[str, Any] = {
            "metric": self.params.metric,
            "value": value,
            "min": minimum,
            "target": target,
            "scope": data.get("scope"),
            "basis": data.get("basis"),
            "sitemap_urls": data.get("sitemap_estimated_urls"),
            "declared_bytes": data.get("declared_bytes"),
            "platform": (data.get("platform") or {}).get("platform"),
        }
        suffix = ""
        by_language = data.get("by_language") or {}
        wanted = set(normalize_languages(self.params.languages))
        if wanted and by_language and self.params.metric != "pages":
            part = sum(int(v.get("bytes") or 0) for k, v in by_language.items() if k in wanted)
            if part:
                details.update({"total": value, "languages": sorted(wanted)})
                suffix = f" in {', '.join(sorted(wanted))} (of {float(value or 0):,.0f})"
                value = part * self.params.tokens_per_byte if self.params.metric == "tokens" else part
                details["value"] = value
        if data.get("scope") == "record" and data.get("no_text"):
            formats = ", ".join(data.get("other_formats") or []) or "unknown formats"
            files = int(data.get("files") or 0)
            plural = "file" if files == 1 else "files"
            return self.result(
                Status.FAIL,
                score=0.0,
                confidence=0.8,
                details={**details, "value": 0, "no_text": True, "formats": data.get("other_formats") or []},
                evidence=cite,
                message=f"no text: none of the record's {files:,} {plural} holds text ({formats})",
            )
        record = data.get("scope") == "record"
        contained = data.get("contained_text_bytes") if record else None
        scanned = data.get("scanned_bytes") if record else None
        ocr = (data.get("ocr") or {}) if record else {}
        for key in ("plain_text_bytes", "contained_text_bytes", "scanned_bytes", "unopened_bytes", "ocr_bytes"):
            if record and data.get(key) is not None:
                details[key] = data[key]
        if ocr:
            details["ocr"] = ocr
        if record and data.get("text_estimated"):
            details["estimated"] = True
        if not value:
            unopened = data.get("unopened_bytes")
            if scanned and not unopened:
                why = f": {ocr['note']}" if ocr.get("note") else ""
                message = f"no text layer: {float(scanned):,.0f} bytes of scanned documents (text needs OCR{why})"
            elif ocr.get("pages") and not unopened:
                languages = f" ({ocr['languages']})" if ocr.get("languages") else ""
                message = f"no text found: OCR{languages} read nothing on {int(ocr['pages']):,} scanned pages"
            elif unopened:
                opened = "no text found; " if contained is not None else "no plain-text files; "
                message = f"{opened}{float(unopened):,.0f} bytes in archives, documents and tables were not opened"
                message += _formats(data)
            else:
                message = "volume could not be estimated"
            return self.result(
                self.params.on_unknown,
                score=0.5 if self.params.on_unknown != "unknown" else None,
                confidence=0.2,
                details=details,
                evidence=cite,
                message=message,
            )
        value = float(value)
        low, high = math.log10(max(minimum, 1.0)), math.log10(max(target, minimum + 1.0))
        score = (math.log10(max(value, 1.0)) - low) / (high - low) if high > low else 1.0
        score = max(0.0, min(1.0, score))
        confidence = 0.8 if (data.get("declared_bytes") or data.get("scope") == "record") else 0.5
        pretty = f"{value:,.0f} {self.params.metric}{suffix}"
        if contained and self.params.metric != "pages":
            how = "extrapolated from the opened ones" if data.get("text_estimated") else "counted"
            read = ""
            if data.get("ocr_bytes"):
                rated = ocr.get("confidence")
                sure = f", mean confidence {float(rated):.0f}%" if rated is not None else ""
                read = f"; {float(data['ocr_bytes']):,.0f} read from scanned pages by OCR{sure}"
            pretty += f" ({float(contained):,.0f} of them in archives and documents, {how}{read})"
        listed = data.get("sitemap_estimated_urls")
        if value < minimum and data.get("incomplete"):
            # News sitemaps and very short sitemaps usually list only part of a site.
            details["incomplete"] = True
            return self.result(
                self.params.on_unknown,
                score=0.5 if self.params.on_unknown != "unknown" else None,
                confidence=0.3,
                details=details,
                evidence=cite,
                message=f"at least {pretty}: the sitemaps list only {listed} page{'' if listed == 1 else 's'}",
            )
        unopened = data.get("unopened_bytes") if data.get("scope") == "record" else None
        if value < minimum and unopened and value + unopened >= minimum:
            # Only the record's plain-text files were measured; its archives may hold the rest.
            details.update({"incomplete": True, "unopened_bytes": unopened})
            return self.result(
                self.params.on_unknown,
                score=0.5 if self.params.on_unknown != "unknown" else None,
                confidence=0.3,
                details=details,
                evidence=cite,
                message=(
                    f"at least {pretty}; {float(unopened):,.0f} bytes in archives, documents and tables "
                    f"were not opened{_formats(data)}"
                ),
            )
        if value < minimum:
            return self.result(
                Status.FAIL,
                score=0.0,
                confidence=confidence,
                details=details,
                evidence=cite,
                message=f"too small: {pretty}",
            )
        return self.result(
            Status.PASS,
            score=score,
            confidence=confidence,
            details=details,
            evidence=cite,
            message=f"estimated {pretty}",
        )
