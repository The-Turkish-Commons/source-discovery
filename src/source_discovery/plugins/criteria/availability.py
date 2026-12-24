"""Availability: is the source reachable and does it answer successfully?"""

from __future__ import annotations

from typing import ClassVar, Literal

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Criterion, CriterionContext


class AvailabilityParams(Params):
    max_response_ms: int = 15_000
    offsite_redirect: Literal["pass", "warn", "fail"] = "warn"
    require_html: bool = False


class AvailabilityCriterion(Criterion):
    """Passes when the landing page answers with HTTP 2xx."""

    name: ClassVar[str] = "availability"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("page",)
    Params = AvailabilityParams
    params: AvailabilityParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "page")
        if missing:
            return missing
        page = ctx.data("page") or {}
        cite = ctx.ids("page")
        details = {k: page.get(k) for k in ("status", "final_url", "elapsed_ms", "error_kind", "redirects")}
        if page.get("blocked_by_robots"):
            return self.result(
                Status.UNKNOWN,
                confidence=0.5,
                details=details,
                evidence=cite,
                message="not fetched: disallowed by robots.txt",
            )
        if page.get("error"):
            return self.result(
                Status.FAIL, score=0.0, details=details, evidence=cite, message=f"unreachable: {page.get('error')}"
            )
        status = int(page.get("status") or 0)
        if not 200 <= status < 300:
            return self.result(Status.FAIL, score=0.0, details=details, evidence=cite, message=f"HTTP {status}")
        if self.params.require_html and not page.get("is_html"):
            return self.result(
                Status.FAIL,
                score=0.2,
                details=details,
                evidence=cite,
                message=f"not an HTML page ({page.get('media_type')})",
            )
        if page.get("redirected_offsite") and self.params.offsite_redirect != "pass":
            return self.result(
                self.params.offsite_redirect,
                score=0.5,
                details=details,
                evidence=cite,
                message=f"redirects to another site: {page.get('final_url')}",
            )
        elapsed = int(page.get("elapsed_ms") or 0)
        if elapsed > self.params.max_response_ms:
            return self.result(
                Status.WARN, score=0.7, details=details, evidence=cite, message=f"slow response ({elapsed} ms)"
            )
        return self.result(
            Status.PASS, score=1.0, details=details, evidence=cite, message=f"HTTP {status} in {elapsed} ms"
        )
