"""Availability: is the source reachable and does it answer successfully?"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.http.fetcher import TRANSIENT_ERROR_KINDS, TRANSIENT_STATUSES
from source_discovery.verification.base import Criterion, CriterionContext


class AvailabilityParams(Params):
    max_response_ms: int = 15_000
    offsite_redirect: Literal["pass", "warn", "fail"] = "warn"
    require_html: bool = False
    on_maintenance: Literal["unknown", "warn", "fail"] = Field(
        default="unknown",
        description=(
            "The landing page is a maintenance or 'coming soon' notice: by default the result is "
            "unknown and the source is verified again later, like a temporary failure."
        ),
    )
    on_parked: Literal["warn", "fail"] = Field(default="fail", description="The domain is parked or for sale.")
    on_transient: Literal["unknown", "warn", "fail"] = Field(
        default="unknown",
        description=(
            "Timeouts, connection failures, HTTP 5xx/429 and an unavailable robots.txt say nothing "
            "about the source: by default the result is unknown and the source is verified again "
            "after verification.retry_errors_after."
        ),
    )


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
        status = int(page.get("status") or 0)
        if page.get("error_kind") in TRANSIENT_ERROR_KINDS or (not page.get("error") and status in TRANSIENT_STATUSES):
            reason = page.get("error") or f"HTTP {status}"
            return self.result(
                self.params.on_transient,
                score=None if self.params.on_transient == "unknown" else 0.0,
                confidence=0.3,
                details={**details, "transient": True},
                evidence=cite,
                message=f"temporarily unreachable ({reason}); will be checked again",
            )
        if page.get("error"):
            return self.result(
                Status.FAIL, score=0.0, details=details, evidence=cite, message=f"unreachable: {page.get('error')}"
            )
        if not 200 <= status < 300:
            api = page.get("api") or {}
            if api.get("ok"):
                return self.result(
                    Status.PASS,
                    score=1.0,
                    confidence=0.8,
                    details={**details, "api": api},
                    evidence=cite,
                    message=(
                        f"available through the platform API (HTTP {api.get('status')}); "
                        f"its page refuses our crawler (HTTP {status})"
                    ),
                )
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
        if page.get("placeholder") == "parked":
            return self.result(
                self.params.on_parked,
                score=0.0,
                details={**details, "placeholder": "parked"},
                evidence=cite,
                message="parked domain: the page offers the domain for sale",
            )
        if page.get("placeholder") == "maintenance":
            return self.result(
                self.params.on_maintenance,
                score=None if self.params.on_maintenance == "unknown" else 0.3,
                confidence=0.5,
                details={**details, "placeholder": "maintenance", "transient": True},
                evidence=cite,
                message=f"the site shows a maintenance page ({page.get('title') or 'no title'}); will be checked again",
            )
        elapsed = int(page.get("elapsed_ms") or 0)
        if elapsed > self.params.max_response_ms:
            return self.result(
                Status.WARN, score=0.7, details=details, evidence=cite, message=f"slow response ({elapsed} ms)"
            )
        return self.result(
            Status.PASS, score=1.0, details=details, evidence=cite, message=f"HTTP {status} in {elapsed} ms"
        )
