"""Volume probe: estimates how much content a source offers (sitemaps, claims, samples)."""

from __future__ import annotations

import zlib
from typing import Any, ClassVar

from defusedxml import ElementTree
from pydantic import Field

from source_discovery.core.languages import sibling_languages, tag_language
from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.core.urls import origin_of
from source_discovery.verification.base import Probe, ProbeContext, path_language


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _gunzip(content: bytes, limit: int) -> bytes:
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


def _language_shares(
    pages: dict[str, int], page_total: int, children: dict[str, int], child_total: int, *, min_pages: int = 20
) -> tuple[dict[str, float], str | None]:
    """Share of each language among a multilingual site's pages, from its sitemaps.

    Child sitemaps per language (an index listing sitemap-tr.xml and sitemap-en.xml) are
    counted when most children name a language: the sampled children may all be in one
    language. Otherwise the languages of the sampled page URLs count, when most of them
    have one. A site with one language, or without language sections, has no shares.
    """
    if child_total and len(children) >= 2 and sum(children.values()) >= 0.5 * child_total:
        return {code: count / child_total for code, count in children.items()}, "sitemap names"
    if page_total >= min_pages and len(pages) >= 2 and sum(pages.values()) >= 0.5 * page_total:
        return {code: count / page_total for code, count in pages.items()}, "page URLs"
    return {}, None


