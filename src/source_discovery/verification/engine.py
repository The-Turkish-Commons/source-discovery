"""Verification engine: schedules probes needed by enabled criteria and evaluates them."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from source_discovery.config.schema import CriterionConfig, HttpConfig, VerificationConfig
from source_discovery.core.errors import ConfigError, PluginError
from source_discovery.core.models import CriterionResult, Evidence, Source, Status, utcnow
from source_discovery.core.plugin import PluginEnv, PluginKind, PluginRegistry
from source_discovery.evidence.base import EvidenceStore
from source_discovery.http.fetcher import TRANSIENT_ERROR_KINDS, TRANSIENT_STATUSES, Fetcher
from source_discovery.render import Renderer
from source_discovery.rules.conditions import Condition, compile_condition
from source_discovery.rules.context import VERIFICATION_NAMES, build_context
from source_discovery.rules.expr import UNKNOWN
from source_discovery.storage.catalog import TRANSIENT_PREFIX, Catalog
from source_discovery.verification.base import Criterion, CriterionContext, Probe, ProbeContext

__all__ = ["CutShort", "LazyProbes", "VerificationEngine", "VerificationOutcome", "VerificationStats", "cut_short"]

logger = logging.getLogger(__name__)

_DECIDED = (Status.PASS, Status.WARN, Status.FAIL)
_UNREAD = frozenset({"robots", "page"})  # a pass made without them is not worth keeping


@dataclass(frozen=True)
class CutShort:
    """Why a verification could not gather what an earlier one may have."""

    reason: str
    retry: bool  # a temporary failure: verified again after ``retry_errors_after``


def _made_unread(result: CriterionResult) -> bool:
    """Whether *result* says it was made without robots.txt or the landing page."""
    unread = result.details.get("unavailable")  # a list from ai_optout; plugins may store anything
    return isinstance(unread, list) and not _UNREAD.isdisjoint(unread)


def cut_short(evidence: Mapping[str, Evidence]) -> CutShort | None:
    """Whether the verification of this evidence was cut short, and why.

    So it was when the landing page could not be fetched for a temporary reason (a timeout,
    a connection failure, HTTP 5xx or 429, robots.txt unavailable, a maintenance notice), or
    when its text is written by scripts and the browser could not show it.
    """
    page = evidence.get("page")
    if page is None:
        return None
    data = page.data
    if page.is_error or data.get("error"):
        if data.get("error_kind") in TRANSIENT_ERROR_KINDS:
            return CutShort(str(data.get("error")), retry=True)
        return None
    if data.get("status") in TRANSIENT_STATUSES:
        return CutShort(f"HTTP {data.get('status')}", retry=True)
    if data.get("placeholder") == "maintenance":
        return CutShort("maintenance page", retry=True)
    render = data.get("render")
    landing = render.get("landing") if isinstance(render, Mapping) else None
    if isinstance(landing, Mapping) and landing.get("error"):
        if landing.get("transient"):
            return CutShort(str(landing["error"]), retry=True)
        if landing.get("unavailable"):  # the browser cannot start: not the source's doing
            return CutShort(str(landing["error"]), retry=False)
    return None


def _kept(earlier: CriterionResult, reason: str) -> CriterionResult:
    """*earlier*, marked as kept by a verification cut short for *reason*."""
    kept = earlier.details.get("kept")
    message = kept.get("message") if isinstance(kept, Mapping) else None
    message = message if isinstance(message, str) else earlier.message
    short = reason if len(reason) <= 120 else reason[:119] + "…"
    note = f"verdict of {earlier.evaluated_at:%Y-%m-%d}, not checked again: {short}"
    details = {**earlier.details, "kept": {"message": message, "reason": reason}}
    return earlier.model_copy(update={"message": f"{message} ({note})", "details": details})


class LazyProbes(Mapping[str, Probe]):
    """Probe instances by evidence kind; unconfigured kinds use the built-in probe."""

    def __init__(
        self, registry: PluginRegistry, env: PluginEnv, configured: dict[str, Probe], disabled: set[str]
    ) -> None:
        self.registry = registry
        self.env = env
        self.configured = dict(configured)
        self.disabled = set(disabled)
        self._failed: set[str] = set()

    def __getitem__(self, kind: str) -> Probe:
        if kind in self.disabled or kind in self._failed:
            raise KeyError(kind)
        if kind in self.configured:
            return self.configured[kind]
        available = self.registry.available(PluginKind.PROBE)
        candidates = [cls for name, cls in available.items() if name == kind]
        candidates += [
            cls for cls in available.values() if getattr(cls, "provides", None) == kind and cls not in candidates
        ]
        for cls in candidates:
            try:
                probe = cls(None, instance_id=kind, env=self.env)
            except PluginError as exc:
                logger.warning("cannot create probe for %s: %s", kind, exc)
                continue
            assert isinstance(probe, Probe)
            self.configured[kind] = probe
            return probe
        self._failed.add(kind)
        raise KeyError(kind)

    def __iter__(self) -> Iterator[str]:
        return iter(self.configured)

    def __len__(self) -> int:
        return len(self.configured)


@dataclass
class CriterionSlot:
    config: CriterionConfig
    criterion: Criterion
    condition: Condition | None
    depends: set[str] = field(default_factory=set)

    @property
    def id(self) -> str:
        return self.config.instance_id


@dataclass
class VerificationOutcome:
    source: Source
    results: dict[str, CriterionResult]
    evidence: dict[str, Evidence]


@dataclass
class VerificationStats:
    verified: int = 0
    errors: int = 0
    status_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)

    def count(self, result: CriterionResult) -> None:
        bucket = self.status_counts.setdefault(result.criterion, {})
        bucket[result.status.value] = bucket.get(result.status.value, 0) + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "errors": self.errors,
            "criteria": self.status_counts,
            "failures": self.failures[:50],
        }


class VerificationEngine:
    def __init__(
        self,
        config: VerificationConfig,
        *,
        http: HttpConfig,
        registry: PluginRegistry,
        env: PluginEnv,
        fetcher: Fetcher,
        store: EvidenceStore,
        catalog: Catalog,
        renderer: Renderer | None = None,
    ) -> None:
        self.config = config
        self.http = http
        self.renderer = renderer
        self.registry = registry
        self.env = env
        self.fetcher = fetcher
        self.store = store
        self.catalog = catalog
        self.slots = self._build_criteria()
        self.probes = self._build_probes()

    # -- construction ---------------------------------------------------------------
    def _build_criteria(self) -> list[CriterionSlot]:
        slots: dict[str, CriterionSlot] = {}
        for item in self.config.criteria:
            if not item.enabled:
                continue
            if item.instance_id in slots:
                raise ConfigError(f"duplicate criterion id {item.instance_id!r}")
            plugin = self.registry.create(
                PluginKind.CRITERION, item.ref, item.params, instance_id=item.instance_id, env=self.env
            )
            assert isinstance(plugin, Criterion)
            condition = None
            if item.applies_when is not None:
                condition = compile_condition(item.applies_when, allowed_names=VERIFICATION_NAMES)
            depends = set(plugin.depends_on())
            if condition is not None:
                depends |= condition.references("criteria")
            slots[item.instance_id] = CriterionSlot(item, plugin, condition, depends)
        return self._ordered(slots)

    @staticmethod
    def _ordered(slots: dict[str, CriterionSlot]) -> list[CriterionSlot]:
        ordered: list[CriterionSlot] = []
        state: dict[str, int] = {}

        def visit(key: str, path: list[str]) -> None:
            if state.get(key) == 2:
                return
            if state.get(key) == 1:
                raise ConfigError(f"criteria dependency cycle: {' -> '.join([*path, key])}")
            state[key] = 1
            for dependency in sorted(slots[key].depends):
                if dependency in slots:
                    visit(dependency, [*path, key])
            state[key] = 2
            ordered.append(slots[key])

        for key in slots:
            visit(key, [])
        return ordered

    def _build_probes(self) -> LazyProbes:
        configured: dict[str, Probe] = {}
        disabled: set[str] = set()
        for item in self.config.probes:
            cls = self.registry.resolve(PluginKind.PROBE, item.ref)
            kind = getattr(cls, "provides", "") or item.instance_id
            if not item.enabled:
                disabled.add(kind)
                continue
            probe = cls(item.params, instance_id=item.instance_id, env=self.env)
            assert isinstance(probe, Probe)
            configured[kind] = probe
        return LazyProbes(self.registry, self.env, configured, disabled)

    # -- helpers ----------------------------------------------------------------------
    def required_kinds(self, slots: list[CriterionSlot] | None = None) -> set[str]:
        kinds: set[str] = set()
        for slot in slots if slots is not None else self.slots:
            kinds |= slot.criterion.required_evidence()
            if slot.condition is not None:
                kinds |= slot.condition.references("evidence")
        return kinds

    def criterion_ids(self) -> list[str]:
        return [slot.id for slot in self.slots]

    # -- execution --------------------------------------------------------------------
    def _static_skips(self, source: Source) -> tuple[list[CriterionSlot], dict[str, CriterionResult]]:
        """Split criteria into active ones and those whose ``applies_when`` rules them out up front."""
        static_context = build_context(source, variables=self.env.vars, suffixes=self.env.knowledge.public_suffixes)
        active: list[CriterionSlot] = []
        skipped: dict[str, CriterionResult] = {}
        for slot in self.slots:
            if slot.condition is not None and not (
                slot.condition.references("evidence") or slot.condition.references("criteria")
            ):
                verdict = slot.condition.evaluate(static_context)
                if verdict is not True:
                    skipped[slot.id] = slot.criterion.result(
                        Status.SKIPPED,
                        confidence=1.0,
                        message="not applicable" if verdict is False else "applicability unknown",
                    )
                    continue
            active.append(slot)
        return active, skipped

    async def verify_source(self, source: Source, run_id: str) -> VerificationOutcome:
        active, skipped = self._static_skips(source)
        ctx = ProbeContext(
            source,
            fetcher=self.fetcher,
            store=self.store,
            knowledge=self.env.knowledge,
            config=self.config,
            http=self.http,
            run_id=run_id,
            probes=self.probes,
            variables=self.env.vars,
            renderer=self.renderer,
        )
        kinds = sorted(self.required_kinds(active))
        try:
            outcomes = await asyncio.gather(*(ctx.require(k) for k in kinds), return_exceptions=True)
        finally:  # over the time limit (cancelled): the probes still running are stopped too
            await ctx.aclose()
        for kind, outcome in zip(kinds, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning("probe %s raised for %s: %s", kind, source.uri, outcome)

        results = self.evaluate_criteria(source, dict(ctx.evidence), skipped)
        return VerificationOutcome(source=source, results=results, evidence=dict(ctx.evidence))

    def evaluate_criteria(
        self, source: Source, evidence: dict[str, Evidence], skipped: dict[str, CriterionResult]
    ) -> dict[str, CriterionResult]:
        """Evaluate all criteria (in dependency order) on the given evidence; no I/O."""
        criterion_ctx = CriterionContext(
            source=source,
            evidence=evidence,
            results={},
            knowledge=self.env.knowledge,
            variables=self.env.vars,
            http=self.http,
        )
        results: dict[str, CriterionResult] = {}
        for slot in self.slots:
            if slot.id in skipped:
                results[slot.id] = skipped[slot.id]
                criterion_ctx.results[slot.id] = skipped[slot.id]
                continue
            if slot.condition is not None:
                verdict = slot.condition.evaluate(criterion_ctx.rule_context())
                if verdict is not True:
                    result = slot.criterion.result(
                        Status.SKIPPED,
                        message="not applicable" if verdict is False else "applicability unknown",
                        details={
                            "applies_when": slot.condition.source,
                            "verdict": "unknown" if verdict is UNKNOWN else False,
                        },
                    )
                    results[slot.id] = result
                    criterion_ctx.results[slot.id] = result
                    continue
            try:
                result = slot.criterion.evaluate(criterion_ctx)
            except Exception as exc:
                logger.exception("criterion %s crashed for %s", slot.id, source.uri)
                result = slot.criterion.result(Status.ERROR, confidence=0.0, message=f"{type(exc).__name__}: {exc}")
            if result.criterion != slot.id:
                result = result.model_copy(update={"criterion": slot.id})
            results[slot.id] = result
            criterion_ctx.results[slot.id] = result
        return results

    def reevaluate(self, sources: Iterable[Source], run_id: str) -> VerificationStats:
        """Judge sources again from their latest stored evidence (offline: no probes run).

        Use it after changing criteria parameters or rules; evidence ids cited by the new
        results still point at the original observations.
        """
        stats = VerificationStats()
        for source in sources:
            evidence = self.store.latest(source.id)
            if not evidence:
                stats.failures.append(f"{source.uri}: no stored evidence")
                continue
            _, skipped = self._static_skips(source)
            results = self.evaluate_criteria(source, evidence, skipped)
            short = cut_short(evidence)
            if short is not None:
                results = self.keep_earlier(source, results, short)
            self.catalog.save_results(source.id, results.values(), run_id)
            stats.verified += 1
            for result in results.values():
                stats.count(result)
        return stats

    def keep_earlier(
        self, source: Source, results: dict[str, CriterionResult], short: CutShort
    ) -> dict[str, CriterionResult]:
        """*results* of a verification cut short, with earlier verdicts where it left none.

        A criterion it could not decide (unknown) keeps the stored verdict, if that is a
        verdict (pass, warn or fail) and not older than ``keep_verdicts_for``: a licence or a
        privacy problem found before is not forgotten because a page did not load this time.
        The results about the failure itself (availability, robots: marked ``transient``)
        are this verification's. A pass made without robots.txt or the landing page (its
        ``unavailable`` detail names them) is not kept: it saw no more than this one.
        """
        if self.config.keep_verdicts_for <= 0:
            return results
        earlier = self.catalog.results(source.id)
        oldest = utcnow() - dt.timedelta(seconds=self.config.keep_verdicts_for)
        merged = dict(results)
        for criterion, result in results.items():
            before = earlier.get(criterion)
            if (
                result.status is Status.UNKNOWN
                and not result.details.get("transient")
                and before is not None
                and before.status in _DECIDED
                and before.plugin == result.plugin
                and before.evaluated_at >= oldest
                and not (before.status is Status.PASS and _made_unread(before))
            ):
                merged[criterion] = _kept(before, short.reason)
        return merged

    async def run(self, sources: list[Source], run_id: str) -> VerificationStats:
        stats = VerificationStats()
        semaphore = asyncio.Semaphore(max(1, self.config.concurrency))

        async def one(source: Source) -> None:
            async with semaphore:
                try:
                    outcome = await asyncio.wait_for(
                        self.verify_source(source, run_id), timeout=self.config.source_timeout
                    )
                except asyncio.TimeoutError:
                    stats.errors += 1
                    stats.failures.append(f"{source.uri}: timed out")
                    self.catalog.update_source_status(source.id, status="error", last_error="verification timed out")
                    return
                except Exception as exc:
                    logger.exception("verification failed for %s", source.uri)
                    stats.errors += 1
                    stats.failures.append(f"{source.uri}: {exc}")
                    self.catalog.update_source_status(
                        source.id, status="error", last_error=f"{type(exc).__name__}: {exc}"
                    )
                    return
                results = outcome.results
                short = cut_short(outcome.evidence)
                if short is not None:
                    results = self.keep_earlier(source, results, short)
                self.catalog.save_results(source.id, results.values(), run_id)
                page = outcome.evidence.get("page")
                error = None
                if page is not None and (page.is_error or page.data.get("error")):
                    error = str(page.data.get("error"))
                if short is not None and short.retry:
                    error = TRANSIENT_PREFIX + short.reason
                title = page.data.get("title") if page is not None and not page.is_error else None
                self.catalog.update_source_status(
                    source.id,
                    status="verified",
                    last_verified=utcnow(),
                    last_error=error,
                    clear_error=error is None,
                    title=title if isinstance(title, str) and title.strip() else None,
                )
                stats.verified += 1
                for result in results.values():
                    stats.count(result)

        await asyncio.gather(*(one(s) for s in sources))
        return stats
