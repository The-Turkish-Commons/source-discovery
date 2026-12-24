"""robots.txt probe: crawl permission, AI crawler blocks and preference extensions."""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Probe, ProbeContext


class RobotsParams(Params):
    categories: list[str] | None = Field(
        default=None, description="AI agent categories to check (default: all in the catalogue)."
    )
    agents: list[str] = Field(default_factory=list, description="Additional user-agent tokens to check.")
    max_lines: int = 50


class RobotsProbe(Probe):
    """Fetches robots.txt (RFC 9309) and evaluates it for our crawler and known AI agents."""

    name: ClassVar[str] = "robots"
    provides: ClassVar[str] = "robots"
    version: ClassVar[str] = "1.0.0"
    Params = RobotsParams
    params: RobotsParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        fetched = await ctx.fetcher.robots(ctx.source.uri)
        robots, result = fetched.robots, fetched.result
        artifact = None
        if result is not None and result.ok and result.content:
            artifact = ctx.archive(result.content, media_type=result.media_type or "text/plain", url=result.final_url)
        our_agent = ctx.http.robots_agent
        source_decision = robots.decide(our_agent, ctx.source.uri)
        root_decision = robots.decide(our_agent, "/")
        catalog = ctx.knowledge.agents
        tokens = catalog.tokens(self.params.categories, include=self.params.agents)

        blocked: list[str] = []
        explicit_blocked: list[str] = []
        explicit_agents: dict[str, Any] = {}
        by_category: dict[str, dict[str, int]] = {}
        for token in tokens:
            decision = robots.decide(token, ctx.source.uri)
            info = catalog.get(token)
            categories = info.categories if info else ["custom"]
            for category in categories:
                bucket = by_category.setdefault(category, {"checked": 0, "blocked": 0, "explicit": 0})
                bucket["checked"] += 1
                if not decision.allowed:
                    bucket["blocked"] += 1
                    if decision.explicit:
                        bucket["explicit"] += 1
            if not decision.allowed:
                blocked.append(token)
                if decision.explicit:
                    explicit_blocked.append(token)
            if decision.explicit:
                explicit_agents[token] = decision.to_dict()

        policy_tokens: dict[str, Any] = {}
        for token in catalog.policy_tokens:
            present = robots.has_group_for(token)
            decision = robots.decide(token, ctx.source.uri)
            policy_tokens[token] = {
                "present": present,
                "allowed": decision.allowed if present else None,
                "rule": str(decision.rule) if decision.rule else None,
            }

        usage, usage_lines = robots.content_usage(our_agent, ctx.source.uri)
        signals, signal_lines = robots.content_signals(our_agent, ctx.source.uri)
        all_usage = [{"agents": g.agents, **item.to_dict()} for g in robots.groups for item in g.content_usage]
        all_signals = [{"agents": g.agents, **item.to_dict()} for g in robots.groups for item in g.content_signals]
        wildcard = robots.decide("*", "/")
        data: dict[str, Any] = {
            "url": robots.url,
            "status": robots.status,
            "mode": robots.mode,
            "fetched": bool(result is not None and result.ok),
            "bytes": robots.size,
            "groups": len(robots.groups),
            "warnings": robots.warnings[:20],
            "sitemaps": robots.sitemaps[:100],
            "licenses": robots.licenses[:10],
            "agent": our_agent,
            "allowed": source_decision.allowed,
            "root_allowed": root_decision.allowed,
            "decision": source_decision.to_dict(),
            "crawl_delay": robots.crawl_delay(our_agent),
            "wildcard_disallows_all": robots.mode == "parsed"
            and not wildcard.allowed
            and wildcard.matched_agent == "*",
            "ai_agents": {
                "checked": len(tokens),
                "blocked": blocked,
                "blocked_count": len(blocked),
                "explicitly_blocked": explicit_blocked,
                "by_category": by_category,
                "explicit_groups": explicit_agents,
            },
            "policy_tokens": policy_tokens,
            "content_usage": {
                "effective": usage,
                "matched": [line.to_dict() for line in usage_lines],
                "lines": all_usage[: self.params.max_lines],
            },
            "content_signals": {
                "effective": signals,
                "matched": [line.to_dict() for line in signal_lines],
                "lines": all_signals[: self.params.max_lines],
            },
            "extensions": sorted(robots.extensions)[:20],
        }
        confidence = 1.0 if robots.mode == "parsed" else 0.8
        return self.draft(ctx, data, subject=robots.url or ctx.source.uri, artifacts=[artifact], confidence=confidence)
