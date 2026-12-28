"""Common Crawl discoverer: finds hosts in the free Common Crawl URL index (CDX API).

The index of a pattern such as ``*.gov.tr`` is read a page at a time: ``showNumPages`` says how
many pages it has, and ``page=N`` reads one, a block of some thousands of captures. The index
server is slow (some 25 s for any answer late in 2026) and its gateway gives up after 30 s (HTTP
504). The index is in the alphabetical order of host names, so up to ``max_pages`` pages spread
over all of a pattern's pages are read, the middle one first: the hosts found are not only those
whose names come first, wherever ``records_per_pattern`` ends the reading.

A page is asked for exactly as the index documents it (``url``, ``output=json``, ``page``): the
``filters`` are applied here, to the captures read, not sent to the index. Sent with a page, they
had the index answer "No Captures found" (404) for pages of ``*.gov.tr`` that hold thousands of
captures passing them (CC-MAIN-2026-51, page 3: 2,217 of 3,000), and the discovery found
nothing. Asked for without filters, a page always holds captures: a 404 is asked again, like a
failure, and only a second one has the page taken for empty.

A page that fails is asked again once, after the others, by when the index server may have
recovered (it answers 504 and, when its own storage fails, 400). A page that still fails is
skipped with a warning; the failures of one pattern's pages do not keep the next pattern from
being read. When the number of a pattern's pages is not known, or more than half of its pages were
not read, that is an error, which has the discovery done again later; two such patterns in a row
have the index server taken for down.

Pages are aggregated per host; the share of pages in the wanted language and the
number of captured pages become the candidate's priority hint.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import Any, ClassVar

from pydantic import Field, field_validator

from source_discovery.core.errors import FetchError
from source_discovery.core.languages import normalize_languages, to_iso639_3
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_of, site_root
from source_discovery.discovery.base import Discoverer, DiscoveryContext, failure
from source_discovery.http.fetcher import FetchResult
from source_discovery.plugins.discoverers._util import log_hint

MAX_RESPONSE_BYTES = 200_000_000
#: Answers after which a page is asked again: the index server overloaded (5xx, 429), its own
#: storage failing (400 with the error of its storage client), or no answer at all.
RETRY_STATUSES = frozenset({400, 429, 500, 502, 503, 504})
#: Pages failed in a row (each asked twice) after which a pattern's reading stops: the index
#: server is taken for down for that pattern.
MAX_PAGE_FAILURES_IN_A_ROW = 3


class CaptureFilter:
    """One filter in the syntax of the CDX server API: ``[!][=|~]field:value``.

    ``=`` asks for the field to be *value*, ``~`` for it to contain *value*, neither for it to
    match the regular expression *value*; ``!`` inverts. ``mime`` is also matched against the
    ``mime-detected`` of a capture.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        rest = text
        self.invert = rest.startswith("!")
        if self.invert:
            rest = rest[1:]
        self.mode = "regex"
        if rest[:1] in ("=", "~"):
            self.mode = "exact" if rest[0] == "=" else "contains"
            rest = rest[1:]
        field, separator, value = rest.partition(":")
        if not separator or not field:
            raise ValueError(f"filter {text!r} is not [!][=|~]field:value")
        self.field = field
        self.value = value
        try:
            self.pattern = re.compile(value) if self.mode == "regex" else None
        except re.error as exc:
            raise ValueError(f"filter {text!r}: {exc}") from exc

    def _matches(self, value: str) -> bool:
        if self.mode == "exact":
            return value == self.value
        if self.mode == "contains":
            return self.value in value
        assert self.pattern is not None
        return self.pattern.search(value) is not None

    def __call__(self, record: dict[str, Any]) -> bool:
        names = [self.field, "mime-detected"] if self.field == "mime" else [self.field]
        values = [str(record[name]) for name in names if record.get(name) not in (None, "")]
        found = any(self._matches(value) for value in values)
        return found != self.invert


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


class _Reading:
    """Where the reading of one pattern's pages stands."""

    def __init__(self) -> None:
        self.seen = 0  # captures read
        self.kept = 0  # captures that pass the filters
        self.answered = 0  # pages read (404: a page without captures)
        self.in_a_row = 0  # pages failed in a row
        self.down = False
        self.why = ""


class CommonCrawlParams(Params):
    patterns: list[str] = Field(default_factory=list, description="URL patterns, e.g. '*.gov.tr' or 'example.org/*'.")
    collection: str = Field(default="latest", description="Index id such as CC-MAIN-2025-08, or 'latest'.")
    index_server: str = "https://index.commoncrawl.org"
    language: str | None = Field(default=None, description="Keep captures whose detected languages include this.")
    filters: list[str] = Field(
        default_factory=lambda: ["=status:200", "~mime:html"],
        description="Captures kept, in the CDX filter syntax [!][=|~]field:value; applied to the captures read, "
        "not sent to the index.",
    )
    records_per_pattern: int = Field(default=5000, gt=0, description="Most captures kept per pattern.")
    max_pages: int = Field(
        default=10,
        gt=0,
        description="Most index pages read per pattern (a page holds thousands of captures), spread over all of them.",
    )
    min_pages_per_host: int = 3
    emit: str = Field(default="host", pattern="^(host|url)$")
    timeout: float = Field(
        default=60.0,
        gt=0,
        description="Seconds to wait for one answer (in place of http.timeout): the index server is slow and its "
        "gateway gives up after 30 s, which should be seen rather than taken for no answer.",
    )
    retry_wait: float = Field(
        default=30.0,
        ge=0,
        description="Seconds to wait before the pages that failed are asked again, once, after the others.",
    )

    @field_validator("filters")
    @classmethod
    def _filters_understood(cls, filters: list[str]) -> list[str]:
        for text in filters:
            CaptureFilter(text)  # raises ValueError: the configuration is refused
        return filters

    def capture_filters(self) -> list[CaptureFilter]:
        return [CaptureFilter(text) for text in self.filters]


