"""Generic JSON API discoverer: turn any paginated JSON API into candidates by configuration."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from source_discovery.core.errors import FetchError
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import is_http_url
from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.plugins.discoverers._util import get_path, render

_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?')


class Pagination(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["none", "page", "offset", "link_header", "next_field"] = "none"
    param: str = "page"
    start: int = 1
    size_param: str | None = None
    size: int = 100
    next_path: str | None = None
    max_pages: int = 10


class JsonApiParams(Params):
    url: str
    params: dict[str, Any] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    items_path: str | None = Field(default=None, description="Dotted path to the list of items.")
    url_field: str | None = Field(default="url", description="Dotted path of the item URL.")
    url_template: str | None = Field(default=None, description="e.g. 'https://example.org/dataset/{name}'.")
    title_field: str | None = "title"
    description_field: str | None = None
    kind: str = SourceKind.WEBSITE
    metadata_fields: dict[str, str] = Field(default_factory=dict, description="claim key → dotted path.")
    pagination: Pagination = Field(default_factory=Pagination)


class JsonApiDiscoverer(Discoverer):
    """Configuration-driven discoverer for JSON APIs without a dedicated plugin."""

    name: ClassVar[str] = "json_api"
    version: ClassVar[str] = "1.0.0"
    Params = JsonApiParams
    params: JsonApiParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        paging = self.params.pagination
        url: str | None = self.params.url
        params: dict[str, Any] | None = dict(self.params.params)
        position = paging.start
        seen = 0
        for _ in range(max(1, paging.max_pages)):
            if url is None:
                return
            request_params = dict(params or {})
            if paging.type in ("page", "offset") and params is not None:
                request_params[paging.param] = position
            if paging.size_param:
                request_params[paging.size_param] = paging.size
            result = await ctx.get(url, params=request_params or None, headers=self.params.headers)
            if not result.ok:
                raise FetchError(f"{result.final_url}: {result.error or f'HTTP {result.status}'}")
            data = result.json()
            items = get_path(data, self.params.items_path)
            if not isinstance(items, list) or not items:
                return
            for item in items:
                target = (
                    render(self.params.url_template, item)
                    if self.params.url_template
                    else get_path(item, self.params.url_field)
                )
                if not isinstance(target, str) or not is_http_url(target):
                    continue
                seen += 1
                title = get_path(item, self.params.title_field) if self.params.title_field else None
                description = get_path(item, self.params.description_field) if self.params.description_field else None
                metadata = {key: get_path(item, path) for key, path in self.params.metadata_fields.items()}
                yield ctx.candidate(
                    target,
                    kind=self.params.kind,
                    title=title if isinstance(title, str) else None,
                    description=description if isinstance(description, str) else None,
                    metadata=metadata,
                    query=self.params.url,
                    rank=seen,
                )
                if seen >= ctx.limit:
                    return
            if paging.type == "page":
                position += 1
            elif paging.type == "offset":
                position += len(items)
            elif paging.type == "link_header":
                match = _NEXT.search(result.header("link") or "")
                url, params = (match.group(1), None) if match else (None, None)
            elif paging.type == "next_field":
                next_url = get_path(data, paging.next_path)
                url, params = (next_url, None) if isinstance(next_url, str) and is_http_url(next_url) else (None, None)
            else:
                return
