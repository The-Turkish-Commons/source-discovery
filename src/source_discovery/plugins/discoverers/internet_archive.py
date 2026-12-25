"""Internet Archive discoverer: items and collections via the advanced search API."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.plugins.discoverers._util import as_list, log_hint

FIELDS = [
    "identifier",
    "title",
    "description",
    "licenseurl",
    "language",
    "mediatype",
    "item_size",
    "publicdate",
    "date",
    "downloads",
    "collection",
]
MEDIA_KINDS = {"collection": SourceKind.COLLECTION, "texts": SourceKind.DOCUMENT, "data": SourceKind.DATASET}


def metadata_claims(answer: dict[str, Any]) -> dict[str, Any]:
    """Claims of an item from its metadata API answer (``https://archive.org/metadata/{id}``)."""
    found = answer.get("metadata")
    metadata: dict[str, Any] = found if isinstance(found, dict) else {}
    return {
        "license_url": metadata.get("licenseurl"),
        "languages": metadata.get("language"),
        "size_bytes": answer.get("item_size"),
        "updated": metadata.get("publicdate"),
        "mediatype": metadata.get("mediatype"),
        "collections": as_list(metadata.get("collection"))[:10],
    }


class InternetArchiveParams(Params):
    endpoint: str = "https://archive.org/advancedsearch.php"
    query: str = Field(description="Lucene query, e.g. 'language:(tur OR Turkish) AND mediatype:texts'.")
    rows: int = Field(default=100, ge=1, le=1000)
    max_results: int = 1000
    sort: str = "downloads desc"


class InternetArchiveDiscoverer(Discoverer):
    """Searches archive.org and emits item or collection pages."""

    name: ClassVar[str] = "internet_archive"
    version: ClassVar[str] = "1.0.0"
    Params = InternetArchiveParams
    params: InternetArchiveParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        limit = min(self.params.max_results, ctx.limit)
        page, seen = 1, 0
        while seen < limit:
            params: list[tuple[str, Any]] = [
                ("q", self.params.query),
                ("rows", self.params.rows),
                ("page", page),
                ("output", "json"),
                ("sort[]", self.params.sort),
            ]
            params.extend(("fl[]", name) for name in FIELDS)
            data = await ctx.get_json(self.params.endpoint, params=params)
            response = (data or {}).get("response") or {}
            docs = response.get("docs") or []
            if not docs:
                return
            for doc in docs:
                identifier = doc.get("identifier")
                if not isinstance(identifier, str):
                    continue
                seen += 1
                mediatype = str(doc.get("mediatype") or "")
                description = as_list(doc.get("description"))
                yield ctx.candidate(
                    f"https://archive.org/details/{identifier}",
                    kind=MEDIA_KINDS.get(mediatype, SourceKind.OTHER),
                    title=doc.get("title") if isinstance(doc.get("title"), str) else None,
                    description=str(description[0]) if description else None,
                    metadata={
                        "license_url": doc.get("licenseurl"),
                        "languages": doc.get("language"),
                        "size_bytes": doc.get("item_size"),
                        "updated": doc.get("publicdate"),
                        "mediatype": mediatype,
                        "downloads": doc.get("downloads"),
                        "collections": as_list(doc.get("collection"))[:10],
                    },
                    query=self.params.query,
                    rank=seen,
                    priority_hint=log_hint(doc.get("downloads"), 100_000),
                )
                if seen >= limit:
                    return
            if page * self.params.rows >= int(response.get("numFound") or 0):
                return
            page += 1
