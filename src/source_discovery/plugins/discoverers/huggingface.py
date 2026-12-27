"""Hugging Face Hub discoverer: datasets (or models) via the public Hub API."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.core.errors import FetchError
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.plugins.discoverers._util import as_count, as_list, log_hint

_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?')
DEFAULT_EXPAND = (
    "author",
    "cardData",
    "disabled",
    "downloads",
    "gated",
    "lastModified",
    "likes",
    "mainSize",
    "private",
    "tags",
)


class HuggingFaceParams(Params):
    endpoint: str = "https://huggingface.co/api"
    repo_type: Literal["datasets", "models", "spaces"] = "datasets"
    search: str | None = None
    filters: list[str] = Field(default_factory=list, description="Hub tags, e.g. 'language:tr', 'license:cc-by-4.0'.")
    author: str | None = None
    sort: str = "downloads"
    page_size: int = Field(default=100, ge=1, le=1000)
    max_results: int = 1000
    skip_gated: bool = False
    min_languages: int | None = Field(
        default=None, description="Skip repositories tagged with fewer languages (e.g. 4: multilingual only)."
    )
    max_languages: int | None = Field(
        default=None,
        description=(
            "Skip repositories tagged with more languages (e.g. 3: mostly monolingual). Large "
            "multilingual collections can be listed by a second discoverer with min_languages."
        ),
    )
    exclude_modalities: list[str] = Field(
        default_factory=list, description="Skip repositories with any of these 'modality:' tags, e.g. audio, image."
    )
    exclude_tasks: list[str] = Field(
        default_factory=list,
        description="Skip repositories with any of these 'task_categories:', e.g. automatic-speech-recognition.",
    )
    max_config_sizes: int = Field(
        default=500, description="Sizes of at most this many configurations are kept from the dataset card."
    )
    expand: list[str] = Field(
        default_factory=lambda: list(DEFAULT_EXPAND),
        description=(
            "Fields requested from the Hub API ('expand[]'); 'mainSize' gives the size of the repository. "
            "Empty: request 'full=true' instead (for mirrors that do not support 'expand')."
        ),
    )


def tags_with(tags: list[str], prefix: str) -> list[str]:
    return [t.split(":", 1)[1] for t in tags if isinstance(t, str) and t.startswith(prefix + ":")]


def card_sizes(card: dict[str, Any], limit: int) -> dict[str, list[int]]:
    """``{config: [bytes, rows]}`` from the ``dataset_info`` of a dataset card.

    Cards are written by hand: a count such as ``num_examples: 1000+`` is read as 1000, a value
    that does not say a count (``10K``) as 0 (``as_count``), and a part that is not where it
    belongs is skipped.
    """
    info = card.get("dataset_info")
    entries = info if isinstance(info, list) else [info] if isinstance(info, dict) else []
    sizes: dict[str, list[int]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("config_name") or "default")
        splits = [s for s in as_list(entry.get("splits")) if isinstance(s, dict)]
        size = [sum(as_count(s.get("num_bytes")) for s in splits), sum(as_count(s.get("num_examples")) for s in splits)]
        if not size[0]:
            size[0] = as_count(entry.get("dataset_size"))
        sizes[name] = size
        if len(sizes) >= limit:
            break
    return sizes


def item_claims(item: dict[str, Any], max_configs: int = 500) -> dict[str, Any]:
    tags = [t for t in as_list(item.get("tags")) if isinstance(t, str)]
    card = item.get("cardData")
    card = card if isinstance(card, dict) else {}
    licenses = tags_with(tags, "license") or as_list(card.get("license"))
    languages = tags_with(tags, "language") or as_list(card.get("language"))
    sizes = tags_with(tags, "size_categories")
    configs = card_sizes(card, max_configs)
    total_bytes = sum(size[0] for size in configs.values())
    total_rows = sum(size[1] for size in configs.values())
    return {
        "license": licenses[0] if len(licenses) == 1 else None,
        "licenses": licenses if len(licenses) > 1 else None,
        "languages": languages,
        "updated": item.get("lastModified"),
        "downloads": item.get("downloads"),
        "likes": item.get("likes"),
        "gated": bool(item.get("gated")),
        "size_category": sizes[0] if sizes else None,
        "formats": tags_with(tags, "format"),
        "task_categories": tags_with(tags, "task_categories")[:10],
        "modalities": tags_with(tags, "modality"),
        "publisher": item.get("author"),
        "size_bytes": total_bytes or None,
        "records": total_rows or None,
        "config_sizes": configs or None,
        "repo_bytes": item.get("mainSize") if isinstance(item.get("mainSize"), int) else None,
    }


class HuggingFaceDiscoverer(Discoverer):
    """Lists Hub repositories matching tags/search and emits their pages."""

    name: ClassVar[str] = "huggingface"
    version: ClassVar[str] = "1.0.0"
    Params = HuggingFaceParams
    params: HuggingFaceParams

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        limit = min(self.params.max_results, ctx.limit)
        url: str | None = f"{self.params.endpoint.rstrip('/')}/{self.params.repo_type}"
        first: list[tuple[str, Any]] = [
            ("limit", self.params.page_size),
            ("sort", self.params.sort),
            ("direction", "-1"),
        ]
        if self.params.expand:
            first.extend(("expand[]", field) for field in self.params.expand)
        else:
            first.append(("full", "true"))
        if self.params.search:
            first.append(("search", self.params.search))
        if self.params.author:
            first.append(("author", self.params.author))
        first.extend(("filter", f) for f in self.params.filters)
        params: list[tuple[str, Any]] | None = first
        query = " ".join([self.params.search or "", *self.params.filters]).strip()
        prefix = {"datasets": "datasets/", "models": "", "spaces": "spaces/"}[self.params.repo_type]
        kind = {"datasets": SourceKind.DATASET, "models": SourceKind.OTHER, "spaces": SourceKind.OTHER}[
            self.params.repo_type
        ]
        seen = 0
        while url and seen < limit:
            result = await ctx.get(url, params=params, max_bytes=50_000_000)
            if not result.ok:
                raise FetchError(f"{result.final_url}: {result.error or f'HTTP {result.status}'}")
            items = result.json()
            if not isinstance(items, list) or not items:
                return
            for item in items:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                if item.get("private") or item.get("disabled"):
                    continue
                if self.params.skip_gated and item.get("gated"):
                    continue
                try:
                    if not self._wanted(item):
                        continue
                    claims = item_claims(item, self.params.max_config_sizes)
                    card = item.get("cardData")
                    name = card.get("pretty_name") if isinstance(card, dict) else None
                    candidate = ctx.candidate(
                        f"https://huggingface.co/{prefix}{item['id']}",
                        kind=kind,
                        title=str(item["id"]),
                        description=name if isinstance(name, str) else None,
                        metadata=claims,
                        query=query,
                        rank=seen + 1,
                        priority_hint=log_hint(as_count(item.get("downloads")), 100_000),
                    )
                except (TypeError, ValueError, AttributeError, LookupError, ArithmeticError) as exc:
                    # Cards are written by hand: one record that cannot be read costs that record, not the list.
                    ctx.log.warning(
                        "discoverer %s: skipped %s: %s: %s", ctx.discoverer_id, item["id"], type(exc).__name__, exc
                    )
                    continue
                seen += 1
                yield candidate
                if seen >= limit:
                    return
            link = result.header("link") or ""
            match = _NEXT.search(link)
            url, params = (match.group(1), None) if match else (None, None)

    def _wanted(self, item: dict[str, Any]) -> bool:
        tags = [t for t in as_list(item.get("tags")) if isinstance(t, str)]
        count = len(tags_with(tags, "language"))
        if self.params.min_languages is not None and count < self.params.min_languages:
            return False
        if self.params.max_languages is not None and count > self.params.max_languages:
            return False
        if set(tags_with(tags, "modality")) & set(self.params.exclude_modalities):
            return False
        return not set(tags_with(tags, "task_categories")) & set(self.params.exclude_tasks)
