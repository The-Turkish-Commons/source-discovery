"""Common Crawl discoverer: finds hosts in the free Common Crawl URL index (CDX API).

The index of a pattern such as ``*.gov.tr`` is read a page at a time: ``showNumPages`` says how
many pages it has, and ``page=N`` reads one, a block of some 3,000 captures. The index server is
slow (some 25 s for any answer late in 2026) and its gateway gives up after 30 s (HTTP 504): a
query for thousands of captures at once is not answered in that time. The index is in the
alphabetical order of host names, so up to ``max_pages`` pages spread over all of a pattern's
pages are read, the middle one first: the hosts found are not only those whose names come first,
wherever ``records_per_pattern`` ends the reading. A page none of whose captures passes the
filters is answered 404: the reading goes on.

A page that fails is skipped with a warning. When the number of a pattern's pages is not known,
when more than half of its pages were not read, or when two failures in a row have the index
server taken for down, that is an error, which has the discovery done again later.

Pages are aggregated per host; the share of pages in the wanted language and the
number of captured pages become the candidate's priority hint.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.errors import FetchError
from source_discovery.core.languages import normalize_languages, to_iso639_3
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_of, site_root
from source_discovery.discovery.base import Discoverer, DiscoveryContext, failure
from source_discovery.http.fetcher import FetchResult
from source_discovery.plugins.discoverers._util import log_hint

FIELDS = "url,status,mime,languages,timestamp"
MAX_RESPONSE_BYTES = 100_000_000


def spread(total: int, wanted: int) -> list[int]:
    """Up to *wanted* of the page numbers ``0 … total-1``, evenly spread, in an order whose every
    beginning is spread too (the middle one, then the quarters …): the reading may stop anywhere."""
    if total <= 0 or wanted <= 0:
        return []
    chosen = list(range(total)) if total <= wanted else [i * total // wanted for i in range(wanted)]
    order: list[int] = []
    ranges = deque([(0, len(chosen))])
    while ranges:
        start, end = ranges.popleft()
        if start < end:
            middle = (start + end) // 2
            order.append(chosen[middle])
            ranges.extend(((start, middle), (middle + 1, end)))
    return order


class CommonCrawlParams(Params):
    patterns: list[str] = Field(default_factory=list, description="URL patterns, e.g. '*.gov.tr' or 'example.org/*'.")
    collection: str = Field(default="latest", description="Index id such as CC-MAIN-2025-08, or 'latest'.")
    index_server: str = "https://index.commoncrawl.org"
    language: str | None = Field(default=None, description="Keep captures whose detected languages include this.")
    filters: list[str] = Field(default_factory=lambda: ["=status:200", "~mime:html"])
    records_per_pattern: int = Field(default=5000, gt=0, description="Most captures read per pattern.")
    max_pages: int = Field(
        default=10,
        gt=0,
        description="Most index pages read per pattern (a page holds some 3,000 captures), spread over all of them.",
    )
    min_pages_per_host: int = 3
    emit: str = Field(default="host", pattern="^(host|url)$")
    timeout: float = Field(
        default=60.0,
        gt=0,
        description="Seconds to wait for one answer (in place of http.timeout): the index server is slow and its "
        "gateway gives up after 30 s, which should be seen rather than taken for no answer.",
    )


class CommonCrawlDiscoverer(Discoverer):
    """Queries the Common Crawl CDX index and emits hosts (or URLs)."""

    name: ClassVar[str] = "commoncrawl"
    version: ClassVar[str] = "1.1.0"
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
        hosts: dict[str, dict[str, Any]] = {}
        emitted = 0
        patterns = list(self.params.patterns)
        for index, pattern in enumerate(patterns):
            if ctx.unavailable(patterns[index:]):
                break
            async with aclosing(self._records(ctx, endpoint, pattern)) as records:
                async for record in records:
                    url = record["url"]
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
                    # The index page the host was first seen on is its provenance (api_url, artifact).
                    entry = hosts.setdefault(
                        host,
                        {
                            "pages": 0,
                            "wanted": 0,
                            "languages": {},
                            "url": url,
                            "pattern": pattern,
                            "api_url": ctx.last_url,
                            "artifact": ctx.last_artifact,
                        },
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
                api_url=entry["api_url"],
                artifact=entry["artifact"],
            )

    async def _records(
        self, ctx: DiscoveryContext, endpoint: str, pattern: str
    ) -> AsyncGenerator[dict[str, Any], None]:
        """The captures of *pattern* on up to ``max_pages`` of its index pages, spread over all of them.

        A page that fails is skipped with a warning. When the index server stopped answering (two
        failures in a row) or more than half of the pages were not read, that is an error, which
        has the discovery done again later; otherwise the pages not read are named in a warning.
        """
        pages = await self._page_count(ctx, endpoint, pattern)
        if pages is None:  # the failure is reported
            return
        if not pages:
            ctx.log.info("discoverer %s: %s: no capture in the index", ctx.discoverer_id, pattern)
            return
        chosen = spread(pages, self.params.max_pages)
        budget = self.params.records_per_pattern
        read = answered = failed = 0
        why = ""
        for page in chosen:
            if ctx.failed_in_a_row >= 2:  # the index server is taken for down (see unavailable())
                break
            params: list[tuple[str, Any]] = [
                ("url", pattern),
                ("output", "json"),
                ("limit", budget - read),
                ("fl", FIELDS),
                ("page", page),
            ]
            params.extend(("filter", f) for f in self.params.filters)
            result = await ctx.get(endpoint, params=params, max_bytes=MAX_RESPONSE_BYTES, timeout=self.params.timeout)
            if not result.ok and result.status != 404:  # 404: no capture on the page passes the filters
                why = self._why(result)
                failed += 1
                ctx.skipped(pattern, f"page {page + 1} of {pages}: {why}")
                continue
            ctx.succeeded()
            answered += 1
            for line in result.text().splitlines() if result.ok else ():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and isinstance(record.get("url"), str):
                    read += 1
                    yield record
            if read >= budget:
                break
        ctx.log.info(
            "discoverer %s: %s: %d of %d index pages read%s, %d captures%s",
            ctx.discoverer_id,
            pattern,
            answered,
            len(chosen),
            f" (spread over {pages})" if len(chosen) < pages else "",
            read,
            " (records_per_pattern reached)" if read >= budget else "",
        )
        if not failed:
            return
        down = ctx.failed_in_a_row >= 2
        left = len(chosen) - answered if down else failed
        message = f"{pattern}: {left} of {len(chosen)} index pages not read ({why})"
        if answered and not down and 2 * left <= len(chosen):
            ctx.log.warning("discoverer %s: %s, skipped", ctx.discoverer_id, message)
        else:
            ctx.errors.append(message)

    async def _page_count(self, ctx: DiscoveryContext, endpoint: str, pattern: str) -> int | None:
        """How many index pages *pattern* has (0: no capture), or None when that is not known (reported)."""
        params = [("url", pattern), ("output", "json"), ("showNumPages", "true")]
        result = await ctx.get(endpoint, params=params, timeout=self.params.timeout)
        if result.status == 404:  # no capture at all
            ctx.succeeded()
            return 0
        if not result.ok:
            ctx.failed(pattern, f"number of index pages: {self._why(result)}")
            return None
        try:
            data = result.json()
        except ValueError:
            data = None
        pages = data.get("pages") if isinstance(data, dict) else data  # {"pages": 105, …}, or a bare number
        if isinstance(pages, bool) or not isinstance(pages, int) or pages < 0:
            ctx.failed(pattern, f"number of index pages not understood: {result.text()[:100]!r}")
            return None
        ctx.succeeded()
        return pages

    def _why(self, result: FetchResult) -> str:
        if result.error_kind == "timeout":
            return f"no answer in {self.params.timeout:g} s"
        return failure(result)
