"""RSL probe (Really Simple Licensing 1.0): machine-readable licence terms.

RSL documents are discovered from robots.txt ``License:`` directives, ``<link
rel="license" type="application/rsl+xml">`` and ``Link`` headers. Parsing is
namespace-agnostic and tolerant; unknown elements are ignored.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from defusedxml import ElementTree
from pydantic import Field

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Probe, ProbeContext

_LINK_HEADER = re.compile(r"<([^>]+)>\s*;([^,]*)")
USAGE_GROUPS = {
    "ai_train": ("ai-train", "ai-all", "all"),
    "ai_input": ("ai-input", "ai-all", "all"),
    "ai_index": ("ai-index", "ai-all", "all"),
    "search": ("search", "all"),
}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_rsl(content: bytes) -> list[dict[str, Any]]:
    """Return one entry per ``<content>`` element (or one for a bare ``<license>``)."""
    root = ElementTree.fromstring(content)
    entries: list[dict[str, Any]] = []
    contents = [el for el in root.iter() if _local(el.tag) == "content"] or [root]
    for content_el in contents:
        permits: list[str] = []
        prohibits: list[str] = []
        payments: list[str] = []
        for element in content_el.iter():
            name = _local(element.tag)
            kind = (element.get("type") or "").lower()
            if name in ("permits", "prohibits") and kind in ("usage", ""):
                tokens = (element.text or "").lower().replace(",", " ").split()
                (permits if name == "permits" else prohibits).extend(tokens)
            elif name == "payment":
                payments.append(kind or "unspecified")
        entries.append(
            {
                "content_url": content_el.get("url"),
                "permits": sorted(set(permits)),
                "prohibits": sorted(set(prohibits)),
                "payment": sorted(set(payments)),
            }
        )
    return entries


def effective_usage(entry: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for usage, tokens in USAGE_GROUPS.items():
        if any(t in entry["prohibits"] for t in tokens):
            result[usage] = "prohibited"
        elif any(t in entry["permits"] for t in tokens):
            result[usage] = "permitted"
        elif entry["permits"] and usage not in result:
            # A non-empty permit list that omits a usage implicitly excludes it.
            result[usage] = "prohibited"
    return result


class RslParams(Params):
    max_documents: int = Field(default=3)


class RslProbe(Probe):
    """Fetches RSL licence documents and summarises permitted and prohibited usages."""

    name: ClassVar[str] = "rsl"
    provides: ClassVar[str] = "rsl"
    version: ClassVar[str] = "1.0.0"
    Params = RslParams
    params: RslParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        robots = await ctx.require("robots")
        meta = await ctx.require("html_meta")
        page = await ctx.require("page")
        urls: list[str] = []
        if robots is not None and not robots.is_error:
            urls.extend(robots.data.get("licenses", []))
        if meta is not None and not meta.is_error:
            urls.extend(meta.data.get("rsl_links", []))
        if page is not None and not page.is_error:
            link_header = page.data.get("headers", {}).get("link")
            values = link_header if isinstance(link_header, list) else [link_header] if link_header else []
            for value in values:
                for target, attributes in _LINK_HEADER.findall(value):
                    lowered = attributes.lower()
                    if "license" in lowered and "rsl" in lowered:
                        urls.append(target)
        urls = list(dict.fromkeys(u for u in urls if u.startswith(("http://", "https://"))))
        licenses: list[dict[str, Any]] = []
        errors: list[str] = []
        artifacts = []
        for url in urls[: self.params.max_documents]:
            result, ref = await ctx.fetch(
                url, max_bytes=2_000_000, headers={"Accept": "application/rsl+xml, application/xml"}
            )
            if not result.ok:
                errors.append(f"{url}: {result.error or result.status}")
                continue
            try:
                entries = parse_rsl(result.content)
            except Exception as exc:
                errors.append(f"{url}: unparseable ({type(exc).__name__})")
                continue
            artifacts.append(ref)
            for entry in entries:
                licenses.append({"url": url, **entry, "usage": effective_usage(entry)})
        selected = None
        for entry in licenses:
            target = entry.get("content_url") or ""
            if target and ctx.source.uri.startswith(target.rstrip("*")):
                selected = entry
                break
        if selected is None and licenses:
            selected = licenses[0]
        usage = selected["usage"] if selected else {}
        payments = selected["payment"] if selected else []
        data: dict[str, Any] = {
            "found": bool(licenses),
            "urls": urls,
            "licenses": licenses[:20],
            "ai_train": usage.get("ai_train", "unknown"),
            "ai_input": usage.get("ai_input", "unknown"),
            "ai_index": usage.get("ai_index", "unknown"),
            "search": usage.get("search", "unknown"),
            "payment": payments,
            "payment_required": (any(p not in ("free", "attribution") for p in payments) if payments else None),
            "errors": errors,
        }
        derived = [e.id for e in (robots, meta, page) if e is not None]
        return self.draft(ctx, data, artifacts=artifacts, derived_from=derived)
