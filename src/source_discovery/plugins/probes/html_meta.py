"""HTML metadata probe: robots meta, AI opt-out meta, licence links, JSON-LD, dates."""

from __future__ import annotations

from typing import Any, ClassVar

from source_discovery.core.knowledge import product_token
from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import EmptyParams
from source_discovery.http.signals import parse_robots_directives, parse_x_robots_tag
from source_discovery.verification.base import Probe, ProbeContext

_RIGHTS_META = (
    "dc.rights",
    "dcterms.rights",
    "dc.license",
    "dcterms.license",
    "dcterms.accessrights",
    "copyright",
    "rights",
    "license",
    "dc.rights.license",
    "citation_license",
)
_DATE_META = (
    "article:modified_time",
    "og:updated_time",
    "last-modified",
    "dcterms.modified",
    "dc.date.modified",
    "revised",
    "article:published_time",
    "dcterms.created",
    "dc.date",
    "date",
    "citation_publication_date",
)
_LANGUAGE_META = ("content-language", "language", "dc.language", "dcterms.language", "og:locale")
_GENERIC_AGENTS = {"googlebot", "bingbot", "slurp", "duckduckbot", "yandex", "baiduspider"}


def _jsonld_values(objects: list[dict[str, Any]], key: str) -> list[Any]:
    values: list[Any] = []
    for obj in objects:
        value = obj.get(key)
        if value is None:
            continue
        values.extend(value if isinstance(value, list) else [value])
    return values


def _first(values: list[str]) -> str | None:
    return values[0] if values else None


def _as_text(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        for key in ("url", "@id", "name", "identifier"):
            if isinstance(value.get(key), str):
                return str(value[key]).strip()
    return None


class HtmlMetaProbe(Probe):
    """Reads machine-readable metadata from the landing page and its HTTP headers."""

    name: ClassVar[str] = "html_meta"
    provides: ClassVar[str] = "html_meta"
    version: ClassVar[str] = "1.0.0"
    Params = EmptyParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        page = await ctx.require("page")
        landing = await ctx.landing()
        document = await ctx.document()
        derived = [page.id] if page else []
        x_robots = parse_x_robots_tag(landing.header_values("x-robots-tag")) if landing else {}
        x_generic = sorted(x_robots.get("*", set()))
        if document is None:
            basic: dict[str, Any] = {
                "html": False,
                "x_robots_tag": {k: sorted(v) for k, v in x_robots.items()},
                "noai": "noai" in x_generic,
                "noimageai": "noimageai" in x_generic,
            }
            return self.draft(ctx, basic, artifacts=[ctx.landing_artifact], derived_from=derived, confidence=0.5)

        known_tokens = {product_token(t) for t in ctx.knowledge.agents.tokens()} | _GENERIC_AGENTS
        generic: set[str] = set()
        per_agent: dict[str, list[str]] = {}
        for meta in document.metas:
            name = (meta.get("name") or "").strip()
            content = meta.get("content")
            if not name or content is None:
                continue
            key = name.lower()
            if key == "robots":
                generic |= parse_robots_directives(content)
            elif product_token(key) in known_tokens:
                per_agent.setdefault(key, []).extend(sorted(parse_robots_directives(content)))

        license_links: list[str] = []
        rsl_links: list[str] = []
        for link in document.links_with_rel("license"):
            url = document.absolute(link.get("href"))
            if not url:
                continue
            if "rsl" in (link.get("type") or "").lower():
                rsl_links.append(url)
            elif url not in license_links:
                license_links.append(url)
        for anchor in document.anchors_with_rel("license"):
            if anchor.url and anchor.url not in license_links:
                license_links.append(anchor.url)

        jsonld = document.jsonld
        jsonld_types: list[str] = []
        for value in _jsonld_values(jsonld, "@type"):
            if isinstance(value, str) and value not in jsonld_types:
                jsonld_types.append(value)
        jsonld_licenses = [v for v in (_as_text(x) for x in _jsonld_values(jsonld, "license")) if v]
        jsonld_licenses += [v for v in (_as_text(x) for x in _jsonld_values(jsonld, "usageInfo")) if v]
        dates = document.meta_values(*_DATE_META)
        dates += [str(v) for v in _jsonld_values(jsonld, "dateModified") if isinstance(v, str)]
        dates += [str(v) for v in _jsonld_values(jsonld, "datePublished") if isinstance(v, str)]
        languages = [document.lang] if document.lang else []
        languages += document.meta_values(*_LANGUAGE_META)
        languages += [str(v) for v in _jsonld_values(jsonld, "inLanguage") if isinstance(v, str)]
        if landing is not None and landing.header("content-language"):
            languages.append(str(landing.header("content-language")))
        feeds = [
            document.absolute(link.get("href"))
            for link in document.links_with_rel("alternate")
            if any(t in (link.get("type") or "").lower() for t in ("rss", "atom", "feed+json"))
        ]
        ai_agent_directives = {k: sorted(set(v)) for k, v in per_agent.items()}
        noai_agents = sorted(k for k, v in ai_agent_directives.items() if "noai" in v or "noindex" in v)
        data: dict[str, Any] = {
            "html": True,
            "title": document.title,
            "description": _first(document.meta_values("description", "og:description")),
            "generator": document.meta_values("generator")[:3],
            "robots": sorted(generic),
            "agent_robots": ai_agent_directives,
            "agents_noindex_or_noai": noai_agents,
            "x_robots_tag": {k: sorted(v) for k, v in x_robots.items()},
            "noai": "noai" in generic or "noai" in x_generic,
            "noimageai": "noimageai" in generic or "noimageai" in x_generic,
            "noindex": "noindex" in generic or "noindex" in x_generic,
            "tdm_reservation": _first(document.meta_values("tdm-reservation")),
            "tdm_policy": _first(document.meta_values("tdm-policy")),
            "license_links": license_links[:20],
            "rsl_links": rsl_links[:5],
            "rights": document.meta_values(*_RIGHTS_META)[:10],
            "jsonld_types": jsonld_types[:30],
            "jsonld_licenses": jsonld_licenses[:10],
            "dates": dates[:20],
            "languages": [lang for lang in languages if lang][:10],
            "canonical": (document.links_with_rel("canonical") or [{}])[0].get("href"),
            "feeds": [f for f in feeds if f][:10],
        }
        return self.draft(ctx, data, artifacts=[ctx.landing_artifact], derived_from=derived)
