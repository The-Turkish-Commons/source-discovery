"""Hugging Face Hub discoverer: datasets (or models) via the public Hub API."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.core.errors import FetchError
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.plugins.discoverers._util import as_list, log_hint

_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?')


class HuggingFaceParams(Params):
    endpoint: str = "https://huggingface.co/api"
    repo_type: Literal["datasets", "models", "spaces"] = "datasets"
    search: str | None = None
    filters: list[str] = Field(default_factory=list, description="Hub tags, e.g. 'language:tr', 'license:cc-by-4.0'.")
    author: str | None = None
    sort: str = "downloads"
    page_size: int = Field(default=100, ge=1, le=1000)
    max_results: int = 1000
    skip_gated: bool = False


def tags_with(tags: list[str], prefix: str) -> list[str]:
    return [t.split(":", 1)[1] for t in tags if isinstance(t, str) and t.startswith(prefix + ":")]


def item_claims(item: dict[str, Any]) -> dict[str, Any]:
    tags = [t for t in item.get("tags") or [] if isinstance(t, str)]
    card = item.get("cardData") or {}
    licenses = tags_with(tags, "license") or as_list(card.get("license"))
    languages = tags_with(tags, "language") or as_list(card.get("language"))
    sizes = tags_with(tags, "size_categories")
    return {
        "license": licenses[0] if len(licenses) == 1 else None,
        "licenses": licenses if len(licenses) > 1 else None,
        "languages": languages,
        "updated": item.get("lastModified"),
        "downloads": item.get("downloads"),
        "likes": item.get("likes"),
        "gated": bool(item.get("gated")),
        "size_category": sizes[0] if sizes else None,
        "formats": tags_with(tags, "format"),
        "task_categories": tags_with(tags, "task_categories")[:10],
        "publisher": item.get("author"),
    }


class HuggingFaceDiscoverer(Discoverer):
    """Lists Hub repositories matching tags/search and emits their pages."""

    name: ClassVar[str] = "huggingface"
    version: ClassVar[str] = "1.0.0"
    Params = HuggingFaceParams
    params: HuggingFaceParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        limit = min(self.params.max_results, ctx.limit)
        url: str | None = f"{self.params.endpoint.rstrip('/')}/{self.params.repo_type}"
        first: list[tuple[str, Any]] = [
            ("limit", self.params.page_size),
            ("full", "true"),
            ("sort", self.params.sort),
            ("direction", "-1"),
        ]
        if self.params.search:
            first.append(("search", self.params.search))
        if self.params.author:
            first.append(("author", self.params.author))
        first.extend(("filter", f) for f in self.params.filters)
        params: list[tuple[str, Any]] | None = first
        query = " ".join([self.params.search or "", *self.params.filters]).strip()
        prefix = {"datasets": "datasets/", "models": "", "spaces": "spaces/"}[self.params.repo_type]
        kind = {"datasets": SourceKind.DATASET, "models": SourceKind.OTHER, "spaces": SourceKind.OTHER}[
            self.params.repo_type
        ]
        seen = 0
        while url and seen < limit:
            result = await ctx.get(url, params=params, max_bytes=50_000_000)
            if not result.ok:
                raise FetchError(f"{result.final_url}: {result.error or f'HTTP {result.status}'}")
            items = result.json()
            if not isinstance(items, list) or not items:
                return
            for item in items:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                if item.get("private") or item.get("disabled"):
                    continue
                if self.params.skip_gated and item.get("gated"):
                    continue
                seen += 1
                claims = item_claims(item)
                yield ctx.candidate(
                    f"https://huggingface.co/{prefix}{item['id']}",
                    kind=kind,
                    title=item["id"],
                    description=(item.get("cardData") or {}).get("pretty_name"),
                    metadata=claims,
                    query=query,
                    rank=seen,
                    priority_hint=log_hint(item.get("downloads"), 100_000),
                )
                if seen >= limit:
                    return
            link = result.header("link") or ""
            match = _NEXT.search(link)
            url, params = (match.group(1), None) if match else (None, None)
