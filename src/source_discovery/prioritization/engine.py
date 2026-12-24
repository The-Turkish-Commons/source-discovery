"""Prioritisation engine."""

from __future__ import annotations

from typing import Any

from source_discovery.config.schema import PrioritizationConfig
from source_discovery.core.models import PriorityResult, Source
from source_discovery.core.plugin import PluginEnv, PluginKind, PluginRegistry
from source_discovery.prioritization.base import Prioritizer, PriorityInput
from source_discovery.storage.catalog import Catalog

__all__ = ["PrioritizationEngine"]


class PrioritizationEngine:
    def __init__(
        self, config: PrioritizationConfig, *, registry: PluginRegistry, env: PluginEnv, catalog: Catalog
    ) -> None:
        self.config = config
        self.env = env
        self.catalog = catalog
        item = config.prioritizer
        plugin = registry.create(PluginKind.PRIORITIZER, item.ref, item.params, instance_id=item.instance_id, env=env)
        assert isinstance(plugin, Prioritizer)
        self.prioritizer = plugin

    def score_source(self, source: Source) -> PriorityResult:
        return self.prioritizer.score(
            PriorityInput(
                source=source,
                results=self.catalog.results(source.id),
                labels=self.catalog.labels(source.id),
                knowledge=self.env.knowledge,
                variables=self.env.vars,
            )
        )

    def run(self, sources: list[Source], run_id: str) -> dict[str, Any]:
        scored = [self.score_source(s) for s in sources]
        ranked = self.prioritizer.rank(scored)
        self.catalog.save_priorities(ranked, run_id)
        tiers: dict[str, int] = {}
        for result in ranked:
            key = "excluded" if result.excluded else (result.tier or "untiered")
            tiers[key] = tiers.get(key, 0) + 1
        return {"prioritized": len(ranked), "tiers": tiers}
