"""Pipeline orchestrator: wires the independent layers together for one run.

discover → verify → classify → prioritize → report

Each stage reads from and writes to the catalog / evidence store only, so stages
can run separately (``source-discovery verify``, ``report`` …) or be replaced.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from source_discovery import __version__
from source_discovery.classification.engine import ClassificationEngine
from source_discovery.config.loader import LoadedProfile
from source_discovery.config.schema import HttpConfig, RenderConfig
from source_discovery.core.errors import ConfigError, SourceDiscoveryError
from source_discovery.core.hashing import manifest_root
from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.languages import normalize_languages
from source_discovery.core.models import Candidate, Provenance, RunInfo, Source, utcnow
from source_discovery.core.plugin import PluginEnv, PluginKind, PluginRegistry
from source_discovery.discovery.engine import DiscoveryEngine, candidate_to_source
from source_discovery.evidence.base import EvidenceStore
from source_discovery.http.fetcher import Fetcher, Resolver
from source_discovery.prioritization.engine import PrioritizationEngine
from source_discovery.render import Renderer
from source_discovery.reporting.engine import ReportingEngine
from source_discovery.storage.catalog import Catalog
from source_discovery.storage.lock import workspace_lock
from source_discovery.verification.engine import VerificationEngine

__all__ = ["DEFAULT_STAGES", "STAGES", "Pipeline", "RunResult", "new_run_id", "resolve_workspace"]

_NO_EVIDENCE = manifest_root([])  # the root of a run that recorded no evidence
logger = logging.getLogger(__name__)

STAGES = ("discover", "verify", "rescore", "classify", "prioritize", "report")
"""All stages in execution order. ``rescore`` re-evaluates criteria on stored evidence (offline)."""
DEFAULT_STAGES = ("discover", "verify", "classify", "prioritize", "report")


def new_run_id() -> str:
    return f"{utcnow().strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"


def resolve_workspace(explicit: str | Path | None, profile_value: str | None) -> Path:
    """CLI flag > ``SD_WORKSPACE`` > profile ``workspace`` > ``./sd-workspace``."""
    value = explicit or os.environ.get("SD_WORKSPACE") or profile_value or "sd-workspace"
    return Path(value).expanduser().resolve()


def accept_language(languages: Iterable[str]) -> str | None:
    """An Accept-Language value preferring *languages* in order: ``tr`` → ``tr, *;q=0.5``."""
    codes = normalize_languages(list(languages))
    if not codes:
        return None
    parts = [codes[0]] + [f"{code};q={max(0.6, 0.9 - 0.1 * i):.1f}" for i, code in enumerate(codes[1:])]
    return ", ".join([*parts, "*;q=0.5"])


@dataclass
class RunResult:
    run: RunInfo
    report_files: list[Path] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    verified_ids: list[str] = field(default_factory=list)


class Pipeline:
    """Holds the shared resources of a profile + workspace (use as a context manager)."""

    def __init__(
        self,
        loaded: LoadedProfile,
        *,
        workspace: str | Path | None = None,
        registry: PluginRegistry | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        renderer_factory: Callable[[Fetcher, RenderConfig], Renderer | None] | None = None,
    ) -> None:
        self.loaded = loaded
        self._renderer_factory = renderer_factory
        self.profile = loaded.profile
        self.workspace = resolve_workspace(workspace, self.profile.workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.registry = registry or PluginRegistry()
        self.registry.allow_module_refs = self.profile.plugins.allow_module_refs
        plugin_paths = [self._resolve_path(p) for p in self.profile.plugins.paths]
        self.registry.import_modules(self.profile.plugins.modules, plugin_paths)
        self.knowledge = KnowledgeBase.from_config(self._data_config())
        self.env = PluginEnv(
            knowledge=self.knowledge,
            vars=dict(self.profile.vars),
            profile_name=self.profile.name,
            workspace=self.workspace,
            profile_dir=self.loaded.base_dir,
        )
        self.catalog = Catalog(self.workspace / "catalog.sqlite")
        store_cfg = self.profile.evidence.store
        store = self.registry.create(
            PluginKind.EVIDENCE_STORE, store_cfg.ref, store_cfg.params, instance_id=store_cfg.instance_id, env=self.env
        )
        assert isinstance(store, EvidenceStore)
        self.store = store
        self.store.open()
        self._transport = transport
        self._resolver = resolver
        self._sleep = sleep

    # -- setup helpers --------------------------------------------------------------
    def _resolve_path(self, value: str) -> Path:
        path = Path(value).expanduser()
        if path.is_absolute():
            return path
        candidate = self.loaded.base_dir / path
        return candidate if candidate.exists() else Path.cwd() / path

    def _data_config(self) -> dict[str, Any]:
        data = self.profile.data.model_dump()
        for key in ("licenses", "ai_agents"):
            data[key] = [str(self._resolve_path(i)) if isinstance(i, str) else i for i in data[key]]
        if isinstance(data.get("stopwords"), list):
            data["stopwords"] = [str(self._resolve_path(i)) if isinstance(i, str) else i for i in data["stopwords"]]
        return data

    def close(self) -> None:
        self.store.close()
        self.catalog.close()

    def __enter__(self) -> Pipeline:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def fetcher(self) -> Fetcher:
        kwargs: dict[str, Any] = {"transport": self._transport, "resolver": self._resolver}
        if self._sleep is not None:
            kwargs["sleep"] = self._sleep
        return Fetcher(self.http_config(), **kwargs)

    def http_config(self) -> HttpConfig:
        """The profile's HTTP settings with ``accept_language: auto`` resolved from ``vars.languages``."""
        config = self.profile.http
        value = config.accept_language
        if value == "auto":
            value = accept_language(self.profile.vars.get("languages") or [])
        if not value or any(key.lower() == "accept-language" for key in config.headers):
            return config
        return config.model_copy(update={"headers": {**config.headers, "Accept-Language": value}})

    # -- engines ------------------------------------------------------------------------
    def discovery_engine(self, fetcher: Fetcher) -> DiscoveryEngine:
        return DiscoveryEngine(
            self.profile.discovery,
            registry=self.registry,
            env=self.env,
            fetcher=fetcher,
            catalog=self.catalog,
            store=self.store,
        )

    def verification_engine(self, fetcher: Fetcher, renderer: Renderer | None = None) -> VerificationEngine:
        return VerificationEngine(
            self.profile.verification,
            http=self.profile.http,
            registry=self.registry,
            env=self.env,
            fetcher=fetcher,
            store=self.store,
            catalog=self.catalog,
            renderer=renderer,
        )

    def renderer(self, fetcher: Fetcher) -> Renderer | None:
        """The browser for JavaScript pages, or ``None`` when off or not installed."""
        config = self.profile.verification.render
        if not config.enabled or config.mode == "never":
            return None
        if self._renderer_factory is not None:
            return self._renderer_factory(fetcher, config)
        from source_discovery.render.browser import BrowserRenderer, playwright_available

        if not playwright_available():
            return None
        return BrowserRenderer(fetcher, config)

    def classification_engine(self) -> ClassificationEngine:
        return ClassificationEngine(
            self.profile.classification, registry=self.registry, env=self.env, catalog=self.catalog, store=self.store
        )

    def prioritization_engine(self) -> PrioritizationEngine:
        return PrioritizationEngine(
            self.profile.prioritization, registry=self.registry, env=self.env, catalog=self.catalog
        )

    def reporting_engine(self) -> ReportingEngine:
        criteria = [c.instance_id for c in self.profile.enabled_criteria()]
        descriptions = {c.instance_id: c.description for c in self.profile.enabled_criteria() if c.description}
        return ReportingEngine(
            self.profile.reporting,
            registry=self.registry,
            env=self.env,
            catalog=self.catalog,
            store=self.store,
            workspace=self.workspace,
            criteria=criteria,
            criteria_descriptions=descriptions,
        )

    def validate(self) -> list[str]:
        """Instantiate every configured plugin; returns a list of problems."""
        problems: list[str] = []

        def check(kind: PluginKind, items: Iterable[Any]) -> None:
            for item in items:
                if not item.enabled:
                    continue
                try:
                    self.registry.create(kind, item.ref, item.params, instance_id=item.instance_id, env=self.env)
                except Exception as exc:
                    problems.append(f"{kind.value} {item.instance_id}: {exc}")

        check(PluginKind.DISCOVERER, self.profile.discovery.discoverers)
        check(PluginKind.PROBE, self.profile.verification.probes)
        check(PluginKind.CLASSIFIER, self.profile.classification.classifiers)
        check(PluginKind.REPORTER, self.profile.reporting.reporters)
        check(PluginKind.PRIORITIZER, [self.profile.prioritization.prioritizer])
        try:
            self.verification_engine(Fetcher(self.http_config()))
        except Exception as exc:
            problems.append(f"verification: {exc}")
        return problems

    # -- sources ----------------------------------------------------------------------
    def add_sources(
        self, uris: Sequence[str], *, kind: str = "website", unit: str = "keep", title: str | None = None
    ) -> list[tuple[Source, bool]]:
        added = []
        for uri in uris:
            candidate = Candidate(
                uri=uri,
                kind=kind,
                title=title,
                provenance=Provenance(discoverer="manual", plugin="manual"),
            )
            try:
                source = candidate_to_source(candidate, unit=unit, discoverer_id="manual")
            except ValueError as exc:
                raise ConfigError(f"not a web address: {exc}") from exc
            added.append(self.catalog.upsert_source(source, candidate.provenance))
        return added

    def _check_discoverers(self, ids: Sequence[str]) -> None:
        configured = {item.instance_id: item for item in self.profile.discovery.discoverers}
        unknown = [i for i in ids if i not in configured]
        if unknown:
            names = ", ".join(map(repr, unknown))
            raise ConfigError(f"unknown discoverer(s) {names}; the profile has: {', '.join(sorted(configured))}")
        disabled = [i for i in ids if not configured[i].enabled]
        if disabled:
            raise ConfigError(
                f"discoverer(s) {', '.join(map(repr, disabled))} disabled in the profile; enable with "
                f"--set discovery.discoverers.{disabled[0]}.enabled=true"
            )

    def resolve_sources(self, refs: Iterable[str]) -> list[Source]:
        sources = []
        for ref in refs:
            source = self.catalog.get_source(ref)
            if source is None:
                raise ConfigError(f"unknown source {ref!r} (add it with 'sources add')")
            sources.append(source)
        return sources

    def select_for_verification(self, *, limit: int | None = None, reverify: bool = False) -> list[Source]:
        config = self.profile.verification
        now = utcnow()
        cutoff = now + dt.timedelta(seconds=1) if reverify else now - dt.timedelta(seconds=config.reverify_after)
        return self.catalog.sources(
            verified_before=cutoff,
            retry_before=now - dt.timedelta(seconds=config.retry_errors_after),
            order=config.order,
            limit=min(limit or config.max_sources, config.max_sources),
        )

    def prune_artifacts(self, older_than: float | None = None) -> dict[str, int]:
        """Delete the raw artifacts whose content was not stored again for *older_than* seconds
        (by default ``evidence.keep_artifacts_for``) and that neither the latest evidence of a
        source in the catalog nor a discovery cites."""
        seconds = self.profile.evidence.keep_artifacts_for if older_than is None else older_than
        cutoff = utcnow() - dt.timedelta(seconds=seconds)
        return self.store.prune_artifacts(
            cutoff, also_keep=self.catalog.discovery_artifacts(), sources=set(self.catalog.source_ids())
        )

    # -- runs --------------------------------------------------------------------------
    async def run(
        self,
        stages: Sequence[str] = DEFAULT_STAGES,
        *,
        limit: int | None = None,
        source_refs: Sequence[str] | None = None,
        reverify: bool = False,
        discoverers: Sequence[str] | None = None,
        top: int | None = None,
        force_report: bool = False,
    ) -> RunResult:
        """Run *stages* in their order; *force_report* writes reports even with ``reporting.enabled`` off."""
        unknown = [s for s in stages if s not in STAGES]
        if unknown:
            raise ConfigError(f"unknown stage(s): {', '.join(unknown)}")
        # Usage errors are raised before a run is recorded (or anything discovered).
        if source_refs:
            self.resolve_sources(source_refs)
        if discoverers:
            self._check_discoverers(discoverers)
        with workspace_lock(self.workspace):
            return await self._run(
                [s for s in STAGES if s in stages],
                limit=limit,
                source_refs=source_refs,
                reverify=reverify,
                discoverers=discoverers,
                top=top,
                force_report=force_report,
            )

    def _seal(self, run_id: str) -> str | None:
        """Seal the evidence of a run; return its manifest root, or None if it stored none."""
        root = self.store.seal_run(run_id)
        return root if root != _NO_EVIDENCE else None

    def _close_unfinished_runs(self) -> None:
        """Seal the evidence of the earlier runs that did not end, and mark those left running.

        A run killed outright (SIGKILL: out of memory, or still stopping when systemd gave up)
        stays "running" with its evidence unsealed, and none can be running while this one
        holds the workspace lock. Failed runs did not seal their evidence before either.
        """
        for run in self.catalog.unfinished_runs():
            try:
                changed = False
                if self.store.run_root(run.id) is None:
                    run.evidence_root = self._seal(run.id)
                    changed = True
                if run.status == "running":
                    run.status = "interrupted"
                    run.stats = {**run.stats, "error": "the run did not record its end"}
                    logger.warning(
                        "run %s did not record its end (its process was killed, or the disk was full):"
                        " marked as interrupted",
                        run.id,
                    )
                    changed = True
                if changed:
                    self.catalog.save_run(run)
            except (OSError, sqlite3.Error, SourceDiscoveryError) as exc:  # housekeeping: runs go on
                logger.warning("could not close the earlier run %s: %s", run.id, exc)

    async def _run(
        self,
        ordered: list[str],
        *,
        limit: int | None,
        source_refs: Sequence[str] | None,
        reverify: bool,
        discoverers: Sequence[str] | None,
        top: int | None,
        force_report: bool = False,
    ) -> RunResult:
        self._close_unfinished_runs()
        run = RunInfo(
            id=new_run_id(),
            started_at=utcnow(),
            stages=ordered,
            profile=self.profile.name,
            profile_digest=self.loaded.digest,
            version=__version__,
        )
        self.catalog.save_run(run)
        result = RunResult(run=run)
        stats: dict[str, Any] = {}
        try:
            if "discover" in ordered or "verify" in ordered:
                async with self.fetcher() as fetcher:
                    if "discover" in ordered and self.profile.discovery.enabled:
                        discovery = await self.discovery_engine(fetcher).run(
                            run.id, only=list(discoverers) if discoverers else None, limit=limit
                        )
                        stats["discover"] = discovery.to_dict()
                    if "verify" in ordered and self.profile.verification.enabled:
                        if source_refs:
                            targets = self.resolve_sources(source_refs)
                        else:
                            targets = self.select_for_verification(limit=limit, reverify=reverify)
                        renderer = self.renderer(fetcher)
                        try:
                            verification = await self.verification_engine(fetcher, renderer).run(targets, run.id)
                        finally:
                            if renderer is not None:
                                await renderer.close()
                        stats["verify"] = verification.to_dict()
                        render_stats = getattr(renderer, "stats", None)
                        if render_stats and render_stats.get("pages"):
                            stats["render"] = dict(render_stats)
                        result.verified_ids = [s.id for s in targets]
                    stats["http"] = dict(fetcher.stats)
            # The stages after verification go through every verified source, and the catalog
            # grows with each run: they read the sources a page at a time. They do not await:
            # a run cancelled (SIGTERM) during one of them stops at the next of these yields.
            await asyncio.sleep(0)
            if "rescore" in ordered and self.profile.verification.enabled:
                fresh = set(result.verified_ids)
                candidates: Iterable[Source] = (
                    self.resolve_sources(source_refs)
                    if source_refs
                    else self.catalog.iter_sources(self.catalog.source_ids(status=["verified"], order="uri"))
                )
                # The engine is only used for offline evaluation; the fetcher is never opened.
                judge = self.verification_engine(self.fetcher())
                rescored = judge.reevaluate((s for s in candidates if s.id not in fresh), run.id)
                stats["rescore"] = rescored.to_dict()
            await asyncio.sleep(0)
            verified = self.catalog.source_ids(status=["verified"], order="uri")
            if "classify" in ordered and self.profile.classification.enabled:
                stats["classify"] = self.classification_engine().run(self.catalog.iter_sources(verified), run.id)
            await asyncio.sleep(0)
            if "prioritize" in ordered and self.profile.prioritization.enabled:
                stats["prioritize"] = self.prioritization_engine().run(self.catalog.iter_sources(verified), run.id)
            await asyncio.sleep(0)
            stats["catalog"] = self.catalog.status_counts()
            run.evidence_root = self._seal(run.id)  # None for a rescore or a report: they add no evidence
            # Every source verified stores about 290 KB of raw artifacts (21 GB a year at 200 a
            # day): those no longer stored again or cited are deleted after a while.
            if self.profile.evidence.keep_artifacts_for and ("discover" in ordered or "verify" in ordered):
                try:
                    stats["prune"] = self.prune_artifacts()
                except (OSError, ValueError, sqlite3.Error, SourceDiscoveryError) as exc:  # not the run's failure
                    logger.warning("could not prune old artifacts: %s", exc)
                    stats["prune"] = {"error": f"{type(exc).__name__}: {exc}"}
            run.stats = stats
            run.status = "completed"
            run.finished_at = utcnow()
            await asyncio.sleep(0)
            if "report" in ordered and (self.profile.reporting.enabled or force_report):
                engine = self.reporting_engine()
                report = engine.build(
                    run, profile=self.profile.name, profile_digest=self.loaded.digest, stats=stats, top=top
                )
                output_dir = engine.output_dir(run, self.profile.name)
                result.report_files = engine.write(report, output_dir)
                stats["report"] = {"directory": str(output_dir), "files": [str(p) for p in result.report_files]}
            run.status = "completed"
        except BaseException as exc:
            # Stopped from outside (SIGTERM, Ctrl-C, cancelled: not an Exception), or failed.
            run.status = "failed" if isinstance(exc, Exception) else "interrupted"
            stats["error"] = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            raise
        finally:
            run.finished_at = utcnow()
            if run.status != "completed":
                # What the run stored is sealed all the same, and verifies like the rest.
                try:
                    if self.store.run_root(run.id) is None:
                        run.evidence_root = self._seal(run.id)
                except Exception as exc:  # the store may be what failed
                    logger.warning("could not seal the evidence of run %s: %s", run.id, exc)
            run.stats = stats
            self.catalog.save_run(run)
            result.stats = stats
        return result
