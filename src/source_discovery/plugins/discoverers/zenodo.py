"""Zenodo discoverer: open records (datasets, publications …) via the REST API."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.plugins.discoverers._util import log_hint

RESOURCE_KINDS = {"dataset": SourceKind.DATASET, "software": SourceKind.REPOSITORY, "publication": SourceKind.DOCUMENT}
# InvenioRDM's own serialisation: unlike the legacy one (the default), it lists every
# language of a record, all its licences and its file sizes.
RDM_JSON = "application/vnd.inveniordm.v1+json"


class ZenodoParams(Params):
    endpoint: str = "https://zenodo.org/api/records"
    query: str = ""
    resource_type: str | None = Field(default="dataset", description="dataset, publication, software … or null.")
    communities: list[str] = Field(default_factory=list)
    open_access_only: bool = True
    sort: str = "mostrecent"
    size: int = Field(
        default=25, ge=1, le=100, description="Page size; Zenodo allows more than 25 only with an access token."
    )
    max_results: int = 1000
    rdm_format: bool = Field(
        default=True,
        description=(
            "Ask for InvenioRDM's JSON, which lists all languages of a record (the legacy format "
            "only the first, so a multilingual dataset with a Turkish part looks English)."
        ),
    )
    min_size_bytes: int = Field(
        default=0,
        ge=0,
        description=(
            "Skip records whose files add up to less: a dataset of a few kilobytes is mostly a "
            "placeholder or an advertisement (Zenodo carries SEO spam)."
        ),
    )
    extra_params: dict[str, str] = Field(default_factory=dict)
    token_env: str | None = Field(
        default="ZENODO_TOKEN",
        description=(
            "Environment variable holding an optional Zenodo personal access token (higher rate "
            "limits and page sizes). Without it the public API is used anonymously."
        ),
    )


def _record_files(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Files of a record: a list (legacy JSON) or ``{"entries": {key: file}}`` (InvenioRDM)."""
    files = record.get("files")
    if isinstance(files, dict):
        entries = files.get("entries")
        if isinstance(entries, dict):
            return [{"key": key, **item} for key, item in entries.items() if isinstance(item, dict)]
        return []
    return [f for f in files or [] if isinstance(f, dict)]


def _ids(items: Any) -> list[str]:
    return [str(item["id"]) for item in items or [] if isinstance(item, dict) and item.get("id")]


def record_claims(record: dict[str, Any]) -> dict[str, Any]:
    """Claims of a Zenodo record, from the legacy JSON or InvenioRDM's (``rdm_format``)."""
    metadata = record.get("metadata") or {}
    files = _record_files(record)
    license_info = metadata.get("license")
    licenses = _ids(metadata.get("rights"))
    if isinstance(license_info, dict):
        license_info = license_info.get("id")
    languages: Any = _ids(metadata.get("languages")) or metadata.get("language")
    resource = metadata.get("resource_type") or {}
    resource_type = str(resource.get("type") or resource.get("id") or "").split("-")[0] or None
    access = record.get("access") or {}
    creators = metadata.get("creators") or []
    first = creators[0] if creators and isinstance(creators[0], dict) else {}
    affiliations = [a.get("name") for a in first.get("affiliations") or [] if isinstance(a, dict) and a.get("name")]
    pids = record.get("pids") or {}
    return {
        "license": license_info or (licenses[0] if licenses else None),
        "licenses": licenses or None,
        "languages": languages,
        "updated": record.get("updated") or record.get("modified"),
        "files": len(files),
        "size_bytes": sum(f.get("size", 0) for f in files if isinstance(f.get("size"), (int, float))) or None,
        "formats": sorted(
            {str(f.get("key", "")).rsplit(".", 1)[-1].lower() for f in files if "." in str(f.get("key", ""))}
        ),
        "doi": record.get("doi") or metadata.get("doi") or (pids.get("doi") or {}).get("identifier"),
        "access_right": metadata.get("access_right") or access.get("status"),
        "publisher": first.get("affiliation") or (affiliations[0] if affiliations else None),
        "resource_type": resource_type,
    }


def downloads(record: dict[str, Any]) -> Any:
    stats = record.get("stats") or {}
    return stats.get("unique_downloads") or (stats.get("all_versions") or {}).get("unique_downloads")


class ZenodoDiscoverer(Discoverer):
    """Searches Zenodo records and emits their landing pages."""

    name: ClassVar[str] = "zenodo"
    version: ClassVar[str] = "1.0.0"
    Params = ZenodoParams
    params: ZenodoParams

    def query(self) -> str:
        parts = [self.params.query] if self.params.query else []
        if self.params.open_access_only:
            parts.append("access_right:open")
        return " AND ".join(f"({p})" for p in parts) if len(parts) > 1 else (parts[0] if parts else "")

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        limit = min(self.params.max_results, ctx.limit)
        page, seen, scanned = 1, 0, 0
        max_scanned = 5 * max(limit, 1)  # when most records are skipped, do not page forever
        query = self.query()
        token = os.environ.get(self.params.token_env, "").strip() if self.params.token_env else ""
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if self.params.rdm_format:
            headers["Accept"] = RDM_JSON
        size = self.params.size if token else min(self.params.size, 25)
        while seen < limit and scanned < max_scanned:
            params: dict[str, Any] = {"q": query, "size": size, "page": page, "sort": self.params.sort}
            if self.params.resource_type:
                params["type"] = self.params.resource_type
            if self.params.communities:
                params["communities"] = ",".join(self.params.communities)
            params.update(self.params.extra_params)
            data = await ctx.get_json(self.params.endpoint, params=params, headers=headers or None)
            hits = ((data or {}).get("hits") or {}).get("hits") or []
            if not hits:
                return
            for record in hits:
                if not isinstance(record, dict):
                    continue
                links = record.get("links") or {}
                url = (
                    links.get("self_html")
                    or links.get("html")
                    or (f"https://zenodo.org/records/{record['id']}" if record.get("id") else None)
                )
                if not url:
                    continue
                scanned += 1
                claims = record_claims(record)
                if self.params.min_size_bytes and (claims.get("size_bytes") or 0) < self.params.min_size_bytes:
                    continue
                seen += 1
                kind = RESOURCE_KINDS.get(str(claims.get("resource_type")), SourceKind.DATASET)
                yield ctx.candidate(
                    url,
                    kind=kind,
                    title=(record.get("metadata") or {}).get("title"),
                    description=(record.get("metadata") or {}).get("description"),
                    metadata=claims,
                    query=query,
                    rank=seen,
                    priority_hint=log_hint(downloads(record), 10_000),
                )
                if seen >= limit:
                    return
            page += 1
