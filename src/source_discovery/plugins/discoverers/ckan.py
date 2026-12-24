"""CKAN discoverer: datasets from any CKAN open data portal (Action API v3)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.plugins.discoverers._util import log_hint


class CkanParams(Params):
    base_url: str = Field(description="Portal root, e.g. https://data.ibb.gov.tr")
    query: str = "*:*"
    fq: str | None = Field(default=None, description="Solr filter query, e.g. 'res_format:CSV'.")
    rows: int = Field(default=100, ge=1, le=1000)
    max_results: int = 1000
    sort: str = "metadata_modified desc"
    kind: str = SourceKind.DATASET
    emit: str = Field(default="dataset", pattern="^(dataset|portal)$")


def package_claims(package: dict[str, Any]) -> dict[str, Any]:
    resources = [r for r in package.get("resources") or [] if isinstance(r, dict)]
    sizes = [r.get("size") for r in resources if isinstance(r.get("size"), (int, float))]
    extras = {e.get("key"): e.get("value") for e in package.get("extras") or [] if isinstance(e, dict)}
    organization = package.get("organization") or {}
    return {
        "license_id": package.get("license_id"),
        "license_title": package.get("license_title"),
        "license_url": package.get("license_url"),
        "updated": package.get("metadata_modified"),
        "files": len(resources),
        "size_bytes": sum(sizes) if sizes else None,
        "formats": sorted({str(r.get("format")).lower() for r in resources if r.get("format")}),
        "publisher": organization.get("title") if isinstance(organization, dict) else None,
        "language": package.get("language") or extras.get("language"),
        "tags": [t.get("name") for t in package.get("tags") or [] if isinstance(t, dict)][:20],
        "ckan_id": package.get("id"),
    }


class CkanDiscoverer(Discoverer):
    """Searches a CKAN portal with ``package_search`` and emits datasets."""

    name: ClassVar[str] = "ckan"
    version: ClassVar[str] = "1.0.0"
    Params = CkanParams
    params: CkanParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        base = self.params.base_url.rstrip("/")
        endpoint = f"{base}/api/3/action/package_search"
        if self.params.emit == "portal":
            data = await ctx.get_json(endpoint, params={"q": self.params.query, "rows": 0})
            count = ((data or {}).get("result") or {}).get("count")
            yield ctx.candidate(
                base + "/",
                kind=SourceKind.COLLECTION,
                query=self.params.query,
                metadata={"records": count, "platform": "ckan"},
                priority_hint=log_hint(count, 10_000),
            )
            return
        start = 0
        limit = min(self.params.max_results, ctx.limit)
        while start < limit:
            params: dict[str, Any] = {
                "q": self.params.query,
                "rows": min(self.params.rows, limit - start),
                "start": start,
                "sort": self.params.sort,
            }
            if self.params.fq:
                params["fq"] = self.params.fq
            data = await ctx.get_json(endpoint, params=params)
            result = (data or {}).get("result") or {}
            packages = result.get("results") or []
            if not packages:
                return
            for offset, package in enumerate(packages):
                if not isinstance(package, dict) or not package.get("name"):
                    continue
                yield ctx.candidate(
                    f"{base}/dataset/{package['name']}",
                    kind=self.params.kind,
                    title=package.get("title"),
                    description=package.get("notes"),
                    metadata=package_claims(package),
                    query=self.params.query,
                    rank=start + offset + 1,
                    priority_hint=log_hint(package.get("num_resources") or len(package.get("resources") or []), 50),
                )
            start += len(packages)
            if start >= int(result.get("count") or 0):
                return
