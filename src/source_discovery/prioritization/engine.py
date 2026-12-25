"""Prioritisation engine."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from source_discovery.config.schema import PrioritizationConfig
from source_discovery.core.models import PriorityResult, Source
from source_discovery.core.plugin import PluginEnv, PluginKind, PluginRegistry
from source_discovery.prioritization.base import Prioritizer, PriorityInput
from source_discovery.storage.catalog import Catalog

__all__ = ["PrioritizationEngine"]

_BATCH = 500  # results saved at once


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

    def run(self, sources: Iterable[Source], run_id: str) -> dict[str, Any]:
        tiers: dict[str, int] = {}
        if type(self.prioritizer).rank is not Prioritizer.rank:
            # A prioritizer with a ranking of its own is given every result at once.
            ranked = self.prioritizer.rank([self.score_source(s) for s in sources])
            self.catalog.save_priorities(ranked, run_id)
            for result in ranked:
                _count(tiers, result)
            return {"prioritized": len(ranked), "tiers": tiers}
        # Otherwise a result is saved as soon as it is scored, and only what ranks it is
        # kept: the results of a large catalog do not fit in memory. The order is that of
        # Prioritizer.rank: excluded last, then by score.
        order: list[tuple[bool, float, str]] = []
        batch: list[PriorityResult] = []
        for source in sources:
            result = self.score_source(source)
            order.append((result.excluded, -result.score, result.source_id))
            _count(tiers, result)
            batch.append(result)
            if len(batch) >= _BATCH:
                self.catalog.save_priorities(batch, run_id)
                batch = []
        self.catalog.save_priorities(batch, run_id)
        order.sort()
        self.catalog.set_ranks(
            (source_id, None if excluded else position)
            for position, (excluded, _, source_id) in enumerate(order, start=1)
        )
        return {"prioritized": len(order), "tiers": tiers}


def _count(tiers: dict[str, int], result: PriorityResult) -> None:
    key = "excluded" if result.excluded else (result.tier or "untiered")
    tiers[key] = tiers.get(key, 0) + 1
