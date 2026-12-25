"""Dependency-free HTML parsing, character decoding and tokenisation helpers."""

from __future__ import annotations

import codecs
import json
import re
import unicodedata
import warnings
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from source_discovery.core.urls import host_of, resolve_href

__all__ = [
    "Anchor",
    "HtmlDocument",
    "charset_from_content_type",
    "counted",
    "decode_bytes",
    "extract_main_text",
    "normalize_token",
    "sentences",
    "sniff_meta_charset",
    "words",
]

_CT_CHARSET = re.compile(r"charset\s*=\s*[\"']?\s*([A-Za-z0-9_\-:.]+)", re.IGNORECASE)
_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_\-:.]+)", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_BOMS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def _codec(name: str | None) -> str | None:
    if not name:
        return None
    try:
        return codecs.lookup(name.strip().strip("\"'")).name
    except LookupError:
        return None


def charset_from_content_type(content_type: str | None) -> str | None:
    """Extract and validate the ``charset`` parameter of a Content-Type header."""
    if not content_type:
        return None
    match = _CT_CHARSET.search(content_type)
    return _codec(match.group(1)) if match else None


def sniff_meta_charset(content: bytes) -> str | None:
    """Find a ``<meta charset>`` declaration in the first 4 KiB of an HTML document."""
    match = _META_CHARSET.search(content[:4096])
    return _codec(match.group(1).decode("ascii", "ignore")) if match else None


def counted(count: int, noun: str, plural: str | None = None) -> str:
    """``1 source``, ``3 sources``: *count* and *noun*, plural unless the count is one."""
    return f"{count} {noun if count == 1 else plural or noun + 's'}"


def strip_tags(markup: str, replacement: str = " ") -> str:
    """``markup`` with each tag (``<…>``) replaced by ``replacement``, in linear time.

    The regex alone tries again at every ``<`` that no ``>`` follows, each time scanning
    to the end: a few MB of malformed or hostile markup took hours. Nothing after the
    last ``>`` can be a tag, so the regex stops there.
    """
    end = markup.rfind(">") + 1
    return _TAG.sub(replacement, markup[:end]) + markup[end:]


def decode_bytes(
    content: bytes,
    content_type: str | None = None,
    fallbacks: Sequence[str] = ("utf-8", "windows-1252"),
) -> tuple[str, str]:
    """Decode *content* to text and return ``(text, encoding)``.

    Order: byte-order mark, HTTP charset, HTML ``<meta charset>``, strict UTF-8,
    then each fallback encoding (strict). The last fallback is applied with
    replacement characters so decoding never fails.
    """
    for bom, encoding in _BOMS:
        if content.startswith(bom):
            return content.decode(encoding, errors="replace"), encoding
    candidates: list[str] = []
    for name in (charset_from_content_type(content_type), sniff_meta_charset(content)):
        if name and name not in candidates:
            candidates.append(name)
    for name in ("utf-8", *fallbacks):
        codec = _codec(name)
        if codec and codec not in candidates:
            candidates.append(codec)
    declared = len([n for n in (charset_from_content_type(content_type), sniff_meta_charset(content)) if n])
    for index, codec in enumerate(candidates):
        try:
            text = content.decode(codec)
        except (UnicodeDecodeError, LookupError):
            continue
        if index >= declared and codec == "cp1252" and _looks_turkish_1254(text):
            return content.decode("cp1254", errors="replace"), "cp1254"
        return text, codec
    last = candidates[-1] if candidates else "latin-1"
    return content.decode(last, errors="replace"), last


# Bytes that are ğ ı ş Ğ İ Ş in windows-1254 / ISO-8859-9 read as ð ý þ Ð Ý Þ in windows-1252.
_TR_1254_MISREAD = frozenset("ðýþÐÝÞ")
_TR_SHARED = frozenset("çöüÇÖÜ")


def _looks_turkish_1254(text: str) -> bool:
    """Undeclared Turkish text in windows-1254 / ISO-8859-9 that was read as windows-1252."""
    misread = sum(1 for c in text if c in _TR_1254_MISREAD)
    if misread < 3:
        return False
    shared = sum(1 for c in text if c in _TR_SHARED)
    return shared >= 2 or misread >= 20


_WORD_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*", re.UNICODE)
_SENTENCE_RE = re.compile(r"(?<=[.!?…])\s+|\n{2,}|\r\n\r\n")


def normalize_token(token: str) -> str:
    """Lower-case a token in a locale-neutral way (handles Turkish dotted İ)."""
    return unicodedata.normalize("NFC", token.lower().replace("\u0307", ""))


