"""DOAJ discoverer: open access journals from the Directory of Open Access Journals."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, ClassVar
from urllib.parse import quote

from pydantic import Field

from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import is_http_url
from source_discovery.discovery.base import Discoverer, DiscoveryContext


class DoajParams(Params):
    endpoint: str = "https://doaj.org/api/search/journals"
    query: str = Field(default="*", description="Elasticsearch query, e.g. 'bibjson.language:TR'.")
    page_size: int = Field(default=100, ge=1, le=100)
    max_results: int = 1000


def journal_claims(bibjson: dict[str, Any]) -> dict[str, Any]:
    licenses = [item.get("type") for item in bibjson.get("license") or [] if isinstance(item, dict)]
    publisher = bibjson.get("publisher") or {}
    return {
        "licenses": licenses or None,
        "languages": bibjson.get("language"),
        "publisher": publisher.get("name") if isinstance(publisher, dict) else None,
        "country": publisher.get("country") if isinstance(publisher, dict) else None,
        "apc": (bibjson.get("apc") or {}).get("has_apc"),
        "author_retains_copyright": (bibjson.get("copyright") or {}).get("author_retains"),
        "eissn": bibjson.get("eissn"),
        "pissn": bibjson.get("pissn"),
    }


class DoajDiscoverer(Discoverer):
    """Searches DOAJ journals and emits their home pages."""

    name: ClassVar[str] = "doaj"
    version: ClassVar[str] = "1.0.0"
    Params = DoajParams
    params: DoajParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        limit = min(self.params.max_results, ctx.limit)
        page, seen = 1, 0
        url = f"{self.params.endpoint.rstrip('/')}/{quote(self.params.query, safe='')}"
        while seen < limit:
            data = await ctx.get_json(url, params={"page": page, "pageSize": self.params.page_size})
            results = (data or {}).get("results") or []
            if not results:
                return
            for item in results:
                bibjson = (item or {}).get("bibjson") or {}
                home = (bibjson.get("ref") or {}).get("journal")
                if not isinstance(home, str) or not is_http_url(home):
                    continue
                seen += 1
                yield ctx.candidate(
                    home,
                    kind=SourceKind.WEBSITE,
                    title=bibjson.get("title"),
                    metadata={**journal_claims(bibjson), "doaj_id": item.get("id")},
                    query=self.params.query,
                    rank=seen,
                    priority_hint=0.5,
                )
                if seen >= limit:
                    return
            if page * self.params.page_size >= int((data or {}).get("total") or 0):
                return
            page += 1
