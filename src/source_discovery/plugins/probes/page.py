"""Landing page probe: fetches the source URI once and records what the server returned."""

from __future__ import annotations

import re
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_of, registrable_domain
from source_discovery.verification.base import Probe, ProbeContext

DEFAULT_HEADERS = [
    "content-type",
    "content-length",
    "content-language",
    "last-modified",
    "etag",
    "date",
    "server",
    "link",
    "x-robots-tag",
    "content-usage",
    "content-signal",
    "tdm-reservation",
    "tdm-policy",
    "cache-control",
    "retry-after",
]


# A placeholder instead of the site: maintenance notices, "coming soon" pages, parked domains.
MAINTENANCE_PATTERN = (
    r"\bbak[ıi]m(?:da|dad[ıi]r|day[ıi]z)\b|bak[ıi]m [çc]al[ıi][şs]mas[ıi]|yap[ıi]m a[şs]amas[ıi]nda|"
    r"under (?:maintenance|construction)|maintenance mode|down for maintenance|scheduled maintenance|"
    r"we(?:'ll| will) be back soon|coming soon|site en maintenance|wartungsarbeiten"
)
PARKED_PATTERN = (
    r"(?:this|the) domain (?:name )?(?:is|may be) for sale|buy this domain|domain parking|parked (?:free|domain)|"
    r"bu (?:alan ad[ıi]|domain) sat[ıi]l[ıi]kt[ıi]r|alan ad[ıi] sat[ıi]l[ıi]k"
)


class PageParams(Params):
    keep_headers: list[str] = Field(default_factory=lambda: list(DEFAULT_HEADERS))
    max_external_links: int = 300
    maintenance_pattern: str = Field(default=MAINTENANCE_PATTERN, description="Marks a maintenance page.")
    parked_pattern: str = Field(default=PARKED_PATTERN, description="Marks a parked domain.")
    placeholder_max_chars: int = Field(
        default=2500,
        description="Only a page with less visible text (or a matching title) is taken for a placeholder.",
    )


class PageProbe(Probe):
    """Fetches the landing page (robots.txt is obeyed) and archives the response body."""

    name: ClassVar[str] = "page"
    provides: ClassVar[str] = "page"
    version: ClassVar[str] = "1.0.0"
    Params = PageParams
    params: PageParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        result = await ctx.landing()
        assert result is not None
        document = await ctx.document()
        suffixes = ctx.knowledge.public_suffixes
        final_host = host_of(result.final_url) if result.final_url else ctx.source.host
        offsite = registrable_domain(final_host, suffixes) != registrable_domain(ctx.source.host, suffixes)
        headers: dict[str, Any] = {}
        for name in self.params.keep_headers:
            values = result.header_values(name)
            if values:
                headers[name] = values[0] if len(values) == 1 else values
        data: dict[str, Any] = {
            "url": ctx.source.uri,
            "final_url": result.final_url,
            "status": result.status,
            "ok": result.ok,
            "error": result.error,
            "error_kind": result.error_kind,
            "blocked_by_robots": result.error_kind == "blocked_robots",
            "media_type": result.media_type,
            "charset": result.charset,
            "bytes": len(result.content),
            "truncated": result.truncated,
            "elapsed_ms": round(result.elapsed * 1000),
            "redirects": list(result.redirects),
            "redirected_offsite": bool(result.redirects) and offsite,
            "https": result.final_url.startswith("https://"),
            "is_html": result.is_html if result.ok else False,
            "headers": headers,
        }
        if document is not None:
            external = document.external_links()
            text = document.visible_text()
            data.update(
                {
                    "placeholder": self._placeholder(document.title or "", text),
                    "title": document.title,
                    "lang": document.lang,
                    "text_chars": len(document.visible_text()),
                    "internal_links": len(document.internal_links()),
                    "external_links": external[: self.params.max_external_links],
                    "external_hosts": sorted({host_of(u) for u in external})[: self.params.max_external_links],
                }
            )
        return self.draft(
            ctx, data, subject=result.final_url or ctx.source.uri, artifacts=[ctx.landing_artifact], confidence=1.0
        )

    def _placeholder(self, title: str, text: str) -> str | None:
        """``maintenance`` or ``parked`` when the page stands in for the site, else ``None``."""
        short = len(text) <= self.params.placeholder_max_chars
        for kind, pattern in (("parked", self.params.parked_pattern), ("maintenance", self.params.maintenance_pattern)):
            matcher = re.compile(pattern, re.IGNORECASE)
            if matcher.search(title) or (short and matcher.search(text)):
                return kind
        return None