def words(text: str) -> list[str]:
    """Return alphabetic word tokens of *text* (apostrophes inside words allowed)."""
    return _WORD_RE.findall(text)


def sentences(text: str) -> list[str]:
    """Very small sentence splitter used for phrase co-occurrence analysis."""
    parts: list[str] = []
    for block in text.splitlines():
        block = block.strip()
        if not block:
            continue
        parts.extend(p.strip() for p in _SENTENCE_RE.split(block) if p.strip())
    return parts


@dataclass
class Anchor:
    """A hyperlink found in a document."""

    href: str
    text: str
    rel: list[str] = field(default_factory=list)
    in_footer: bool = False
    url: str | None = None
    in_main: bool = False
    in_boilerplate: bool = False


_VOID = frozenset(
    [
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
        "keygen",
    ]
)
_SKIP = frozenset(["script", "style", "noscript", "template", "svg", "math", "iframe", "object", "canvas", "head"])
_BLOCK = frozenset(
    [
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "details",
        "dialog",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tbody",
        "thead",
        "tfoot",
        "td",
        "th",
        "tr",
        "ul",
    ]
)
_BOILERPLATE = frozenset(["nav", "header", "footer", "aside", "form"])
_MAIN = frozenset({"main", "article"})
_MAX_TEXT_CHARS = 2_000_000


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool, bool, bool]] = []  # tag, boiler, main, footer
        self.lang: str | None = None
        self.title_parts: list[str] = []
        self.metas: list[dict[str, str]] = []
        self.links: list[dict[str, str]] = []
        self.anchors: list[Anchor] = []
        self.jsonld_raw: list[str] = []
        self.base_href: str | None = None
        self.forms = 0
        self.password_inputs = 0
        self.lines: list[tuple[str, bool, bool, bool]] = []
        self._buffer: list[str] = []
        self._buffer_flags = (False, False, False)
        self._skip_depth = 0
        self._svg_depth = 0
        self._in_title = False
        self._in_jsonld = False
        self._jsonld_buf: list[str] = []
        self._anchor: dict[str, Any] | None = None
        self._chars = 0

    # -- helpers -----------------------------------------------------------
    def _flags(self) -> tuple[bool, bool, bool]:
        boiler = any(item[1] for item in self.stack)
        main = any(item[2] for item in self.stack)
        footer = any(item[3] for item in self.stack)
        return boiler, main, footer

    def _flush(self) -> None:
        if self._buffer:
            text = re.sub(r"\s+", " ", "".join(self._buffer)).strip()
            if text:
                self.lines.append((text, *self._buffer_flags))
            self._buffer = []

    # -- parser callbacks ---------------------------------------------------
    def _close_head_implicitly(self) -> None:
        for index, item in enumerate(self.stack):
            if item[0] == "head":
                for closed in self.stack[index:]:
                    if closed[0] in _SKIP:
                        self._skip_depth = max(0, self._skip_depth - 1)
                del self.stack[index:]
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {k.lower(): (v or "") for k, v in attrs}
        if (tag == "body" or tag in _BLOCK or tag in _MAIN or tag == "a") and any(
            item[0] == "head" for item in self.stack
        ):
            self._close_head_implicitly()
        if tag == "html" and self.lang is None:
            lang = attributes.get("lang") or attributes.get("xml:lang")
            if lang:
                self.lang = lang.strip()
        elif tag == "meta":
            self.metas.append(attributes)
        elif tag == "link":
            self.links.append(attributes)
        elif tag == "base" and self.base_href is None and attributes.get("href"):
            self.base_href = attributes["href"]
        elif tag == "form":
            self.forms += 1
        elif tag == "input" and attributes.get("type", "").lower() == "password":
            self.password_inputs += 1
        elif tag == "title" and not self._svg_depth and not self.title_parts:
            # The document's title only: SVG icons carry <title> elements of their own.
            self._in_title = True
        elif tag == "script" and "ld+json" in attributes.get("type", "").lower():
            self._in_jsonld = True
            self._jsonld_buf = []

        if tag == "svg":
            self._svg_depth += 1
        if tag in _BLOCK:
            self._flush()
        if tag == "a":
            boiler, main, footer = self._flags()
            self._anchor = {
                "href": attributes.get("href", ""),
                "rel": attributes.get("rel", "").lower().split(),
                "text": [],
                "footer": footer,
                "main": main,
                "boiler": boiler,
            }
        if tag in _VOID:
            return
        ident = (attributes.get("id", "") + " " + attributes.get("class", "")).lower()
        role = attributes.get("role", "").lower()
        is_footer = tag == "footer" or "footer" in ident or role == "contentinfo"
        is_boiler = tag in _BOILERPLATE or role in {"navigation", "banner", "contentinfo"}
        is_main = tag in _MAIN or role == "main"
        self.stack.append((tag, is_boiler or is_footer, is_main, is_footer))
        if tag in _SKIP:
            self._skip_depth += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag == "svg" and self._svg_depth:
            self._svg_depth -= 1
        if tag == "script" and self._in_jsonld:
            self.jsonld_raw.append("".join(self._jsonld_buf))
            self._in_jsonld = False
        if tag == "a" and self._anchor is not None:
            text = re.sub(r"\s+", " ", "".join(self._anchor["text"])).strip()
            self.anchors.append(
                Anchor(
                    href=self._anchor["href"],
                    text=text,
                    rel=self._anchor["rel"],
                    in_footer=self._anchor["footer"],
                    in_main=self._anchor["main"],
                    in_boilerplate=self._anchor["boiler"],
                )
            )
            self._anchor = None
        if tag in _BLOCK:
            self._flush()
        if tag in _VOID:
            return
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                for item in self.stack[index:]:
                    if item[0] in _SKIP:
                        self._skip_depth = max(0, self._skip_depth - 1)
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._jsonld_buf.append(data)
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth:
            return
        if self._anchor is not None:
            self._anchor["text"].append(data)
        if self._chars > _MAX_TEXT_CHARS:
            return
        flags = self._flags()
        if self._buffer and flags != self._buffer_flags:
            self._flush()
        self._buffer_flags = flags
        self._buffer.append(data)
        self._chars += len(data)

    def close(self) -> None:
        super().close()
        self._flush()


