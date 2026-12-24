"""Wikidata discoverer: official websites of entities, via the public SPARQL endpoint."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any, ClassVar

from pydantic import Field, field_validator

from source_discovery.core.errors import ConfigError
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.core.urls import is_http_url
from source_discovery.discovery.base import Discoverer, DiscoveryContext

_QID = re.compile(r"^Q\d{1,12}$")
_LANGS = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{1,8})?(,[a-z]{2,3}(-[a-z0-9]{1,8})?)*$")

TEMPLATE = """SELECT DISTINCT ?item ?itemLabel ?website WHERE {{
  VALUES ?class {{ {classes} }}
  ?item wdt:P31{subclass} ?class .
  {country}
  ?item wdt:P856 ?website .
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "{labels}". }}
}}
LIMIT {limit}"""


class WikidataParams(Params):
    endpoint: str = "https://query.wikidata.org/sparql"
    query: str | None = Field(default=None, description="Custom SPARQL selecting ?item ?website [?itemLabel].")
    instance_of: list[str] = Field(default_factory=list, description="Class QIDs, e.g. Q327333 (government agency).")
    include_subclasses: bool = False
    country: str | None = Field(default=None, description="Country QID, e.g. Q43 (Turkey).")
    label_languages: str = "en"
    limit: int = 1000
    kind: str = SourceKind.WEBSITE

    @field_validator("instance_of")
    @classmethod
    def _qids(cls, values: list[str]) -> list[str]:
        for value in values:
            if not _QID.match(value):
                raise ValueError(f"invalid QID {value!r}")
        return values

    @field_validator("country")
    @classmethod
    def _country(cls, value: str | None) -> str | None:
        if value is not None and not _QID.match(value):
            raise ValueError(f"invalid QID {value!r}")
        return value

    @field_validator("label_languages")
    @classmethod
    def _labels(cls, value: str) -> str:
        if not _LANGS.match(value):
            raise ValueError("label_languages must look like 'tr,en'")
        return value


def build_query(params: WikidataParams, limit: int) -> str:
    if params.query:
        return params.query
    if not params.instance_of:
        raise ConfigError("wikidata discoverer needs 'query' or 'instance_of'")
    return TEMPLATE.format(
        classes=" ".join(f"wd:{qid}" for qid in params.instance_of),
        subclass="/wdt:P279*" if params.include_subclasses else "",
        country=f"?item wdt:P17 wd:{params.country} ." if params.country else "",
        labels=params.label_languages,
        limit=int(limit),
    )


class WikidataDiscoverer(Discoverer):
    """Emits the official websites (P856) of Wikidata entities."""

    name: ClassVar[str] = "wikidata"
    version: ClassVar[str] = "1.0.0"
    Params = WikidataParams
    params: WikidataParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        query = build_query(self.params, min(self.params.limit, ctx.limit * 2))
        data = await ctx.get_json(
            self.params.endpoint,
            params={"query": query, "format": "json"},
            headers={"Accept": "application/sparql-results+json"},
        )
        bindings: list[dict[str, Any]] = (
            (data.get("results") or {}).get("bindings", []) if isinstance(data, dict) else []
        )
        for rank, binding in enumerate(bindings, start=1):
            website = (binding.get("website") or {}).get("value")
            if not isinstance(website, str) or not is_http_url(website):
                continue
            item = (binding.get("item") or {}).get("value", "")
            qid = item.rsplit("/", 1)[-1] if item else None
            label = (binding.get("itemLabel") or {}).get("value")
            yield ctx.candidate(
                website,
                kind=self.params.kind,
                title=label,
                query="sparql",
                rank=rank,
                metadata={"wikidata": qid, "publisher": label},
            )
