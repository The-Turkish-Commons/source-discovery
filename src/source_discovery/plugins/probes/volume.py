"""Volume probe: estimates how much content a source offers (sitemaps, claims, samples)."""

from __future__ import annotations

import zlib
from typing import Any, ClassVar

from defusedxml import ElementTree
from pydantic import Field

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.core.urls import origin_of
from source_discovery.verification.base import Probe, ProbeContext


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _gunzip(content: bytes, limit: int) -> bytes:
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    return decompressor.decompress(content, limit)


def parse_sitemap(content: bytes) -> tuple[str, list[str], list[str]]:
    """Return ``(type, locations, lastmods)``; type is ``urlset`` or ``sitemapindex``."""
    root = ElementTree.fromstring(content)
    kind = _local(root.tag)
    locations: list[str] = []
    lastmods: list[str] = []
    for child in root:
        for element in child:
            name = _local(element.tag)
            if name == "loc" and element.text:
                locations.append(element.text.strip())
            elif name == "lastmod" and element.text:
                lastmods.append(element.text.strip())
    return kind, locations, lastmods


class VolumeParams(Params):
    max_sitemaps: int = 5
    max_sitemap_bytes: int = 20_000_000
    default_sitemaps: list[str] = Field(
        default_factory=lambda: ["/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml"]
    )
    tokens_per_byte: float = 0.25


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
        visited: set[str] = set()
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
                kind, locations, mods = parse_sitemap(content)
            except Exception as exc:  # malformed XML, entities rejected by defusedxml …
                entry["error"] = f"unparseable sitemap: {type(exc).__name__}"
                continue
            artifacts.append(ref)
            entry.update({"type": kind, "entries": len(locations), "truncated": result.truncated})
            lastmods.extend(mods)
            if kind == "sitemapindex":
                is_index = True
                child_total += len(locations)
                queue.extend(locations)
            else:
                url_count += len(locations)
                if is_index:
                    child_seen += 1
            if url in defaults:
                # Found a sitemap at a default location: skip the other guesses.
                queue = [u for u in queue if u not in defaults]
        estimated_urls = url_count
        if is_index and child_seen:
            estimated_urls = round(url_count / child_seen * child_total)
        text_lengths = [len(s.text.encode("utf-8")) for s in samples if s.text]
        avg_text = round(sum(text_lengths) / len(text_lengths)) if text_lengths else None
        declared_data = declared.data if declared is not None and not declared.is_error else {}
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
        data["scope"] = "site"
        data["text_bytes"] = estimated_text
        confidence = 0.8 if (url_count or declared_bytes) else 0.3
        return self.draft(
            ctx, data, artifacts=artifacts, derived_from=derived, method="heuristic", confidence=confidence
        )

    async def _record(self, ctx: ProbeContext) -> EvidenceDraft:
        """A record's volume: its content or declared sizes, never the host's sitemaps."""
        declared = await ctx.require("declared")
        content = await ctx.require("content")
        declared_data = declared.data if declared is not None and not declared.is_error else {}
        content_data = content.data if content is not None and not content.is_error else {}
        text_bytes = content_data.get("text_bytes")
        data_bytes = content_data.get("data_bytes")
        declared_bytes = declared_data.get("size_bytes")
        best = text_bytes or data_bytes or declared_bytes
        basis = "content" if text_bytes else "platform" if data_bytes else "declared" if declared_bytes else None
        data: dict[str, Any] = {
            "scope": "record",
            "sitemaps_checked": [],
            "declared_bytes": declared_bytes,
            "declared_records": declared_data.get("records") or content_data.get("records"),
            "declared_files": declared_data.get("files"),
            "text_bytes": text_bytes,
            "data_bytes": data_bytes,
            "by_language": content_data.get("by_language") or {},
            "estimated_pages": None,
            "estimated_text_bytes": None,
            "estimated_tokens": round(best * self.params.tokens_per_byte) if best else None,
            "basis": basis,
        }
        derived = [e.id for e in (declared, content) if e is not None]
        confidence = 0.9 if text_bytes else (0.7 if (data_bytes or declared_bytes) else 0.2)
        return self.draft(ctx, data, derived_from=derived, method="heuristic", confidence=confidence)