class HtmlDocument:
    """Structured view of an HTML page: metadata, links, JSON-LD and text."""

    def __init__(self, markup: str, base_url: str | None = None) -> None:
        collector = _Collector()
        try:
            collector.feed(markup)
            collector.close()
        except Exception:  # pragma: no cover - HTMLParser is very lenient
            collector._flush()
        self.url = base_url
        self.lang = collector.lang
        self.title = re.sub(r"\s+", " ", "".join(collector.title_parts)).strip() or None
        self.metas = collector.metas
        self.links = collector.links
        self.forms = collector.forms
        self.has_password_form = collector.password_inputs > 0
        self._lines = collector.lines
        self.base_url = base_url
        if base_url and collector.base_href:
            self.base_url = resolve_href(base_url, collector.base_href) or base_url
        self.anchors = collector.anchors
        for anchor in self.anchors:
            anchor.url = resolve_href(self.base_url, anchor.href) if self.base_url else None
        self.jsonld = self._parse_jsonld(collector.jsonld_raw)

    # -- metadata -----------------------------------------------------------
    @staticmethod
    def _parse_jsonld(raw_blocks: Iterable[str]) -> list[dict[str, Any]]:
        objects: list[dict[str, Any]] = []

        def visit(value: Any, depth: int = 0) -> None:
            if depth > 6 or len(objects) > 200:
                return
            if isinstance(value, list):
                for item in value:
                    visit(item, depth + 1)
            elif isinstance(value, dict):
                objects.append(value)
                graph = value.get("@graph")
                if graph is not None:
                    visit(graph, depth + 1)

        for raw in raw_blocks:
            text = raw.strip()
            if not text:
                continue
            try:
                visit(json.loads(text))
            except (ValueError, RecursionError):
                continue
        return objects

    def meta_values(self, *names: str) -> list[str]:
        """Content of ``<meta>`` elements whose name/property/http-equiv matches."""
        wanted = {n.lower() for n in names}
        values = []
        for meta in self.metas:
            key = (meta.get("name") or meta.get("property") or meta.get("http-equiv") or "").lower()
            if key in wanted and meta.get("content") is not None:
                values.append(meta["content"].strip())
        return values

    def links_with_rel(self, rel: str) -> list[dict[str, str]]:
        rel = rel.lower()
        return [link for link in self.links if rel in link.get("rel", "").lower().split()]

    def anchors_with_rel(self, rel: str) -> list[Anchor]:
        rel = rel.lower()
        return [anchor for anchor in self.anchors if rel in anchor.rel]

    def absolute(self, href: str | None) -> str | None:
        return resolve_href(self.base_url, href) if self.base_url else None

    def internal_links(self) -> list[str]:
        if not self.base_url:
            return []
        host = host_of(self.base_url)
        seen: dict[str, None] = {}
        for anchor in self.anchors:
            if anchor.url and host_of(anchor.url) == host:
                seen.setdefault(anchor.url, None)
        return list(seen)

    def external_links(self) -> list[str]:
        if not self.base_url:
            return []
        host = host_of(self.base_url)
        seen: dict[str, None] = {}
        for anchor in self.anchors:
            if anchor.url and host_of(anchor.url) != host:
                seen.setdefault(anchor.url, None)
        return list(seen)

    # -- text ---------------------------------------------------------------
    def visible_text(self) -> str:
        return "\n".join(line for line, *_ in self._lines)

    def footer_text(self) -> str:
        return "\n".join(line for line, _boiler, _main, footer in self._lines if footer)

    def _main_scope(self) -> str:
        """Which lines :meth:`main_text` uses: ``main``, ``body`` (non-boilerplate) or ``all``."""
        if sum(len(line) + 1 for line, _b, is_main, _f in self._lines if is_main) >= 201:
            return "main"
        if sum(len(line) + 1 for line, boiler, _m, _f in self._lines if not boiler) >= 101:
            return "body"
        return "all"

    def main_text(self) -> str:
        """Best-effort main content: ``<main>``/``<article>`` or non-boilerplate text."""
        scope = self._main_scope()
        if scope == "main":
            return "\n".join(line for line, _b, is_main, _f in self._lines if is_main)
        if scope == "body":
            return "\n".join(line for line, boiler, _m, _f in self._lines if not boiler)
        return self.visible_text()

    def link_text_ratio(self) -> float:
        """Share of visible characters that belong to link texts."""
        total = sum(len(line) for line, *_ in self._lines)
        if not total:
            return 0.0
        linked = sum(len(anchor.text) for anchor in self.anchors)
        return min(1.0, linked / total)

    def main_link_text_ratio(self) -> float:
        """Share of the main content's characters (see :meth:`main_text`) in link texts.

        Navigation, language lists and footers do not count: on an encyclopaedia article
        they hold most of the page's links.
        """
        scope = self._main_scope()
        if scope == "all":
            return self.link_text_ratio()
        text = self.main_text()
        if not text:
            return 0.0
        if scope == "main":
            linked = sum(len(anchor.text) for anchor in self.anchors if anchor.in_main)
        else:
            linked = sum(len(anchor.text) for anchor in self.anchors if not anchor.in_boilerplate)
        return min(1.0, linked / len(text))


