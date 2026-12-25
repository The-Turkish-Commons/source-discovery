"""OAI-PMH discoverer: repositories (Identify) and optionally their records (ListRecords)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, ClassVar, Literal

from defusedxml import DefusedXmlException, ElementTree
from pydantic import Field

from source_discovery.core.errors import FetchError
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import is_http_url
from source_discovery.discovery.base import Discoverer, DiscoveryContext


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: Any, name: str) -> list[Any]:
    return [child for child in element.iter() if _local(child.tag) == name]


def _text(element: Any, name: str) -> str | None:
    for child in element.iter():
        if _local(child.tag) == name and child.text and child.text.strip():
            return str(child.text.strip())
    return None


class OaiPmhParams(Params):
    endpoints: list[str] = Field(description="OAI-PMH base URLs.")
    mode: Literal["repository", "records"] = "repository"
    metadata_prefix: str = "oai_dc"
    set: str | None = None
    from_date: str | None = Field(default=None, alias="from")
    max_records: int = 1000
    max_requests: int = 20

    model_config = {"populate_by_name": True, "extra": "forbid"}


class OaiPmhDiscoverer(Discoverer):
    """Emits OAI-PMH repositories, or the HTTP identifiers of their records."""

    name: ClassVar[str] = "oai_pmh"
    version: ClassVar[str] = "1.0.0"
    Params = OaiPmhParams
    params: OaiPmhParams

    async def _xml(self, ctx: DiscoveryContext, endpoint: str, params: dict[str, Any]) -> Any:
        text = await ctx.get_text(endpoint, params=params, headers={"Accept": "text/xml, application/xml"})
        root = ElementTree.fromstring(text.encode("utf-8"))
        if str(root.tag).rsplit("}", 1)[-1] != "OAI-PMH":  # an error or maintenance page, not the protocol
            raise FetchError(f"not an OAI-PMH response (root element {str(root.tag)[:60]!r})")
        error = next(iter(_children(root, "error")), None)
        if error is not None and error.get("code") != "noRecordsMatch":
            raise FetchError(f"OAI-PMH error {error.get('code')}: {(error.text or '').strip()}")
        return root

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        endpoints = list(self.params.endpoints)
        for index, endpoint in enumerate(endpoints):
            if ctx.unavailable(endpoints[index:]):
                return
            try:
                async for candidate in self._endpoint(ctx, endpoint):
                    yield candidate
            except (FetchError, ElementTree.ParseError, DefusedXmlException) as exc:  # the others are still read
                ctx.failed(endpoint, exc)
            else:
                ctx.succeeded()

    async def _endpoint(self, ctx: DiscoveryContext, endpoint: str) -> AsyncIterator[Candidate]:
        if self.params.mode == "repository":
            root = await self._xml(ctx, endpoint, {"verb": "Identify"})
            name = _text(root, "repositoryName")
            metadata = {
                "protocol": "oai_pmh",
                "oai_base_url": _text(root, "baseURL") or endpoint,
                "earliest_datestamp": _text(root, "earliestDatestamp"),
                "granularity": _text(root, "granularity"),
            }
            yield ctx.candidate(
                endpoint,
                kind=SourceKind.REPOSITORY,
                title=name,
                metadata=metadata,
                query="Identify",
                priority_hint=0.5,
            )
            return
        async for candidate in self._records(ctx, endpoint):
            yield candidate

    async def _records(self, ctx: DiscoveryContext, endpoint: str) -> AsyncIterator[Candidate]:
        params: dict[str, Any] = {"verb": "ListRecords", "metadataPrefix": self.params.metadata_prefix}
        if self.params.set:
            params["set"] = self.params.set
        if self.params.from_date:
            params["from"] = self.params.from_date
        seen = 0
        for _ in range(self.params.max_requests):
            root = await self._xml(ctx, endpoint, params)
            for record in _children(root, "record"):
                header = next(iter(_children(record, "header")), None)
                if header is not None and header.get("status") == "deleted":
                    continue
                identifiers = [
                    el.text.strip()
                    for el in _children(record, "identifier")
                    if el.text and is_http_url(el.text.strip())
                ]
                if not identifiers:
                    continue
                seen += 1
                rights = [el.text.strip() for el in _children(record, "rights") if el.text]
                languages = [el.text.strip() for el in _children(record, "language") if el.text]
                yield ctx.candidate(
                    identifiers[0],
                    kind=SourceKind.DOCUMENT,
                    title=_text(record, "title"),
                    description=_text(record, "description"),
                    metadata={
                        "rights": rights[:5],
                        "languages": languages[:5],
                        "updated": _text(record, "datestamp"),
                        "oai_identifier": _text(header, "identifier") if header is not None else None,
                        "publisher": _text(record, "publisher"),
                    },
                    query=f"ListRecords {self.params.set or ''}".strip(),
                    rank=seen,
                )
                if seen >= min(self.params.max_records, ctx.limit):
                    return
            token = next((el for el in _children(root, "resumptionToken") if el.text and el.text.strip()), None)
            if token is None:
                return
            params = {"verb": "ListRecords", "resumptionToken": token.text.strip()}
