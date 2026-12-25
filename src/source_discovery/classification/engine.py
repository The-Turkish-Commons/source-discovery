"""Classification engine."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from source_discovery.classification.base import Classifier, ClassifierContext
from source_discovery.config.schema import ClassificationConfig
from source_discovery.core.models import Label, Source
from source_discovery.core.plugin import PluginEnv, PluginKind, PluginRegistry
from source_discovery.evidence.base import EvidenceStore
from source_discovery.storage.catalog import Catalog

__all__ = ["ClassificationEngine"]

logger = logging.getLogger(__name__)


class ClassificationEngine:
    def __init__(
        self,
        config: ClassificationConfig,
        *,
        registry: PluginRegistry,
        env: PluginEnv,
        catalog: Catalog,
        store: EvidenceStore,
    ) -> None:
        self.config = config
        self.env = env
        self.catalog = catalog
        self.store = store
        self.classifiers: list[Classifier] = []
        for item in config.classifiers:
            if not item.enabled:
                continue
            plugin = registry.create(
                PluginKind.CLASSIFIER, item.ref, item.params, instance_id=item.instance_id, env=env
            )
            assert isinstance(plugin, Classifier)
            self.classifiers.append(plugin)

    def classify_source(self, source: Source) -> dict[str, Label]:
        ctx = ClassifierContext(
            source=source,
            evidence=self.store.latest(source.id),
            results=self.catalog.results(source.id),
            knowledge=self.env.knowledge,
            variables=self.env.vars,
        )
        for classifier in self.classifiers:
            try:
                labels = classifier.classify(ctx)
            except Exception:
                logger.exception("classifier %s crashed for %s", classifier.id, source.uri)
                continue
            for label in labels:
                ctx.labels[label.name] = label
        return ctx.labels

    def run(self, sources: Iterable[Source], run_id: str) -> dict[str, Any]:
        counts: dict[str, dict[str, int]] = {}
        classified = 0
        for source in sources:
            classified += 1
            labels = self.classify_source(source)
            self.catalog.save_labels(source.id, labels.values(), run_id)
            for label in labels.values():
                key = str(label.value) if not isinstance(label.value, (list, dict)) else "…"
                bucket = counts.setdefault(label.name, {})
                bucket[key] = bucket.get(key, 0) + 1
        return {"classified": classified, "labels": counts}