class CommonCrawlDiscoverer(Discoverer):
    """Queries the Common Crawl CDX index and emits hosts (or URLs)."""

    name: ClassVar[str] = "commoncrawl"
    _down: bool = False  # the reading of the last pattern stopped: its pages kept failing
    version: ClassVar[str] = "1.2.0"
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
        down_in_a_row = 0
        for index, pattern in enumerate(patterns):
            if down_in_a_row >= 2:  # two patterns whose pages kept failing: the index server is down
                ctx.failed_in_a_row = max(ctx.failed_in_a_row, down_in_a_row)
            if ctx.unavailable(patterns[index:]):
                break
            self._down = False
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
            down_in_a_row = down_in_a_row + 1 if self._down else 0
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
        """The captures of *pattern* that pass the filters, on up to ``max_pages`` of its index
        pages spread over all of them.

        A page that fails is asked again once, after the others. When more than half of the pages
        were not read, that is an error, which has the discovery done again later; otherwise the
        pages not read are named in a warning.
        """
        pages = await self._page_count(ctx, endpoint, pattern)
        if pages is None:  # the failure is reported
            return
        if not pages:
            ctx.log.info("discoverer %s: %s: no capture in the index", ctx.discoverer_id, pattern)
            return
        chosen = spread(pages, self.params.max_pages)
        filters = self.params.capture_filters()
        budget = self.params.records_per_pattern
        state = _Reading()
        again: list[int] = []
        for round_pages, retrying in ((chosen, False), (again, True)):
            if retrying and again and not state.down and state.kept < budget:
                ctx.log.info(
                    "discoverer %s: %s: %d of %d index pages asked again in %g s",
                    ctx.discoverer_id,
                    pattern,
                    len(again),
                    len(chosen),
                    self.params.retry_wait,
                )
                await ctx.sleep(self.params.retry_wait)
                state.in_a_row = 0  # after the pause, failures are counted afresh
            for page in list(round_pages):
                if state.down or state.kept >= budget:
                    break
                params: list[tuple[str, Any]] = [("url", pattern), ("output", "json"), ("page", page)]
                # Asked again after a failure, the answer must not come from the run's cache.
                result = await ctx.get(
                    endpoint,
                    params=params,
                    max_bytes=MAX_RESPONSE_BYTES,
                    timeout=self.params.timeout,
                    use_cache=not retrying,
                )
                if result.status == 404 and not retrying:
                    # Asked for without filters, a page of the index always holds captures: a 404
                    # is the index failing (it answers so when it gives up, after some 30 s).
                    again.append(page)
                    ctx.log.info(
                        "discoverer %s: %s: page %d of %d: no captures (HTTP 404), asked again later",
                        ctx.discoverer_id,
                        pattern,
                        page + 1,
                        pages,
                    )
                    continue
                if not result.ok and result.status != 404:  # asked again, 404: a page without captures
                    state.why = self._why(result)
                    state.in_a_row += 1
                    state.down = state.in_a_row >= MAX_PAGE_FAILURES_IN_A_ROW
                    transient = result.error_kind is not None or result.status in RETRY_STATUSES
                    if transient and not retrying:
                        again.append(page)
                        note = ", asked again later"
                    else:
                        note = ""
                    ctx.log.warning(
                        "discoverer %s: %s: page %d of %d: %s%s",
                        ctx.discoverer_id,
                        pattern,
                        page + 1,
                        pages,
                        state.why,
                        note,
                    )
                    continue
                state.in_a_row = 0
                state.answered += 1
                for line in result.text().splitlines() if result.ok else ():
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict) or not isinstance(record.get("url"), str):
                        continue
                    state.seen += 1
                    if all(keep(record) for keep in filters):
                        state.kept += 1
                        yield record
                        if state.kept >= budget:
                            break
        ctx.log.info(
            "discoverer %s: %s: %d of %d index pages read%s, %d captures, %d kept%s",
            ctx.discoverer_id,
            pattern,
            state.answered,
            len(chosen),
            f" (spread over {pages})" if len(chosen) < pages else "",
            state.seen,
            state.kept,
            " (records_per_pattern reached)" if state.kept >= budget else "",
        )
        if state.seen and not state.kept:
            ctx.log.warning(
                "discoverer %s: %s: none of the %d captures read passes the filters (%s)",
                ctx.discoverer_id,
                pattern,
                state.seen,
                ", ".join(self.params.filters),
            )
        self._down = state.down
        left = len(chosen) - state.answered
        if state.kept >= budget or not left:
            return
        message = f"{pattern}: {left} of {len(chosen)} index pages not read ({state.why})"
        if state.answered and not state.down and 2 * left <= len(chosen):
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
