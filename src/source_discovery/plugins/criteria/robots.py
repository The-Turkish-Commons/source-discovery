"""robots.txt: may our crawler fetch the source (RFC 9309)?"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from source_discovery.core.knowledge import product_token
from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Criterion, CriterionContext


class RobotsParams(Params):
    agent: str | None = Field(default=None, description="Defaults to http.robots_agent.")
    scope: Literal["source", "root"] = "source"
    unreachable: Literal["fail", "warn", "unknown"] = Field(
        default="unknown",
        description=(
            "robots.txt answered 5xx/429 or could not be fetched. RFC 9309 requires treating this as "
            "a complete disallow, so nothing is crawled, but it is not a refusal by the site: by "
            "default the result is unknown and the source is verified again later."
        ),
    )


class RobotsCriterion(Criterion):
    """Passes when robots.txt allows our crawler to fetch the source URL."""

    name: ClassVar[str] = "robots"
    version: ClassVar[str] = "1.0.0"
    requires: ClassVar[tuple[str, ...]] = ("robots",)
    Params = RobotsParams
    params: RobotsParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "robots")
        if missing:
            return missing
        data = ctx.data("robots") or {}
        cite = ctx.ids("robots")
        agent = self.params.agent or ctx.http.robots_agent
        details = {"mode": data.get("mode"), "status": data.get("status"), "agent": agent}
        mode = data.get("mode")
        if mode == "disallow_all":
            status = self.params.unreachable
            http_status = data.get("status")
            why = f"answered HTTP {http_status}" if http_status else "could not be fetched"
            return self.result(
                status,
                score=None if status == "unknown" else 0.0,
                confidence=0.3 if status == "unknown" else 0.8,
                details={**details, "transient": True, "warnings": data.get("warnings", [])[:3]},
                evidence=cite,
                message=f"robots.txt {why}: nothing was crawled (RFC 9309); will be checked again",
            )
        if mode == "allow_all":
            return self.result(
                Status.PASS,
                score=1.0,
                details=details,
                evidence=cite,
                message=(
                    f"robots.txt refused (HTTP {data.get('status')}): no restrictions (RFC 9309)"
                    if data.get("status") in (401, 403)
                    else f"no robots.txt (HTTP {data.get('status')}): no restrictions"
                ),
            )
        if product_token(agent) != product_token(str(data.get("agent", ""))):
            explicit = (data.get("ai_agents") or {}).get("explicit_groups", {})
            decision = explicit.get(agent)
            if decision is None and not (data.get("decision") or {}).get("explicit"):
                decision = data.get("decision")  # both agents fall back to the same group
            if decision is None:
                return self.result(
                    Status.UNKNOWN,
                    confidence=0.0,
                    details=details,
                    evidence=cite,
                    message=f"agent {agent!r} was not evaluated; add it to the robots probe",
                )
            allowed = bool(decision.get("allowed"))
            rule = decision.get("rule")
        else:
            allowed = bool(data.get("allowed") if self.params.scope == "source" else data.get("root_allowed"))
            rule = (data.get("decision") or {}).get("rule")
        details["rule"] = rule
        details["crawl_delay"] = data.get("crawl_delay")
        if allowed:
            return self.result(
                Status.PASS,
                score=1.0,
                details=details,
                evidence=cite,
                message=f"allowed for {agent}" + (f" ({rule})" if rule else ""),
            )
        return self.result(
            Status.FAIL, score=0.0, details=details, evidence=cite, message=f"disallowed for {agent} by '{rule}'"
        )
