"""Outlinks discoverer: follows links from already well-ranked sources to new sites."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import ClassVar

from pydantic import Field

from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_matches, is_http_url, registrable_domain
from source_discovery.discovery.base import Discoverer, DiscoveryContext

DEFAULT_EXCLUDE = [
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
    "linkedin.com",
    "tiktok.com",
    "pinterest.com",
    "whatsapp.com",
    "t.me",
    "telegram.org",
    "google.com",
    "goo.gl",
    "apple.com",
    "microsoft.com",
    "play.google.com",
    "apps.apple.com",
    "bit.ly",
    "addthis.com",
    "sharethis.com",
    "doubleclick.net",
    "googletagmanager.com",
    "cloudflare.com",
    "w3.org",
    "creativecommons.org",
    "wordpress.org",
    "wordpress.com",
    "github.com",
    "gravatar.com",
]


class OutlinksParams(Params):
    min_score: float = Field(default=60.0, description="Only follow sources scored at least this.")
    max_sources: int = 200
    max_per_source: int = 30
    include: list[str] = Field(default_factory=list, description="Host patterns to keep (empty: all).")
    exclude: list[str] = Field(default_factory=lambda: list(DEFAULT_EXCLUDE))
    decay: float = Field(default=0.5, ge=0.0, le=1.0, description="Hint = parent score/100 × decay.")


def _matches(host: str, pattern: str) -> bool:
    if pattern.startswith("re:"):
        return re.search(pattern[3:], host) is not None
    return host_matches(host, pattern)


class OutlinksDiscoverer(Discoverer):
    """Emits external sites linked from high-priority sources (snowball sampling)."""

    name: ClassVar[str] = "outlinks"
    version: ClassVar[str] = "1.0.0"
    Params = OutlinksParams
    params: OutlinksParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        if ctx.store is None:
            return
        priorities = ctx.catalog.priorities()
        parents = sorted(
            (p for p in priorities.values() if not p.excluded and p.score >= self.params.min_score),
            key=lambda p: -p.score,
        )[: self.params.max_sources]
        suffixes = ctx.knowledge.public_suffixes
        known = {registrable_domain(h, suffixes) for h in ctx.catalog.known_hosts()}
        emitted: set[str] = set()
        rank = 0
        for parent in parents:
            evidence = ctx.store.latest(parent.source_id, ["page"]).get("page")
            if evidence is None or evidence.is_error:
                continue
            count = 0
            for url in evidence.data.get("external_links", []):
                if not isinstance(url, str) or not is_http_url(url):
                    continue
                host = url.split("/")[2].split(":")[0].lower()
                domain = registrable_domain(host, suffixes)
                if domain in known or domain in emitted:
                    continue
                if any(_matches(host, p) for p in self.params.exclude):
                    continue
                if self.params.include and not any(_matches(host, p) for p in self.params.include):
                    continue
                emitted.add(domain)
                count += 1
                rank += 1
                ctx.last_url, ctx.last_artifact = evidence.subject, None
                yield ctx.candidate(
                    f"https://{host}/",
                    kind=SourceKind.WEBSITE,
                    query=f"outlinks of {parent.source_id}",
                    rank=rank,
                    metadata={"linked_from": parent.source_id},
                    priority_hint=parent.score / 100 * self.params.decay,
                )
                if count >= self.params.max_per_source:
                    break
