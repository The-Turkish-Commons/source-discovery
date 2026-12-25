"""SearXNG discoverer: web search through a self-hosted SearXNG instance (opt-in).

Public instances usually forbid automated JSON queries; run your own instance
(it is free and runs on the same VPS) and enable the JSON output format.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.errors import FetchError
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import is_http_url, site_root
from source_discovery.discovery.base import Discoverer, DiscoveryContext


class SearxngParams(Params):
    base_url: str = Field(description="Your SearXNG instance, e.g. http://127.0.0.1:8888")
    queries: list[str] = Field(default_factory=list)
    language: str | None = None
    categories: str = "general"
    pages: int = Field(default=1, ge=1, le=10)
    time_range: str | None = None
    emit: str = Field(default="site", pattern="^(site|url)$")


class SearxngDiscoverer(Discoverer):
    """Runs search queries and emits result URLs or their sites."""

    name: ClassVar[str] = "searxng"
    version: ClassVar[str] = "1.0.0"
    Params = SearxngParams
    params: SearxngParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        endpoint = f"{self.params.base_url.rstrip('/')}/search"
        rank = 0
        queries = list(self.params.queries)
        for index, query in enumerate(queries):
            if ctx.unavailable(queries[index:]):
                return
            for page in range(1, self.params.pages + 1):
                params: dict[str, Any] = {
                    "q": query,
                    "format": "json",
                    "pageno": page,
                    "categories": self.params.categories,
                }
                if self.params.language:
                    params["language"] = self.params.language
                if self.params.time_range:
                    params["time_range"] = self.params.time_range
                try:
                    data = await ctx.get_json(endpoint, params=params)
                except FetchError as exc:  # one query refused (rate limit, engine error): the others go on
                    ctx.failed(repr(query), exc)
                    break
                ctx.succeeded()
                results = (data or {}).get("results") or []
                if not results:
                    break
                for item in results:
                    url = item.get("url") if isinstance(item, dict) else None
                    if not isinstance(url, str) or not is_http_url(url):
                        continue
                    rank += 1
                    target = site_root(url) if self.params.emit == "site" else url
                    yield ctx.candidate(
                        target,
                        kind=SourceKind.WEBSITE if self.params.emit == "site" else SourceKind.DOCUMENT,
                        title=item.get("title"),
                        description=item.get("content"),
                        metadata={"search_engines": item.get("engines")},
                        query=query,
                        rank=rank,
                        priority_hint=max(0.0, 0.6 - 0.01 * rank),
                    )