def strip_shared_lines(texts: Sequence[str], *, min_share: float = 0.4, long_line: int = 100) -> list[str]:
    """Remove the lines that several of *texts* (pages of one site) have in common.

    Menus, sidebars, cookie notices and footers repeat on every page of a site; they say
    nothing about its content and would be removed by any corpus pipeline. A line counts
    as shared when it appears on at least two pages and on ``min_share`` of them; a line
    longer than *long_line* characters only when it appears on at least three pages (a
    home page often repeats the first paragraphs of the article that a sample links to).
    """
    if len(texts) < 2:
        return list(texts)
    needed = max(2, -(-int(min_share * 100) * len(texts) // 100))
    pages: dict[str, int] = {}
    for text in texts:
        for line in {re.sub(r"\s+", " ", line).strip() for line in text.splitlines()}:
            if line:
                pages[line] = pages.get(line, 0) + 1
    shared = {
        line for line, count in pages.items() if count >= needed and (len(line) <= long_line or count >= max(3, needed))
    }
    if not shared:
        return list(texts)
    return [
        "\n".join(line for line in text.splitlines() if re.sub(r"\s+", " ", line).strip() not in shared)
        for text in texts
    ]


def extract_main_text(markup: str, url: str | None = None, backend: str = "auto") -> str:
    """Extract the main text of an HTML page.

    ``backend`` is ``"builtin"``, ``"trafilatura"`` or ``"auto"`` (trafilatura when
    installed, otherwise the built-in extractor).
    """
    if backend in ("auto", "trafilatura"):
        try:
            with warnings.catch_warnings():
                # trafilatura's downloader probes urllib3's optional SOCKS support on import;
                # we only use its extractor, so the resulting DependencyWarning is noise.
                warnings.simplefilter("ignore")
                import trafilatura
        except ImportError:
            if backend == "trafilatura":
                raise
        else:
            extracted = trafilatura.extract(markup, url=url, include_comments=False)
            if extracted:
                return str(extracted)
    return HtmlDocument(markup, base_url=url).main_text()
