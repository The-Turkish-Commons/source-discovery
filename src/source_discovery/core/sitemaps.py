"""Parsing XML sitemaps (sitemaps.org), safely: entities and external references are refused."""

from __future__ import annotations

import zlib

from defusedxml import ElementTree

from source_discovery.core.languages import path_language, tag_language

__all__ = ["SITEMAP_MAX_BYTES", "gunzip", "parse_sitemap", "parse_sitemap_details", "parse_sitemap_languages"]

#: Largest sitemap read (the protocol allows 50 MB uncompressed; most are far smaller).
SITEMAP_MAX_BYTES = 20_000_000


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def gunzip(content: bytes, limit: int) -> bytes:
    """Decompress a gzip body, at most *limit* bytes of output."""
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    return decompressor.decompress(content, limit)


def parse_sitemap(content: bytes) -> tuple[str, list[str], list[str]]:
    """Return ``(type, locations, lastmods)``; type is ``urlset`` or ``sitemapindex``."""
    kind, locations, lastmods, _ = parse_sitemap_details(content)
    return kind, locations, lastmods


def parse_sitemap_details(content: bytes) -> tuple[str, list[str], list[str], bool]:
    """Like :func:`parse_sitemap`, plus whether it is a news sitemap (recent articles only)."""
    kind, locations, lastmods, news, _languages = parse_sitemap_languages(content)
    return kind, locations, lastmods, news


def parse_sitemap_languages(content: bytes) -> tuple[str, list[str], list[str], bool, list[str | None]]:
    """Like :func:`parse_sitemap_details`, plus the language of each location.

    The language is the ``hreflang`` of the location's own ``xhtml:link`` alternate, or the
    language its path starts with (``/tr/…``), else ``None``.
    """
    root = ElementTree.fromstring(content)
    kind = _local(root.tag)
    locations: list[str] = []
    lastmods: list[str] = []
    languages: list[str | None] = []
    news = False
    for child in root:
        location: str | None = None
        alternates: dict[str, str] = {}
        for element in child:
            name = _local(element.tag)
            if name == "loc" and element.text:
                location = element.text.strip()
            elif name == "lastmod" and element.text:
                lastmods.append(element.text.strip())
            elif name == "news":
                news = True
            elif name == "link" and element.get("hreflang") and element.get("href"):
                alternates[str(element.get("href")).strip()] = str(element.get("hreflang"))
        if location is None:
            continue
        locations.append(location)
        tag = alternates.get(location)
        languages.append(tag_language(tag) if tag else path_language(location))
    return kind, locations, lastmods, news, languages
