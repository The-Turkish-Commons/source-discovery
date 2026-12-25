"""Freshness: how recently was the content updated?"""

from __future__ import annotations

import math
from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.config.schema import parse_duration
from source_discovery.core.dates import parse_any_datetime
from source_discovery.core.models import CriterionResult, Status, utcnow
from source_discovery.core.plugin import Params
from source_discovery.core.text import counted
from source_discovery.verification.base import Criterion, CriterionContext


class FreshnessParams(Params):
    max_age: str | float = Field(default="730d", description="Older than this is a warning (or failure).")
    half_life: str | float = Field(default="365d", description="Score halves every half_life.")
    on_stale: Literal["warn", "fail"] = "warn"
    on_unknown: Literal["unknown", "warn", "pass"] = "unknown"


def _seconds(value: str | float) -> float:
    return float(parse_duration(value)) if isinstance(value, str) else float(value)


class FreshnessCriterion(Criterion):
    """Uses the newest date from headers, metadata, sitemaps or claims."""

    name: ClassVar[str] = "freshness"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("page", "html_meta", "volume", "declared")
    Params = FreshnessParams
    params: FreshnessParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        candidates: list[tuple[str, Any]] = []
        page = ctx.data("page") or {}
        candidates.append(("last-modified header", (page.get("headers") or {}).get("last-modified")))
        meta = ctx.data("html_meta") or {}
        candidates.extend(("html metadata", value) for value in meta.get("dates", []))
        volume = ctx.data("volume") or {}
        candidates.append(("sitemap lastmod", volume.get("latest_lastmod")))
        declared = ctx.data("declared") or {}
        candidates.append(("declared", declared.get("updated")))
        now = utcnow()
        best = None
        for origin, value in candidates:
            parsed = parse_any_datetime(value)
            if parsed is None or parsed > now:
                continue
            if best is None or parsed > best[1]:
                best = (origin, parsed)
        cite = ctx.ids("page", "html_meta", "volume", "declared")
        if best is None:
            return self.result(
                self.params.on_unknown,
                score=0.5 if self.params.on_unknown != "unknown" else None,
                confidence=0.2,
                evidence=cite,
                message="no update date found",
            )
        age = (now - best[1]).total_seconds()
        half_life = max(_seconds(self.params.half_life), 1.0)
        score = math.pow(0.5, age / half_life)
        details = {"date": best[1].isoformat(), "origin": best[0], "age_days": round(age / 86400, 1)}
        message = f"updated {counted(round(age / 86400), 'day')} ago ({best[0]})"
        if age > _seconds(self.params.max_age):
            return self.result(
                self.params.on_stale,
                score=score,
                confidence=0.7,
                details=details,
                evidence=cite,
                message=f"stale: {message}",
            )
        return self.result(Status.PASS, score=score, confidence=0.7, details=details, evidence=cite, message=message)
