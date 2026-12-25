"""Parsing XML sitemaps (sitemaps.org), safely: entities and external references are refused."""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field

from defusedxml import ElementTree

from source_discovery.core.languages import path_language, tag_language

__all__ = [
    "SITEMAP_MAX_BYTES",
    "Sitemap",
    "gunzip",
    "parse_sitemap",
    "parse_sitemap_details",
    "parse_sitemap_languages",
    "read_sitemap",
]

#: Largest sitemap read (the protocol allows 50 MB uncompressed; most are far smaller).
SITEMAP_MAX_BYTES = 20_000_000
_CHUNK = 1 << 20  # bytes decompressed and parsed at a time


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def gunzip(content: bytes, limit: int) -> bytes:
    """Decompress a gzip body, at most *limit* bytes of output."""
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    return decompressor.decompress(content, limit)


@dataclass
class Sitemap:
    """The entries of a sitemap: pages (``urlset``) or other sitemaps (``sitemapindex``)."""

    kind: str = ""  # the root element's name
    locations: list[str] = field(default_factory=list)
    lastmods: list[str] = field(default_factory=list)
    news: bool = False  # a news sitemap (recent articles only)
    #: The language of each location: the ``hreflang`` of its own ``xhtml:link`` alternate, or
    #: the language its path starts with (``/tr/…``), else ``None``.
    languages: list[str | None] = field(default_factory=list)
    complete: bool = True  # False: cut short, these are the entries before the cut


class _Entries:
    """A parser target that keeps a sitemap's entries as they are read; no tree is built.

    A tree of a 20 MB sitemap took about 120 MB, in the engine's event loop.
    """

    def __init__(self) -> None:
        self.sitemap = Sitemap()
        self._depth = 0
        self._name = ""  # of the entry's child being read
        self._text: list[str] = []  # its text before its first child element (ElementTree's .text)
        self._reading = False
        self._location: str | None = None
        self._alternates: dict[str, str] = {}

    def start(self, tag: str, attrib: dict[str, str]) -> None:
        self._depth += 1
        if self._depth == 1:
            self.sitemap.kind = _local(tag)
        elif self._depth == 2:  # an entry: <url> or <sitemap>
            self._location = None
            self._alternates = {}
        elif self._depth == 3:
            self._name = _local(tag)
            self._text, self._reading = [], True
            if self._name == "news":
                self.sitemap.news = True
            elif self._name == "link" and attrib.get("hreflang") and attrib.get("href"):
                self._alternates[attrib["href"].strip()] = attrib["hreflang"]
        else:
            self._reading = False

    def data(self, text: str) -> None:
        if self._depth == 3 and self._reading:
            self._text.append(text)

    def end(self, tag: str) -> None:
        self._depth -= 1
        if self._depth == 2:
            text = "".join(self._text)
            if self._name == "loc" and text:
                self._location = text.strip()
            elif self._name == "lastmod" and text:
                self.sitemap.lastmods.append(text.strip())
            self._name, self._text, self._reading = "", [], False
        elif self._depth == 1 and self._location is not None:
            location = self._location
            self.sitemap.locations.append(location)
            tag_ = self._alternates.get(location)
            self.sitemap.languages.append(tag_language(tag_) if tag_ else path_language(location))

    def close(self) -> Sitemap:
        return self.sitemap


def read_sitemap(content: bytes, *, limit: int = SITEMAP_MAX_BYTES, complete: bool = True) -> Sitemap:
    """The sitemap in *content*, gzip-compressed or not, read as it is parsed.

    A sitemap cut short (*complete* false: its download was cut, or it is more than *limit*
    bytes once decompressed) gives the entries before the cut, with ``complete`` false. Malformed
    XML, a damaged gzip stream, entities and external references raise an exception.
    """
    target = _Entries()
    parser = ElementTree.XMLParser(target=target)  # DefusedXMLParser
    if content[:2] == b"\x1f\x8b":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        data, left = content, limit
        while left > 0 and not decompressor.eof:
            chunk = decompressor.decompress(data, min(left, _CHUNK))
            data = decompressor.unconsumed_tail
            if not chunk and not data:
                break  # the compressed stream ends early
            parser.feed(chunk)
            left -= len(chunk)
        complete = complete and decompressor.eof
    else:
        parser.feed(content)
    try:
        sitemap: Sitemap = parser.close()
    except ElementTree.ParseError:
        if complete:
            raise
        sitemap = target.sitemap  # an error at the end of a sitemap cut short: its unclosed elements
    sitemap.complete = complete
    return sitemap


def parse_sitemap(content: bytes) -> tuple[str, list[str], list[str]]:
    """Return ``(type, locations, lastmods)``; type is ``urlset`` or ``sitemapindex``."""
    sitemap = read_sitemap(content)
    return sitemap.kind, sitemap.locations, sitemap.lastmods


def parse_sitemap_details(content: bytes) -> tuple[str, list[str], list[str], bool]:
    """Like :func:`parse_sitemap`, plus whether it is a news sitemap (recent articles only)."""
    sitemap = read_sitemap(content)
    return sitemap.kind, sitemap.locations, sitemap.lastmods, sitemap.news


def parse_sitemap_languages(content: bytes) -> tuple[str, list[str], list[str], bool, list[str | None]]:
    """Like :func:`parse_sitemap_details`, plus the language of each location.

    The language is the ``hreflang`` of the location's own ``xhtml:link`` alternate, or the
    language its path starts with (``/tr/…``), else ``None``.
    """
    sitemap = read_sitemap(content)
    return sitemap.kind, sitemap.locations, sitemap.lastmods, sitemap.news, sitemap.languages
