"""Common Crawl discoverer: finds hosts in the free Common Crawl URL index (CDX API).

Pages are aggregated per host; the share of pages in the wanted language and the
number of captured pages become the candidate's priority hint.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.errors import FetchError
from source_discovery.core.languages import normalize_languages, to_iso639_3
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_of, site_root
from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.plugins.discoverers._util import log_hint


class CommonCrawlParams(Params):
    patterns: list[str] = Field(default_factory=list, description="URL patterns, e.g. '*.gov.tr' or 'example.org/*'.")
    collection: str = Field(default="latest", description="Index id such as CC-MAIN-2025-08, or 'latest'.")
    index_server: str = "https://index.commoncrawl.org"
    language: str | None = Field(default=None, description="Keep captures whose detected languages include this.")
    filters: list[str] = Field(default_factory=lambda: ["=status:200", "~mime:html"])
    records_per_pattern: int = 5000
    max_pages: int = 1
    min_pages_per_host: int = 3
    emit: str = Field(default="host", pattern="^(host|url)$")


class CommonCrawlDiscoverer(Discoverer):
    """Queries the Common Crawl CDX index and emits hosts (or URLs)."""

    name: ClassVar[str] = "commoncrawl"
    version: ClassVar[str] = "1.0.0"
    Params = CommonCrawlParams
    params: CommonCrawlParams

    async def collection_id(self, ctx: DiscoveryContext) -> str:
        if self.params.collection != "latest":
            return self.params.collection
        info = await ctx.get_json(f"{self.params.index_server.rstrip('/')}/collinfo.json")
        if not isinstance(info, list) or not info:
            raise FetchError("collinfo.json returned no collections")
        return str(info[0]["id"])

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        collection = await self.collection_id(ctx)
        endpoint = f"{self.params.index_server.rstrip('/')}/{collection}-index"
        language3 = to_iso639_3(self.params.language) if self.params.language else None
        filters = list(self.params.filters)
        hosts: dict[str, dict[str, Any]] = {}
        emitted = 0
        patterns = list(self.params.patterns)
        for index, pattern in enumerate(patterns):
            if ctx.unavailable(patterns[index:]):
                break
            for page in range(self.params.max_pages):
                params: list[tuple[str, Any]] = [
                    ("url", pattern),
                    ("output", "json"),
                    ("limit", self.params.records_per_pattern),
                    ("fl", "url,status,mime,languages,timestamp"),
                ]
                if self.params.max_pages > 1:
                    params.append(("page", page))
                params.extend(("filter", f) for f in filters)
                result = await ctx.get(endpoint, params=params, max_bytes=100_000_000)
                if not result.ok:
                    if result.status in (400, 404):  # past the last page / no captures
                        break
                    # The index server is often overloaded (504): the other patterns are still tried.
                    ctx.failed(pattern, f"{result.final_url}: {result.error or f'HTTP {result.status}'}")
                    break
                ctx.succeeded()
                lines = result.text().splitlines()
                if not lines:
                    break
                for line in lines:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    url = record.get("url")
                    if not isinstance(url, str):
                        continue
                    languages = [code.strip() for code in str(record.get("languages") or "").split(",") if code]
                    if self.params.emit == "url":
                        if language3 and language3 not in languages:
                            continue
                        yield ctx.candidate(
                            url,
                            kind=SourceKind.DOCUMENT,
                            query=f"{collection} {pattern}",
                            metadata={
                                "languages": normalize_languages(languages),
                                "cc_timestamp": record.get("timestamp"),
                            },
                        )
                        emitted += 1
                        if emitted >= ctx.limit:
                            return
                        continue
                    host = host_of(url)
                    entry = hosts.setdefault(
                        host, {"pages": 0, "wanted": 0, "languages": {}, "url": url, "pattern": pattern}
                    )
                    entry["pages"] += 1
                    if language3 and language3 in languages[:1]:
                        entry["wanted"] += 1
                    for code in languages[:1]:
                        entry["languages"][code] = entry["languages"].get(code, 0) + 1
        if self.params.emit == "url":
            return
        ranked = sorted(hosts.items(), key=lambda item: (-item[1]["wanted"], -item[1]["pages"], item[0]))
        for rank, (_host, entry) in enumerate(ranked, start=1):
            if entry["pages"] < self.params.min_pages_per_host:
                continue
            share = entry["wanted"] / entry["pages"] if language3 else None
            if language3 and not entry["wanted"]:
                continue
            top = sorted(entry["languages"].items(), key=lambda item: -item[1])[:5]
            metadata = {
                "cc_collection": collection,
                "cc_pages": entry["pages"],
                "cc_language_share": round(share, 3) if share is not None else None,
                "languages": normalize_languages([code for code, _ in top]),
            }
            hint = log_hint(entry["pages"], 1000) * (share if share is not None else 1.0)
            yield ctx.candidate(
                site_root(entry["url"]),
                kind=SourceKind.WEBSITE,
                metadata=metadata,
                query=f"{collection} {entry['pattern']}",
                rank=rank,
                priority_hint=hint,
            )
