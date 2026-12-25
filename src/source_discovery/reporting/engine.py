"""Reporting engine: builds the report data model and runs reporters."""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any

from source_discovery import __version__
from source_discovery.config.schema import ReportingConfig
from source_discovery.core.models import RunInfo, utcnow
from source_discovery.core.plugin import PluginEnv, PluginKind, PluginRegistry
from source_discovery.evidence.base import EvidenceStore
from source_discovery.reporting.base import ReportData, Reporter, ReportRow
from source_discovery.storage.catalog import Catalog

__all__ = ["ReportingEngine"]

logger = logging.getLogger(__name__)

# The name of a report directory named after its run (``reports/{run_id}``), or after the
# time it was written when there was no run: only these are deleted by ``reporting.keep``.
_RUN_DIRECTORY = re.compile(r"\d{8}T\d{6}Z(?:-[0-9a-f]+)?")

DEFAULT_REPORTERS = ("json", "csv", "markdown", "html")


class ReportingEngine:
    def __init__(
        self,
        config: ReportingConfig,
        *,
        registry: PluginRegistry,
        env: PluginEnv,
        catalog: Catalog,
        store: EvidenceStore,
        workspace: Path,
        criteria: list[str],
        criteria_descriptions: dict[str, str] | None = None,
    ) -> None:
        self.config = config
        self.env = env
        self.catalog = catalog
        self.store = store
        self.workspace = workspace
        self.criteria = criteria
        self.criteria_descriptions = criteria_descriptions or {}
        self.registry = registry
        items = [i for i in config.reporters if i.enabled]
        self.reporters: list[Reporter] = []
        if not config.reporters:
            for name in DEFAULT_REPORTERS:
                plugin = registry.create(PluginKind.REPORTER, name, {}, instance_id=name, env=env)
                assert isinstance(plugin, Reporter)
                self.reporters.append(plugin)
        for item in items:
            plugin = registry.create(PluginKind.REPORTER, item.ref, item.params, instance_id=item.instance_id, env=env)
            assert isinstance(plugin, Reporter)
            self.reporters.append(plugin)

    def build(
        self,
        run: RunInfo | None,
        *,
        profile: str,
        profile_digest: str,
        stats: dict[str, Any] | None = None,
        top: int | None = None,
    ) -> ReportData:
        statuses = None if self.config.include_unverified else ["verified", "error"]
        sources = self.catalog.sources(status=statuses, order="priority")
        # The data of the evidence (all of each source's latest records) was most of the
        # memory of a report: 56 MB for 287 sources, which would not fit a few thousand.
        with_data = any(reporter.needs_evidence_data() for reporter in self.reporters)
        limit = top if top is not None else self.config.top
        rows: list[ReportRow] = []
        for source in sources:
            if limit is not None and len(rows) >= limit:
                break  # the rows past the limit were built and then dropped
            priority = self.catalog.priority(source.id)
            if priority is not None and priority.excluded and not self.config.include_excluded:
                continue
            evidence = self.store.latest(source.id)
            if not with_data:
                evidence = {kind: ev.model_copy(update={"data": {}}) for kind, ev in evidence.items()}
            rows.append(
                ReportRow(
                    source=source,
                    priority=priority,
                    results=self.catalog.results(source.id),
                    labels=self.catalog.labels(source.id),
                    evidence=evidence,
                    discoveries=self.catalog.discoveries(source.id),
                )
            )
        title = self.config.title or f"Source Discovery report — {profile}"
        return ReportData(
            title=title,
            generated_at=utcnow(),
            version=__version__,
            profile=profile,
            profile_digest=profile_digest,
            run=run,
            criteria=list(self.criteria),
            rows=rows,
            criteria_descriptions=self.criteria_descriptions,
            stats=stats or {},
        )

    def output_dir(self, run: RunInfo | None, profile: str) -> Path:
        run_id = run.id if run else utcnow().strftime("%Y%m%dT%H%M%SZ")
        relative = self.config.output_dir.format(run_id=run_id, profile=profile, date=utcnow().date().isoformat())
        path = Path(relative)
        return path if path.is_absolute() else self.workspace / path

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        output_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for reporter in self.reporters:
            try:
                written.extend(reporter.write(report, output_dir))
            except Exception:
                logger.exception("reporter %s failed", reporter.id)
        if self.config.latest_link and written:
            latest = output_dir.parent / "latest"
            if latest.resolve() != output_dir.resolve():
                if latest.exists():
                    shutil.rmtree(latest)
                latest.mkdir(parents=True)
                for path in written:
                    if path.is_file() and path.parent == output_dir:
                        shutil.copy2(path, latest / path.name)
        if self.config.keep and written:
            self.prune(output_dir)
        return written

    def prune(self, current: Path) -> list[Path]:
        """Delete the oldest report directories beside *current* beyond ``reporting.keep``.

        Only directories named after a run (as ``reports/{run_id}`` names them) are
        counted and deleted, never *current*, ``latest`` or anything else; run names start
        with their UTC time, so they sort from the oldest.
        """
        if not self.config.keep or not current.parent.is_dir():
            return []
        runs = sorted(p for p in current.parent.iterdir() if p.is_dir() and _RUN_DIRECTORY.fullmatch(p.name))
        removed: list[Path] = []
        for path in runs[: max(0, len(runs) - self.config.keep)]:
            if path.resolve() == current.resolve():
                continue
            try:
                shutil.rmtree(path)
            except OSError as exc:
                logger.warning("could not delete the old report directory %s: %s", path, exc)
                continue
            removed.append(path)
        if removed:
            logger.info("deleted %d old report directories (reporting.keep: %d)", len(removed), self.config.keep)
        return removed
