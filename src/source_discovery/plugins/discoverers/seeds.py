"""Seed discoverer: URLs listed in the profile or in seed files."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field

from source_discovery.core.errors import ConfigError
from source_discovery.core.models import Candidate, SourceKind
from source_discovery.core.plugin import Params
from source_discovery.discovery.base import Discoverer, DiscoveryContext


class SeedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    kind: str = SourceKind.WEBSITE
    title: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SeedsParams(Params):
    urls: list[str] = Field(default_factory=list)
    items: list[SeedItem] = Field(default_factory=list)
    files: list[str] = Field(
        default_factory=list,
        description="Text files with one 'url [| kind [| title]]' per line; '#' starts a comment.",
    )
    kind: str = SourceKind.WEBSITE
    priority_hint: float = 0.5


def parse_seed_lines(text: str, default_kind: str) -> list[SeedItem]:
    items: list[SeedItem] = []
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        items.append(
            SeedItem(
                url=parts[0],
                kind=parts[1] if len(parts) > 1 and parts[1] else default_kind,
                title=parts[2] if len(parts) > 2 and parts[2] else None,
            )
        )
    return items


class SeedsDiscoverer(Discoverer):
    """Emits manually curated seed URLs."""

    name: ClassVar[str] = "seeds"
    version: ClassVar[str] = "1.0.0"
    Params = SeedsParams
    params: SeedsParams

    def load(self) -> list[SeedItem]:
        items = [SeedItem(url=url, kind=self.params.kind) for url in self.params.urls]
        items.extend(self.params.items)
        for name in self.params.files:
            path = self.env.resolve_path(name)
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise ConfigError(f"discoverer {self.id!r}: cannot read seed file {path}: {exc}") from exc
            items.extend(parse_seed_lines(text, self.params.kind))
        return items

    async def discover(self, ctx: DiscoveryContext) -> AsyncIterator[Candidate]:
        for rank, item in enumerate(self.load(), start=1):
            yield ctx.candidate(
                item.url,
                kind=item.kind,
                title=item.title,
                metadata=item.metadata,
                query="seed",
                rank=rank,
                priority_hint=self.params.priority_hint,
            )