def _int_header(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


class VolumeParams(Params):
    max_sitemaps: int = 5
    max_sitemap_bytes: int = 20_000_000
    default_sitemaps: list[str] = Field(
        default_factory=lambda: ["/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml"]
    )
    tokens_per_byte: float = 0.25
    platform_statistics: bool = Field(
        default=True,
        description=(
            "Ask the site's platform how much it holds when its sitemaps do not say: the MediaWiki "
            "API (number of articles) and the WordPress REST API (number of posts and pages), found "
            "through the landing page's EditURI and api.w.org links."
        ),
    )
    min_sitemap_urls: int = Field(
        default=100,
        description="Sitemaps listing fewer URLs (or news sitemaps) are treated as possibly incomplete.",
    )
    platform_sample: int = Field(
        default=20,
        ge=0,
        le=50,
        description=(
            "Random MediaWiki articles whose size (wikitext bytes) gives the average page size; "
            "0 uses the sampled pages instead."
        ),
    )


class VolumeProbe(Probe):
    """Counts sitemap URLs, reads declared sizes and extrapolates text volume."""

    name: ClassVar[str] = "volume"
    provides: ClassVar[str] = "volume"
    version: ClassVar[str] = "1.0.0"
    Params = VolumeParams
    params: VolumeParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        if ctx.scope == "record":
            return await self._record(ctx)
        robots = await ctx.require("robots")
        declared = await ctx.require("declared")
        samples = await ctx.samples()
        derived = [e.id for e in (robots, declared) if e is not None]
        queue: list[str] = []
        if robots is not None and not robots.is_error:
            queue.extend(robots.data.get("sitemaps", []))
        defaults: set[str] = set()
        if not queue and ctx.source.kind in ("website", "collection"):
            origin = origin_of(ctx.source.uri)
            defaults = {origin + path for path in self.params.default_sitemaps}
            queue.extend(origin + path for path in self.params.default_sitemaps)
        checked: list[dict[str, Any]] = []
        artifacts = []
        url_count = 0
        child_total = 0
        child_seen = 0
        lastmods: list[str] = []
        is_index = False
        news_sitemaps = 0
        visited: set[str] = set()
        # Languages of the listed pages and of the child sitemaps (sitemap-tr.xml, /en/sitemap.xml).
        page_languages: dict[str, int] = {}
        child_languages: dict[str, int] = {}
        while queue and len(checked) < self.params.max_sitemaps:
            url = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            result, ref = await ctx.fetch(url, max_bytes=self.params.max_sitemap_bytes)
            entry: dict[str, Any] = {"url": url, "status": result.status, "error": result.error}
            checked.append(entry)
            if not result.ok or not result.content:
                continue
            content = result.content
            if content[:2] == b"\x1f\x8b":
                content = _gunzip(content, self.params.max_sitemap_bytes)
            try:
                kind, locations, mods, news, languages = parse_sitemap_languages(content)
            except Exception as exc:  # malformed XML, entities rejected by defusedxml …
                entry["error"] = f"unparseable sitemap: {type(exc).__name__}"
                continue
            artifacts.append(ref)
            entry.update({"type": kind, "entries": len(locations), "truncated": result.truncated})
            if news:
                entry["news"] = True
                news_sitemaps += 1
            lastmods.extend(mods)
            if kind == "sitemapindex":
                is_index = True
                child_total += len(locations)
                queue.extend(locations)
                named = sibling_languages(locations)
                for location in locations:
                    code = path_language(location) or next(iter(named.get(location) or []), None)
                    if code:
                        child_languages[code] = child_languages.get(code, 0) + 1
            else:
                url_count += len(locations)
                for code in languages:
                    if code:
                        page_languages[code] = page_languages.get(code, 0) + 1
                if is_index:
                    child_seen += 1
            if url in defaults:
                # Found a sitemap at a default location: skip the other guesses.
                queue = [u for u in queue if u not in defaults]
        estimated_urls = url_count
        if is_index and child_seen:
            estimated_urls = round(url_count / child_seen * child_total)
        # The landing page is a portal more often than a typical page: leave it out when
        # other pages were sampled.
        typical = samples[1:] if len(samples) > 1 else samples
        text_lengths = [len(s.text.encode("utf-8")) for s in typical if s.text]
        avg_text = round(sum(text_lengths) / len(text_lengths)) if text_lengths else None
        declared_data = declared.data if declared is not None and not declared.is_error else {}
        truncated = any(entry.get("truncated") for entry in checked)
        incomplete = bool(estimated_urls) and (
            news_sitemaps > 0 or estimated_urls < self.params.min_sitemap_urls or truncated
        )
        platform: dict[str, Any] | None = None
        from_platform = False
        if self.params.platform_statistics and (not estimated_urls or incomplete):
            platform = await self._platform_statistics(ctx)
            if platform is not None:
                artifacts.extend(platform.pop("artifacts", []))
                total = platform.get("total")
                if isinstance(total, int) and total > estimated_urls:
                    estimated_urls, incomplete, from_platform = total, False, True
                    if platform.get("avg_bytes"):
                        avg_text = int(platform["avg_bytes"])  # random pages, not linked ones
        estimated_pages = estimated_urls or None
        estimated_text = None
        if estimated_pages and avg_text:
            estimated_text = estimated_pages * avg_text
        declared_bytes = declared_data.get("size_bytes")
        best_bytes = declared_bytes or estimated_text
        data: dict[str, Any] = {
            "sitemaps_checked": checked,
            "sitemap_index": is_index,
            "sitemap_urls": url_count,
            "sitemap_estimated_urls": estimated_urls,
            "latest_lastmod": max(lastmods) if lastmods else None,
            "declared_bytes": declared_bytes,
            "declared_records": declared_data.get("records"),
            "declared_files": declared_data.get("files"),
            "avg_text_bytes": avg_text,
            "estimated_pages": estimated_pages,
            "estimated_text_bytes": estimated_text,
            "estimated_tokens": round(best_bytes * self.params.tokens_per_byte) if best_bytes else None,
        }
        shares, languages_from = _language_shares(page_languages, url_count, child_languages, child_total)
        if shares:
            data["by_language"] = {
                code: {
                    "share": round(share, 4),
                    "urls": round((estimated_urls or 0) * share),
                    "bytes": round(best_bytes * share) if best_bytes else 0,
                }
                for code, share in sorted(shares.items(), key=lambda kv: -kv[1])[:40]
            }
            data["languages_from"] = languages_from
        data["scope"] = "site"
        data["text_bytes"] = estimated_text
        data["platform"] = platform
        data["incomplete"] = incomplete
        data["basis"] = (
            "declared" if declared_bytes else "platform" if from_platform else "sitemaps" if url_count else None
        )
        confidence = 0.8 if (url_count or declared_bytes or data["basis"] == "platform") else 0.3
        return self.draft(
            ctx, data, artifacts=artifacts, derived_from=derived, method="heuristic", confidence=confidence
        )

    async def _platform_statistics(self, ctx: ProbeContext) -> dict[str, Any] | None:
        """Content counts published by the site's platform (MediaWiki, WordPress).

        Returns ``{platform, url, counts, total}`` where ``total`` is the number of content
        pages (MediaWiki articles; WordPress posts plus pages), or ``None`` when no platform
        API is advertised on the landing page.
        """
        document = await ctx.document()
        if document is None:
            return None
        for link in document.links_with_rel("EditURI"):
            api = document.absolute(link.get("href"))
            if not api or "api.php" not in api:
                continue
            url = api.split("?", 1)[0] + "?action=query&meta=siteinfo&siprop=statistics&format=json"
            result, ref = await ctx.fetch(url, purpose="api")
            found: dict[str, Any] = {"platform": "mediawiki", "url": url, "counts": {}, "total": None}
            if not result.ok:
                found["error"] = result.error or f"HTTP {result.status}"
                return found
            try:
                payload = result.json()
            except ValueError:
                payload = None
            stats = payload.get("query", {}).get("statistics", {}) if isinstance(payload, dict) else {}
            counts = {k: v for k, v in stats.items() if k in ("articles", "pages") and isinstance(v, int)}
            found.update(counts=counts, total=counts.get("articles"), artifacts=[ref] if ref else [])
            if counts.get("articles") and self.params.platform_sample:
                # The size of random articles: pages linked from a main page are longer
                # than most (featured articles, portals).
                sample_url = (
                    api.split("?", 1)[0] + "?action=query&generator=random&grnnamespace=0"
                    f"&grnlimit={self.params.platform_sample}&prop=info&format=json"
                )
                result, _ = await ctx.fetch(sample_url, purpose="api", archive=False)
                try:
                    pages = (result.json() or {}).get("query", {}).get("pages", {}) if result.ok else {}
                except ValueError:
                    pages = {}
                lengths = [p.get("length") for p in pages.values() if isinstance(p, dict)]
                sizes = [n for n in lengths if isinstance(n, int) and n > 0]
                if sizes:
                    found["avg_bytes"] = round(sum(sizes) / len(sizes))
                    found["sampled"] = len(sizes)
            return found
        for link in document.links_with_rel("https://api.w.org/"):
            api = document.absolute(link.get("href"))
            if not api:
                continue
            base = api if api.endswith("/") else api + "/"
            wp_counts: dict[str, int | None] = {}
            for kind in ("posts", "pages"):
                result, _ = await ctx.fetch(f"{base}wp/v2/{kind}?per_page=1&_fields=id", purpose="api", archive=False)
                wp_counts[kind] = _int_header(result.header("x-wp-total")) if result.ok else None
            total = sum(v for v in wp_counts.values() if v)
            return {"platform": "wordpress", "url": base, "counts": wp_counts, "total": total or None}
        return None

    async def _record(self, ctx: ProbeContext) -> EvidenceDraft:
        """A record's volume: its content or declared sizes, never the host's sitemaps."""
        declared = await ctx.require("declared")
        content = await ctx.require("content")
        declared_data = declared.data if declared is not None and not declared.is_error else {}
        content_data = content.data if content is not None and not content.is_error else {}
        plain_text_bytes = content_data.get("text_bytes")
        contained = content_data.get("contained_text_bytes")
        # Text in plain-text files (counted) and in opened archives and documents (counted or extrapolated).
        text_bytes = (plain_text_bytes or 0) + (contained or 0) if (plain_text_bytes or contained is not None) else None
        data_bytes = content_data.get("data_bytes")
        declared_bytes = declared_data.get("size_bytes")
        # When the content probe sorted the files, binary files (archives, PDFs, spreadsheets)
        # are known not to be text: the declared size of all files is no estimate of it.
        fallback = None if content_data.get("files_classified") else declared_bytes
        best = text_bytes or data_bytes or fallback
        basis = "content" if text_bytes else "platform" if data_bytes else "declared" if fallback else None
        if "unopened_bytes" in content_data:
            unopened = content_data.get("unopened_bytes")
        else:
            unopened = sum(content_data.get(k) or 0 for k in ("archive_bytes", "document_bytes", "table_bytes"))
        scanned = content_data.get("scanned_bytes")
        data: dict[str, Any] = {
            "scope": "record",
            "sitemaps_checked": [],
            "declared_bytes": declared_bytes,
            "declared_records": declared_data.get("records") or content_data.get("records"),
            "declared_files": declared_data.get("files"),
            "text_bytes": text_bytes,
            "plain_text_bytes": plain_text_bytes,
            "contained_text_bytes": contained,
            "text_estimated": bool(contained) and not content_data.get("text_exact", False),
            "data_bytes": data_bytes,
            "unopened_bytes": unopened or None,
            "unopened_formats": content_data.get("unopened_formats") or [],
            "scanned_bytes": scanned or None,
            "opened_files": len(content_data.get("opened") or []),
            "files_classified": bool(content_data.get("files_classified")),
            # Sorted files of which none can hold text (audio, images, code …), archives
            # included once opened: an archive of recordings holds no text either.
            "no_text": bool(
                content_data.get("files_classified")
                and content_data.get("files")
                and not text_bytes
                and not unopened
                and not scanned
            ),
            "files": content_data.get("files"),
            "other_formats": list(
                dict.fromkeys([*(content_data.get("other_formats") or []), *(content_data.get("inner_formats") or [])])
            )[:5],
            "by_language": content_data.get("by_language") or {},
            "estimated_pages": None,
            "estimated_text_bytes": None,
            "estimated_tokens": round(best * self.params.tokens_per_byte) if best else None,
            "basis": basis,
        }
        derived = [e.id for e in (declared, content) if e is not None]
        confidence = 0.9 if text_bytes else (0.7 if (data_bytes or fallback) else 0.2)
        return self.draft(ctx, data, derived_from=derived, method="heuristic", confidence=confidence)
