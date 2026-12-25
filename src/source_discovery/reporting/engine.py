"""Reporting engine: builds the report data model and runs reporters."""

from __future__ import annotations

import gzip
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any

from source_discovery import __version__
from source_discovery.config.schema import ReportingConfig
from source_discovery.core.models import RunInfo, utcnow
from source_discovery.core.plugin import PluginEnv, PluginKind, PluginRegistry
from source_discovery.evidence.base import EvidenceStore
from source_discovery.reporting.base import ReportData, Reporter, ReportRow, ReportRows
from source_discovery.storage.catalog import Catalog

__all__ = ["ReportingEngine"]

logger = logging.getLogger(__name__)

# The name of a report directory named after its run (``reports/{run_id}``), or after the
# time it was written when there was no run: only these are deleted by ``reporting.keep``.
_RUN_DIRECTORY = re.compile(r"\d{8}T\d{6}Z(?:-[0-9a-f]+)?")

DEFAULT_REPORTERS = ("json", "csv", "markdown", "html")

# The reports of older runs that ``reporting.compress_older`` compresses.
_COMPRESSED = {".json", ".jsonl"}


def _copy(path: Path, target: Path, *, link: bool) -> None:
    """Copy *path* to *target*: as a hard link if *link* and the file system has them."""
    if link:
        try:
            os.link(path, target)
        except OSError:
            pass
        else:
            return
    shutil.copy2(path, target)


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
        limit = top if top is not None else self.config.top
        # The rows of a large catalog do not fit in memory: the report holds the ids of its
        # sources, and the reporters read the rows as they write them (ReportRows).
        ids = self.catalog.source_ids(
            status=statuses,
            order="priority",
            excluded=None if self.config.include_excluded else False,
            limit=limit,
        )
        # The data of the evidence (each source's latest records) is most of a row.
        with_data = any(reporter.needs_evidence_data() for reporter in self.reporters)
        counts: dict[str, Any] = {"total": len(ids), "ranked": 0, "excluded": 0, "unscored": 0, "tiers": {}}
        states = self.catalog.priority_states(ids)
        for source_id in ids:
            state = states.get(source_id)
            if state is None:
                counts["unscored"] += 1
            elif state[0]:
                counts["excluded"] += 1
            else:
                counts["ranked"] += 1
                if state[1]:
                    counts["tiers"][state[1]] = counts["tiers"].get(state[1], 0) + 1
        counts["tiers"] = dict(sorted(counts["tiers"].items()))
        title = self.config.title or f"Source Discovery report — {profile}"
        return ReportData(
            title=title,
            generated_at=utcnow(),
            version=__version__,
            profile=profile,
            profile_digest=profile_digest,
            run=run,
            criteria=list(self.criteria),
            rows=ReportRows(ids, lambda chunk: self.rows(chunk, with_evidence_data=with_data)),
            criteria_descriptions=self.criteria_descriptions,
            stats=stats or {},
            labels=self.catalog.label_names(ids),
            counts=counts,
        )

    def rows(self, ids: list[str], *, with_evidence_data: bool = True) -> list[ReportRow]:
        """The report rows of the sources of ``ids`` that are in the catalog, in that order."""
        rows = []
        for source in self.catalog.iter_sources(ids):
            if with_evidence_data:
                evidence = self.store.latest(source.id)
            else:
                evidence = self.store.latest_without_data(source.id)
            rows.append(
                ReportRow(
                    source=source,
                    priority=self.catalog.priority(source.id),
                    results=self.catalog.results(source.id),
                    labels=self.catalog.labels(source.id),
                    evidence=evidence,
                    discoveries=self.catalog.discoveries(source.id),
                )
            )
        return rows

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
                # A directory named after its run is written once: its files can be linked,
                # and the copy takes no space. Another may be written again in place.
                link = _RUN_DIRECTORY.fullmatch(output_dir.name) is not None
                for path in written:
                    if path.is_file() and path.parent == output_dir:
                        _copy(path, latest / path.name, link=link)
        if self.config.keep and written:
            self.prune(output_dir)
        if self.config.compress_older and written:
            self.compress_older(output_dir)
        return written

    def compress_older(self, current: Path) -> list[Path]:
        """Compress the JSON and JSON Lines reports of the report directories beside *current*.

        They hold every reported source: tens of kilobytes per source, for every run kept.
        As for ``prune``, only directories named after a run are touched, never *current*.
        A file is replaced by ``<name>.gz`` once that is complete.
        """
        if not current.parent.is_dir():
            return []
        compressed: list[Path] = []
        for directory in sorted(current.parent.iterdir()):
            if not directory.is_dir() or not _RUN_DIRECTORY.fullmatch(directory.name):
                continue
            if directory.resolve() == current.resolve():
                continue
            for path in sorted(directory.iterdir()):
                if not path.is_file() or path.suffix not in _COMPRESSED:
                    continue
                target = path.with_name(path.name + ".gz")
                partial = path.with_name(path.name + ".gz.partial")
                try:
                    with path.open("rb") as raw, gzip.open(partial, "wb", compresslevel=6) as packed:
                        shutil.copyfileobj(raw, packed, 1 << 20)
                    os.replace(partial, target)
                    path.unlink()
                except OSError as exc:
                    partial.unlink(missing_ok=True)
                    logger.warning("could not compress the old report %s: %s", path, exc)
                    continue
                compressed.append(target)
        if compressed:
            logger.info("compressed %d older reports (reporting.compress_older)", len(compressed))
        return compressed

    def generated(self, profile: str) -> tuple[Path, list[Path]]:
        """Where reports are written, and the directories there that reports made.

        Those are the directories named after a run and ``latest``, as ``reporting.keep``
        counts them; anything else in that place is not the reports' own.
        """
        root = self.output_dir(None, profile).parent
        if not root.is_dir():
            return root, []
        made = [p for p in root.iterdir() if p.is_dir() and (p.name == "latest" or _RUN_DIRECTORY.fullmatch(p.name))]
        return root, sorted(made)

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
