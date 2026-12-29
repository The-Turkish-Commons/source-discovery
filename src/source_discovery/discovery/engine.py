"""Discovery engine: runs discoverers, normalises, filters and stores candidates."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from source_discovery.config.schema import DiscovererConfig, DiscoveryConfig
from source_discovery.core.errors import SourceDiscoveryError
from source_discovery.core.models import Candidate, Source
from source_discovery.core.plugin import PluginEnv, PluginKind, PluginRegistry
from source_discovery.core.urls import host_matches, host_of, normalize_url, site_root, source_id_for
from source_discovery.discovery.base import Discoverer, DiscoveryContext
from source_discovery.evidence.base import EvidenceStore
from source_discovery.http.fetcher import Fetcher
from source_discovery.storage.catalog import Catalog

__all__ = ["DiscoveryEngine", "DiscoveryStats", "candidate_to_source"]

logger = logging.getLogger(__name__)


@dataclass
class DiscoveryStats:
    emitted: int = 0
    new: int = 0
    updated: int = 0
    filtered: int = 0
    invalid: int = 0
    errors: list[str] = field(default_factory=list)
    by_discoverer: dict[str, dict[str, int]] = field(default_factory=dict)
    new_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "emitted": self.emitted,
            "new": self.new,
            "updated": self.updated,
            "filtered": self.filtered,
            "invalid": self.invalid,
            "errors": list(self.errors),
            "by_discoverer": self.by_discoverer,
        }


def candidate_to_source(
    candidate: Candidate, *, unit: str = "keep", kind: str | None = None, discoverer_id: str | None = None
) -> Source:
    """Normalise a candidate into a catalog source (raises ValueError for bad URLs)."""
    uri = normalize_url(candidate.uri, default_scheme="https")
    if unit == "site":
        uri = site_root(uri)
    metadata: dict[str, Any] = dict(candidate.metadata)
    if discoverer_id:
        metadata = {**metadata, "claims": {discoverer_id: dict(candidate.metadata)}}
    return Source(
        id=source_id_for(uri),
        uri=uri,
        kind=kind or candidate.kind,
        host=host_of(uri),
        title=candidate.title,
        description=candidate.description,
        metadata=metadata,
        priority_hint=candidate.priority_hint,
    )


def _uri_key(uri: str) -> str:
    with contextlib.suppress(Exception):  # a line that is no URL still compares as written
        uri = normalize_url(uri)
    return uri.rstrip("/")


def excluded_uris(paths: list[str]) -> set[str]:
    """The URIs listed in *paths*, one per line; blank lines and '#' comments are skipped."""
    uris: set[str] = set()
    for name in paths:
        path = Path(name).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SourceDiscoveryError(f"cannot read discovery.exclude_uri_files entry {str(path)!r}: {exc}") from exc
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                uris.add(_uri_key(line))
    return uris


class DiscoveryEngine:
    def __init__(
        self,
        config: DiscoveryConfig,
        *,
        registry: PluginRegistry,
        env: PluginEnv,
        fetcher: Fetcher,
        catalog: Catalog,
        store: EvidenceStore | None,
    ) -> None:
        self.config = config
        self.registry = registry
        self.env = env
        self.fetcher = fetcher
        self.catalog = catalog
        self.store = store
        self._exclude_patterns = [re.compile(p) for p in config.exclude_url_patterns]
        self._excluded_uris = excluded_uris(config.exclude_uri_files)

    def instances(self, only: list[str] | None = None) -> list[tuple[DiscovererConfig, Discoverer]]:
        result = []
        for item in self.config.discoverers:
            if not item.enabled or (only and item.instance_id not in only):
                continue
            plugin = self.registry.create(
                PluginKind.DISCOVERER, item.ref, item.params, instance_id=item.instance_id, env=self.env
            )
            assert isinstance(plugin, Discoverer)
            result.append((item, plugin))
        return result

    def _accept(self, source: Source) -> bool:
        if self.config.include_hosts and not any(host_matches(source.host, p) for p in self.config.include_hosts):
            return False
        if any(host_matches(source.host, p) for p in self.config.exclude_hosts):
            return False
        if self.config.include_kinds and source.kind not in self.config.include_kinds:
            return False
        if self._excluded_uris and _uri_key(source.uri) in self._excluded_uris:
            return False
        return not any(p.search(source.uri) for p in self._exclude_patterns)

    async def run(self, run_id: str, *, only: list[str] | None = None, limit: int | None = None) -> DiscoveryStats:
        stats = DiscoveryStats()
        budget = min(limit or self.config.max_candidates, self.config.max_candidates)
        remaining = [budget]
        semaphore = asyncio.Semaphore(max(1, self.config.concurrency))
        lock = asyncio.Lock()
        instances = self.instances(only)
        # Keep part of the budget for discoverers that have not started yet.
        reserve_each = int(budget * self.config.reserve_share / len(instances)) if instances else 0
        waiting = {item.instance_id for item, _ in instances}

        async def run_one(item: DiscovererConfig, plugin: Discoverer) -> None:
            counters = {"emitted": 0, "new": 0, "updated": 0, "filtered": 0, "invalid": 0}
            stats.by_discoverer[item.instance_id] = counters
            own_limit = item.max_candidates or budget
            ctx = DiscoveryContext(
                fetcher=self.fetcher,
                catalog=self.catalog,
                store=self.store,
                knowledge=self.env.knowledge,
                run_id=run_id,
                discoverer_id=item.instance_id,
                plugin_name=plugin.name,
                limit=min(own_limit, budget),
                store_responses=self.config.store_responses,
                variables=self.env.vars,
                log=logging.getLogger(f"source_discovery.discovery.{item.instance_id}"),
            )
            unit = item.unit or self.config.unit
            async with semaphore:
                waiting.discard(item.instance_id)
                try:
                    generator = plugin.discover(ctx)
                    async for candidate in generator:
                        async with lock:
                            available = remaining[0] - reserve_each * len(waiting)
                            if available <= 0 or counters["emitted"] >= own_limit:
                                if available <= 0 and remaining[0] > 0:
                                    counters["budget_reached"] = 1  # the rest is kept for others
                                break
                            counters["emitted"] += 1
                            stats.emitted += 1
                            self._store(candidate, item, unit, counters, stats, remaining)
                    closer = getattr(generator, "aclose", None)
                    if closer is not None:
                        await closer()
                except SourceDiscoveryError as exc:
                    message = f"{item.instance_id}: {exc}"
                    logger.warning("discoverer failed: %s", message)
                    stats.errors.append(message)
                except Exception as exc:  # a faulty plugin must not abort the run
                    message = f"{item.instance_id}: {type(exc).__name__}: {exc}"
                    logger.exception("discoverer crashed: %s", message)
                    stats.errors.append(message)
                finally:  # parts that failed while the rest went on (a query, a pattern, an endpoint)
                    stats.errors.extend(f"{item.instance_id}: {error}" for error in ctx.errors)

        await asyncio.gather(*(run_one(item, plugin) for item, plugin in instances))
        return stats

    def _store(
        self,
        candidate: Candidate,
        item: DiscovererConfig,
        unit: str,
        counters: dict[str, int],
        stats: DiscoveryStats,
        remaining: list[int],
    ) -> None:
        try:
            source = candidate_to_source(candidate, unit=unit, kind=item.kind, discoverer_id=item.instance_id)
        except ValueError as exc:
            counters["invalid"] += 1
            stats.invalid += 1
            logger.debug("invalid candidate %r: %s", candidate.uri, exc)
            return
        if item.priority_hint is not None:
            source = source.model_copy(update={"priority_hint": item.priority_hint})
        if not self._accept(source):
            counters["filtered"] += 1
            stats.filtered += 1
            return
        _, created = self.catalog.upsert_source(source, candidate.provenance)
        if created:
            counters["new"] += 1
            stats.new += 1
            stats.new_ids.append(source.id)
            remaining[0] -= 1
        else:
            counters["updated"] += 1
            stats.updated += 1
