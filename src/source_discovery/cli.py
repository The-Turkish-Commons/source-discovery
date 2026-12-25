"""Command-line interface: ``source-discovery`` (alias ``sdisc``)."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Callable, Coroutine, Iterable, Sequence
from pathlib import Path
from typing import Any, NoReturn, TypeVar

import click

from source_discovery import __version__
from source_discovery.config.loader import (
    LoadedProfile,
    builtin_profiles_dir,
    list_profiles,
    load_profile,
    profile_json_schema,
)
from source_discovery.core.errors import ConfigError, ExpressionError, PluginError, SourceDiscoveryError
from source_discovery.core.hashing import to_jsonable
from source_discovery.core.models import isoformat
from source_discovery.core.plugin import PluginKind, PluginRegistry
from source_discovery.core.text import counted
from source_discovery.core.yamlio import safe_dump
from source_discovery.pipeline import DEFAULT_STAGES, STAGES, Pipeline, RunResult, resolve_workspace

F = TypeVar("F", bound=Callable[..., Any])
T = TypeVar("T")

KIND_CHOICES = [kind.value for kind in PluginKind]


# -- helpers -------------------------------------------------------------------------------
class State:
    """Global options, with the profile and pipeline created lazily."""

    def __init__(self, profile: str | None, workspace: str | None, overrides: Sequence[str]) -> None:
        self.profile_ref = profile
        self.workspace = workspace
        self.overrides = list(overrides)
        self._loaded: LoadedProfile | None = None
        self._pipeline: Pipeline | None = None

    def loaded(self) -> LoadedProfile:
        if self._loaded is None:
            self._loaded = load_profile(self.profile_ref, overrides=self.overrides)
        return self._loaded

    def pipeline(self) -> Pipeline:
        if self._pipeline is None:
            self._pipeline = Pipeline(self.loaded(), workspace=self.workspace)
        return self._pipeline

    def close(self) -> None:
        if self._pipeline is not None:
            self._pipeline.close()
            self._pipeline = None


def _state(ctx: click.Context) -> State:
    state = ctx.find_object(State)
    assert state is not None
    return state


def echo_json(data: Any) -> None:
    click.echo(json.dumps(to_jsonable(data), ensure_ascii=False, indent=2))


def table(rows: Iterable[Sequence[Any]], headers: Sequence[str], *, max_width: int = 60) -> str:
    """Render a plain-text table."""

    def fmt(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, float):
            return f"{value:.2f}"
        text = str(value).replace("\n", " ")
        return text if len(text) <= max_width else text[: max_width - 1] + "…"

    body = [[fmt(v) for v in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in body:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()
    out = [line, "  ".join("-" * w for w in widths)]
    out.extend("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in body)
    return "\n".join(out)


class Terminated(BaseException):
    """The process was asked to stop (SIGTERM: systemd stopping the service, or its time limit)."""


class _Stop:
    """SIGTERM received, and the task of the coroutine a command runs (see _run_async)."""

    requested = False
    task: asyncio.Task[Any] | None = None


def _on_sigterm(signum: int, frame: Any) -> None:
    # Python's default ends the process at once: a run stayed "running", its evidence unsealed,
    # the browser and the connections open. A second SIGTERM still does that.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    _Stop.requested = True
    task = _Stop.task
    if task is not None and not task.done():
        # As asyncio does for Ctrl-C: the coroutine is cancelled, and stops at its next await
        # with the tasks of the browser and of the connections still going, so that it can
        # close them. Raised here, the error could land in one of those tasks, or leave the
        # event loop, which then cancels them all first: closing the browser waited for ever.
        task.cancel()
        task.get_loop().call_soon_threadsafe(lambda: None)  # wakes the loop if it is waiting
        return
    raise Terminated


def _run_async(coroutine: Coroutine[Any, Any, T]) -> T:
    """Run a command's coroutine, which SIGTERM cancels (see _on_sigterm)."""

    async def main() -> T:
        _Stop.task = asyncio.current_task()
        try:
            return await coroutine
        finally:
            _Stop.task = None

    try:
        return asyncio.run(main())
    except asyncio.CancelledError:
        if _Stop.requested:
            raise Terminated from None
        raise


def _end_by_sigterm() -> NoReturn:
    """End the process by SIGTERM after all, as its supervisor expects of a stopped process
    (systemd takes an exit code of 143 for a failure, the signal for a clean stop)."""
    context = click.get_current_context(silent=True)
    if context is not None:
        context.find_root().close()  # the workspace's databases, as at the end of every command
    if _Stop.requested:  # not when Terminated was raised without the signal
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)
    sys.exit(128 + signal.SIGTERM)  # where the signal does not end the process


def handle_errors(func: F) -> F:
    """Turn library errors into clean CLI errors (exit 2 for configuration/usage, 1 otherwise)."""

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (ConfigError, PluginError, ExpressionError) as exc:
            click.echo(f"configuration error: {exc}", err=True)
            sys.exit(2)
        except SourceDiscoveryError as exc:
            click.echo(f"error: {exc}", err=True)
            sys.exit(1)
        except sqlite3.Error as exc:
            # A workspace database that cannot be written: a full disk, no write permission, or
            # locked by another process for longer than the busy timeout.
            logging.getLogger(__name__).debug("database error", exc_info=True)
            click.echo(f"error: workspace database: {exc}", err=True)
            sys.exit(1)
        except OSError as exc:
            if exc.errno == errno.EPIPE:
                raise  # output piped to a program that stopped reading (| head): Click ends quietly
            logging.getLogger(__name__).debug("system error", exc_info=True)
            click.echo(f"error: {exc}", err=True)  # a full disk, a missing directory, no permission
            sys.exit(1)
        except KeyboardInterrupt:  # pragma: no cover - interactive
            click.echo("interrupted", err=True)
            sys.exit(130)
        except Terminated:
            click.echo("terminated", err=True)
            _end_by_sigterm()

    wrapper.__name__ = func.__name__
    wrapper.__doc__ = func.__doc__
    wrapper.__dict__.update(func.__dict__)
    return wrapper  # type: ignore[return-value]


def configure_logging(verbose: int, quiet: bool) -> None:
    level = logging.ERROR if quiet else (logging.WARNING, logging.INFO, logging.DEBUG)[min(verbose, 2)]
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
        force=True,
    )
    if verbose < 2:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


def print_run(result: RunResult, *, as_json: bool) -> None:
    if as_json:
        echo_json({"run": result.run.model_dump(mode="json"), "reports": [str(p) for p in result.report_files]})
        return
    run, stats = result.run, result.stats
    click.echo(f"run {run.id}: {run.status} (stages: {', '.join(run.stages)})")
    if "discover" in stats:
        d = stats["discover"]
        click.echo(
            f"  discover:   {counted(d.get('emitted', 0), 'candidate')}, {d.get('new', 0)} new, "
            f"{counted(len(d.get('errors', [])), 'discoverer error')}"
        )
        for error in d.get("errors", [])[:5]:
            click.echo(f"    ! {error[:160]}")
    if "verify" in stats:
        v = stats["verify"]
        click.echo(f"  verify:     {v.get('verified', 0)} verified, {counted(v.get('errors', 0), 'error')}")
    if "rescore" in stats:
        r = stats["rescore"]
        click.echo(f"  rescore:    {counted(r.get('verified', 0), 'source')} re-judged from stored evidence")
    if "classify" in stats:
        click.echo(f"  classify:   {counted(stats['classify'].get('classified', 0), 'source')}")
    if "prioritize" in stats:
        tiers = ", ".join(f"{k}: {v}" for k, v in sorted(stats["prioritize"].get("tiers", {}).items()))
        suffix = f" ({tiers})" if tiers else ""
        click.echo(f"  prioritize: {counted(stats['prioritize'].get('prioritized', 0), 'source')}{suffix}")
    prune = stats.get("prune") or {}
    if prune.get("artifacts"):
        click.echo(f"  prune:      {prune['artifacts']} old artifact(s) deleted, {prune['bytes'] / 1e6:.1f} MB freed")
    elif prune.get("error"):
        click.echo(f"  prune:      ! {prune['error'][:160]}")
    if run.evidence_root:
        click.echo(f"  evidence root: {run.evidence_root}")
    for path in result.report_files:
        click.echo(f"  report: {path}")


def _split_stages(value: str | None) -> list[str]:
    if not value:
        return list(DEFAULT_STAGES)
    stages = [s.strip() for s in value.split(",") if s.strip()]
    unknown = [s for s in stages if s not in STAGES]
    if unknown:
        raise click.BadParameter(f"unknown stage(s) {', '.join(unknown)}; choose from {', '.join(STAGES)}")
    return stages


# -- root group --------------------------------------------------------------------------------
@click.group(context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100})
@click.option("-p", "--profile", envvar="SD_PROFILE", help="Profile name or path (default: 'default').")
@click.option(
    "-w",
    "--workspace",
    envvar="SD_WORKSPACE",
    type=click.Path(file_okay=False),
    help="Workspace directory (catalog, evidence, reports).",
)
@click.option(
    "--set",
    "overrides",
    multiple=True,
    metavar="KEY=VALUE",
    help="Override a profile value, e.g. --set verification.sample_pages=5 (repeatable).",
)
@click.option("-v", "--verbose", count=True, help="More log output (-vv for debug).")
@click.option("-q", "--quiet", is_flag=True, help="Only log errors.")
@click.version_option(__version__, prog_name="source-discovery")
@click.pass_context
def main(
    ctx: click.Context,
    profile: str | None,
    workspace: str | None,
    overrides: tuple[str, ...],
    verbose: int,
    quiet: bool,
) -> None:
    """Source Discovery: discover, verify, classify, prioritise and report sources.

    Every criterion, weight and plugin is configured in a profile (see 'profiles list').
    """
    configure_logging(verbose, quiet)
    state = State(profile, workspace, overrides)
    ctx.obj = state
    ctx.call_on_close(state.close)
    if threading.current_thread() is threading.main_thread():  # where Python runs signal handlers
        _Stop.requested = False
        previous = signal.signal(signal.SIGTERM, _on_sigterm)
        ctx.call_on_close(lambda: signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL))


# -- pipeline commands ---------------------------------------------------------------------------
def _run_stages(
    ctx: click.Context,
    stages: list[str],
    *,
    limit: int | None = None,
    sources: Sequence[str] = (),
    reverify: bool = False,
    discoverers: Sequence[str] = (),
    top: int | None = None,
    as_json: bool = False,
    force_report: bool = False,
) -> RunResult:
    pipeline = _state(ctx).pipeline()
    result = _run_async(
        pipeline.run(
            stages,
            limit=limit,
            source_refs=list(sources) or None,
            reverify=reverify,
            discoverers=list(discoverers) or None,
            top=top,
            force_report=force_report,
        )
    )
    print_run(result, as_json=as_json)
    return result


@main.command()
@click.option("--stages", help=f"Comma-separated subset of: {', '.join(STAGES)}.")
@click.option("--limit", type=int, help="Maximum new candidates / sources to verify.")
@click.option("--source", "sources", multiple=True, help="Only verify these sources (id, prefix or URI).")
@click.option("--discoverer", "discoverers", multiple=True, help="Only run these discoverer ids.")
@click.option("--reverify", is_flag=True, help="Verify sources again even if recently verified.")
@click.option("--top", type=int, help="Only report the N best sources.")
@click.option(
    "--iterations",
    type=int,
    default=1,
    show_default=True,
    help="Repeat the whole pipeline (e.g. to follow outlinks of new sources).",
)
@click.option("--json", "as_json", is_flag=True, help="Print the run record as JSON.")
@click.pass_context
@handle_errors
def run(
    ctx: click.Context,
    stages: str | None,
    limit: int | None,
    sources: tuple[str, ...],
    discoverers: tuple[str, ...],
    reverify: bool,
    top: int | None,
    iterations: int,
    as_json: bool,
) -> None:
    """Run the pipeline: discover → verify → classify → prioritize → report."""
    selected = _split_stages(stages)
    for _ in range(max(1, iterations)):
        _run_stages(
            ctx,
            selected,
            limit=limit,
            sources=sources,
            reverify=reverify,
            discoverers=discoverers,
            top=top,
            as_json=as_json,
        )


@main.command()
@click.option("--discoverer", "discoverers", multiple=True, help="Only run these discoverer ids.")
@click.option("--limit", type=int, help="Maximum number of new candidates.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def discover(ctx: click.Context, discoverers: tuple[str, ...], limit: int | None, as_json: bool) -> None:
    """Find candidate sources with the configured discoverers."""
    _run_stages(ctx, ["discover"], limit=limit, discoverers=discoverers, as_json=as_json)


@main.command()
@click.option("--source", "sources", multiple=True, help="Sources to verify (id, prefix or URI).")
@click.option("--limit", type=int, help="Maximum number of sources to verify.")
@click.option("--reverify", is_flag=True, help="Include recently verified sources.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def verify(ctx: click.Context, sources: tuple[str, ...], limit: int | None, reverify: bool, as_json: bool) -> None:
    """Collect evidence and evaluate criteria."""
    _run_stages(ctx, ["verify"], limit=limit, sources=sources, reverify=reverify, as_json=as_json)


@main.command()
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def classify(ctx: click.Context, as_json: bool) -> None:
    """Label verified sources."""
    _run_stages(ctx, ["classify"], as_json=as_json)


@main.command()
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def prioritize(ctx: click.Context, as_json: bool) -> None:
    """Score and rank verified sources."""
    _run_stages(ctx, ["prioritize"], as_json=as_json)


@main.command()
@click.option("--source", "sources", multiple=True, help="Only these sources (id, prefix or URI).")
@click.option("--report/--no-report", "write_report", default=True, show_default=True, help="Write reports.")
@click.option("--top", type=int, help="Only report the N best sources.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def rescore(ctx: click.Context, sources: tuple[str, ...], write_report: bool, top: int | None, as_json: bool) -> None:
    """Re-judge stored evidence with the current profile (offline: no network access).

    Use it after changing criteria, rules, weights or gates.
    """
    stages = ["rescore", "classify", "prioritize"] + (["report"] if write_report else [])
    _run_stages(ctx, stages, sources=sources, top=top, as_json=as_json)


@main.command()
@click.option("--top", type=int, help="Only report the N best sources.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def report(ctx: click.Context, top: int | None, as_json: bool) -> None:
    """Write reports for the current catalog state."""
    _run_stages(ctx, ["report"], top=top, as_json=as_json, force_report=True)


@main.command()
@click.argument("urls", nargs=-1, required=True)
@click.option("--kind", default="website", show_default=True, help="Source kind of the URLs.")
@click.option("--report/--no-report", "write_report", default=False, help="Also write report files.")
@click.option("--json", "as_json", is_flag=True, help="Print full results as JSON.")
@click.pass_context
@handle_errors
def evaluate(ctx: click.Context, urls: tuple[str, ...], kind: str, write_report: bool, as_json: bool) -> None:
    """Evaluate the given URLs right away (adds them to the catalog)."""
    pipeline = _state(ctx).pipeline()
    added = pipeline.add_sources(list(urls), kind=kind)
    refs = [source.id for source, _ in added]
    stages = ["verify", "classify", "prioritize"] + (["report"] if write_report else [])
    result = _run_async(pipeline.run(stages, source_refs=refs, reverify=True, force_report=write_report))
    rows = []
    payload = []
    for ref in refs:
        source = pipeline.catalog.get_source(ref)
        if source is None:
            continue
        priority = pipeline.catalog.priority(ref)
        results = pipeline.catalog.results(ref)
        labels = pipeline.catalog.labels(ref)
        payload.append(
            {
                "source": source.model_dump(mode="json"),
                "priority": priority.model_dump(mode="json") if priority else None,
                "criteria": {k: r.model_dump(mode="json") for k, r in results.items()},
                "labels": {k: lab.value for k, lab in labels.items()},
            }
        )
        if not as_json:
            state = "excluded" if priority and priority.excluded else (priority.tier if priority else "")
            click.echo(f"\n{source.uri}  score {priority.score if priority else 0:.1f}  {state}")
            for reason in (priority.reasons if priority else [])[:3]:
                click.echo(f"  · {reason}")
            rows = [(k, r.status.value, r.score, r.message) for k, r in results.items()]
            click.echo(table(rows, ["criterion", "status", "score", "finding"], max_width=90))
    if as_json:
        echo_json({"run": result.run.id, "results": payload})
    elif write_report:
        for path in result.report_files:
            click.echo(f"report: {path}")


# -- sources -------------------------------------------------------------------------------------
@main.group()
def sources() -> None:
    """List, inspect, add and remove catalog sources."""


@sources.command("list")
@click.option("--status", help="Filter by status (new, verified, error).")
@click.option(
    "--order", type=click.Choice(["priority", "newest", "oldest", "uri"]), default="priority", show_default=True
)
@click.option("--limit", type=int, default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def sources_list(ctx: click.Context, status: str | None, order: str, limit: int, as_json: bool) -> None:
    """List sources (best first)."""
    pipeline = _state(ctx).pipeline()
    items = pipeline.catalog.sources(status=status, order=order, limit=limit)
    priorities = {s.id: p for s in items if (p := pipeline.catalog.priority(s.id)) is not None}
    if as_json:
        echo_json(
            [
                {
                    **s.model_dump(mode="json"),
                    "priority": priorities[s.id].model_dump(mode="json") if s.id in priorities else None,
                }
                for s in items
            ]
        )
        return
    rows = []
    for source in items:
        priority = priorities.get(source.id)
        tier = ("excluded" if priority.excluded else priority.tier) if priority else ""
        rows.append(
            (source.id[:12], priority.score if priority else None, tier, source.status, source.kind, source.uri)
        )
    click.echo(table(rows, ["id", "score", "tier", "status", "kind", "uri"], max_width=80))
    click.echo(f"\n{pipeline.catalog.count_sources()} sources in {pipeline.workspace}")


@sources.command("show")
@click.argument("ref")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def sources_show(ctx: click.Context, ref: str, as_json: bool) -> None:
    """Show a source with its criteria, labels, priority and evidence."""
    pipeline = _state(ctx).pipeline()
    source = pipeline.catalog.get_source(ref)
    if source is None:
        raise SourceDiscoveryError(f"no source matches {ref!r}")
    results = pipeline.catalog.results(source.id)
    labels = pipeline.catalog.labels(source.id)
    priority = pipeline.catalog.priority(source.id)
    evidence = pipeline.store.latest(source.id)
    discoveries = pipeline.catalog.discoveries(source.id)
    if as_json:
        echo_json(
            {
                "source": source.model_dump(mode="json"),
                "priority": priority.model_dump(mode="json") if priority else None,
                "criteria": {k: r.model_dump(mode="json") for k, r in results.items()},
                "labels": {k: lab.model_dump(mode="json") for k, lab in labels.items()},
                "evidence": {
                    k: {"id": e.id, "digest": e.digest, "method": e.method, "retrieved_at": isoformat(e.retrieved_at)}
                    for k, e in evidence.items()
                },
                "discoveries": [d.model_dump(mode="json") for d in discoveries],
            }
        )
        return
    click.echo(f"{source.uri}\n  id {source.id}  kind {source.kind}  status {source.status}")
    if source.title:
        click.echo(f"  title {source.title}")
    click.echo(f"  first seen {isoformat(source.first_seen)}  last verified {isoformat(source.last_verified)}")
    if priority:
        state = "excluded" if priority.excluded else f"rank {priority.rank}, tier {priority.tier}"
        click.echo(f"  score {priority.score:.1f} ({state})")
        for reason in priority.reasons:
            click.echo(f"    · {reason}")
        for adjustment in priority.adjustments:
            click.echo(f"    · adjustment {adjustment}")
    if results:
        click.echo("")
        click.echo(
            table(
                [(k, r.status.value, r.score, r.confidence, r.message) for k, r in results.items()],
                ["criterion", "status", "score", "conf", "finding"],
                max_width=90,
            )
        )
    if labels:
        click.echo("\nlabels: " + ", ".join(f"{k}={v.value}" for k, v in sorted(labels.items())))
    if evidence:
        click.echo("evidence: " + ", ".join(f"{k}:{e.id[:12]}" for k, e in sorted(evidence.items())))
    if discoveries:
        click.echo("discovered by: " + ", ".join(sorted({d.discoverer for d in discoveries})))


@sources.command("add")
@click.argument("urls", nargs=-1, required=True)
@click.option("--kind", default="website", show_default=True)
@click.option("--title")
@click.option("--unit", type=click.Choice(["keep", "site", "page"]), default="keep", show_default=True)
@click.pass_context
@handle_errors
def sources_add(ctx: click.Context, urls: tuple[str, ...], kind: str, title: str | None, unit: str) -> None:
    """Add sources manually."""
    pipeline = _state(ctx).pipeline()
    for source, created in pipeline.add_sources(list(urls), kind=kind, unit=unit, title=title):
        click.echo(f"{'added' if created else 'exists'} {source.id[:12]} {source.uri}")


@sources.command("remove")
@click.argument("refs", nargs=-1, required=True)
@click.pass_context
@handle_errors
def sources_remove(ctx: click.Context, refs: tuple[str, ...]) -> None:
    """Remove sources from the catalog.

    Their evidence records are kept (the store is append-only); their raw artifacts are pruned
    after evidence.keep_artifacts_for, like those of replaced pages.
    """
    pipeline = _state(ctx).pipeline()
    for ref in refs:
        source = pipeline.catalog.get_source(ref)
        if source is None:
            click.echo(f"not found: {ref}", err=True)
            continue
        pipeline.catalog.delete_source(source.id)
        click.echo(f"removed {source.id[:12]} {source.uri}")


# -- evidence ------------------------------------------------------------------------------------
@main.group()
def evidence() -> None:
    """Inspect, verify and export evidence."""


@evidence.command("show")
@click.argument("ref")
@click.option("--kind", help="Only this evidence kind (when REF is a source).")
@click.option("--history", is_flag=True, help="Show all versions, not only the latest.")
@click.pass_context
@handle_errors
def evidence_show(ctx: click.Context, ref: str, kind: str | None, history: bool) -> None:
    """Show evidence by id, or the latest evidence of a source (as JSON)."""
    pipeline = _state(ctx).pipeline()
    record = pipeline.store.get(ref) if len(ref) >= 8 else None
    if record is not None:
        echo_json(record.model_dump(mode="json"))
        return
    source = pipeline.catalog.get_source(ref)
    if source is None:
        raise SourceDiscoveryError(f"no evidence or source matches {ref!r}")
    if history:
        echo_json([e.model_dump(mode="json") for e in pipeline.store.history(source.id, kind)])
        return
    latest = pipeline.store.latest(source.id, [kind] if kind else None)
    echo_json({k: e.model_dump(mode="json") for k, e in sorted(latest.items())})


@evidence.command("artifact")
@click.argument("sha256")
@click.option("-o", "--output", type=click.Path(dir_okay=False), help="Write to a file instead of stdout.")
@click.pass_context
@handle_errors
def evidence_artifact(ctx: click.Context, sha256: str, output: str | None) -> None:
    """Print or save a raw archived artifact (verified against its hash)."""
    content = _state(ctx).pipeline().store.get_artifact(sha256)
    if output:
        Path(output).write_bytes(content)
        click.echo(f"wrote {len(content)} bytes to {output}")
    else:
        click.echo(content.decode("utf-8", errors="replace"), nl=False)


@evidence.command("verify")
@click.option("--run", "run_id", help="Only check evidence of this run.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def evidence_verify(ctx: click.Context, run_id: str | None, as_json: bool) -> None:
    """Check digests of evidence records, artifacts and sealed run roots."""
    integrity = _state(ctx).pipeline().store.verify(run_id)
    if as_json:
        echo_json(integrity.to_dict())
    else:
        pruned = f" (and {integrity.artifacts_pruned} pruned)" if integrity.artifacts_pruned else ""
        click.echo(
            f"evidence: {integrity.evidence_checked}, artifacts: {integrity.artifacts_checked}{pruned}, "
            f"runs: {integrity.runs_checked}"
        )
        for problem in integrity.problems[:50]:
            click.echo(f"  ! {problem}")
        click.echo("OK" if integrity.ok else f"{len(integrity.problems)} problem(s) found")
    if not integrity.ok:
        sys.exit(1)


@evidence.command("prune")
@click.option(
    "--older-than",
    help="Prune the artifacts whose content was not stored again for this long (e.g. '90d'); "
    "by default the profile's evidence.keep_artifacts_for.",
)
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def evidence_prune(ctx: click.Context, older_than: str | None, yes: bool, as_json: bool) -> None:
    """Delete raw artifacts that only older evidence cites (evidence records are kept).

    Runs that discover or verify do this on their own; this is for a lower limit right away.
    """
    from source_discovery.config.schema import parse_duration
    from source_discovery.storage.lock import workspace_lock

    pipeline = _state(ctx).pipeline()
    if older_than is not None:
        try:
            seconds = parse_duration(older_than)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="--older-than") from None
    else:
        seconds = pipeline.profile.evidence.keep_artifacts_for
        if not seconds:
            raise ConfigError("evidence.keep_artifacts_for is 0, which keeps every artifact; give --older-than")
    if not yes:
        days = f"{seconds / 86400:g} day(s)"
        click.confirm(
            f"delete the artifacts not stored for {days} that no current evidence or discovery cites?", abort=True
        )
    with workspace_lock(pipeline.workspace):  # not while a run stores artifacts
        result = pipeline.prune_artifacts(seconds)
    if as_json:
        echo_json(result)
    else:
        click.echo(f"pruned {result['artifacts']} artifact(s), {result['bytes'] / 1e6:.1f} MB freed")


@evidence.command("export")
@click.option("--format", "fmt", type=click.Choice(["jsonl", "bagit", "warc"]), required=True)
@click.option(
    "-o", "--output", type=click.Path(), required=True, help="Output file (jsonl, warc[.gz]) or directory (bagit)."
)
@click.option("--run", "run_id", help="Only export evidence of this run.")
@click.pass_context
@handle_errors
def evidence_export(ctx: click.Context, fmt: str, output: str, run_id: str | None) -> None:
    """Export evidence as JSON Lines, a BagIt bag or a WARC file."""
    from source_discovery.evidence.export import export_bagit, export_jsonl, export_warc
    from source_discovery.evidence.store import LocalEvidenceStore

    store = _state(ctx).pipeline().store
    if not isinstance(store, LocalEvidenceStore):
        raise SourceDiscoveryError("export is supported for the 'local' evidence store")
    path = Path(output)
    if fmt == "jsonl":
        count = export_jsonl(store, path, run_id)
        click.echo(f"exported {count} evidence records to {path}")
    elif fmt == "bagit":
        export_bagit(store, path, run_id)
        click.echo(f"wrote BagIt bag to {path}")
    else:
        export_warc(store, path, run_id)
        click.echo(f"wrote WARC file {path}")


# -- runs ----------------------------------------------------------------------------------------
@main.group()
def runs() -> None:
    """Show past runs."""


@runs.command("list")
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def runs_list(ctx: click.Context, limit: int, as_json: bool) -> None:
    """List recent runs."""
    items = _state(ctx).pipeline().catalog.runs(limit)
    if as_json:
        echo_json([r.model_dump(mode="json") for r in items])
        return
    click.echo(
        table(
            [
                (r.id, r.status, ",".join(r.stages), r.profile, isoformat(r.started_at), (r.evidence_root or "")[:16])
                for r in items
            ],
            ["run", "status", "stages", "profile", "started", "evidence root"],
        )
    )


@runs.command("show")
@click.argument("run_id")
@click.pass_context
@handle_errors
def runs_show(ctx: click.Context, run_id: str) -> None:
    """Show a run record (JSON)."""
    record = _state(ctx).pipeline().catalog.get_run(run_id)
    if record is None:
        raise SourceDiscoveryError(f"no run {run_id!r}")
    echo_json(record.model_dump(mode="json"))


# -- plugins -------------------------------------------------------------------------------------
def _registry(ctx: click.Context) -> PluginRegistry:
    state = _state(ctx)
    registry = PluginRegistry()
    try:
        loaded = state.loaded()
        paths = [str(loaded.base_dir / p) for p in loaded.profile.plugins.paths]
        registry.import_modules(loaded.profile.plugins.modules, paths)
    except ConfigError:
        pass
    return registry


@main.group()
def plugins() -> None:
    """List and describe plugins."""


@plugins.command("list")
@click.option("--kind", type=click.Choice(KIND_CHOICES), help="Only this plugin kind.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@handle_errors
def plugins_list(ctx: click.Context, kind: str | None, as_json: bool) -> None:
    """List available plugins (built-in, installed and profile-local)."""
    registry = _registry(ctx)
    kinds = [PluginKind(kind)] if kind else list(PluginKind)
    rows, data = [], []
    for plugin_kind in kinds:
        for name, cls in sorted(registry.available(plugin_kind).items()):
            summary = cls.help_text().splitlines()
            rows.append((plugin_kind.value, name, cls.version, summary[0] if summary else ""))
            data.append(
                {
                    "kind": plugin_kind.value,
                    "name": name,
                    "version": cls.version,
                    "class": f"{cls.__module__}:{cls.__qualname__}",
                }
            )
    if as_json:
        echo_json(data)
    else:
        click.echo(table(rows, ["kind", "name", "version", "description"], max_width=80))


@plugins.command("describe")
@click.argument("name")
@click.option("--kind", type=click.Choice(KIND_CHOICES), help="Disambiguate when names collide.")
@click.pass_context
@handle_errors
def plugins_describe(ctx: click.Context, name: str, kind: str | None) -> None:
    """Show a plugin's description and parameter schema (JSON)."""
    registry = _registry(ctx)
    kinds = [PluginKind(kind)] if kind else list(PluginKind)
    found = [registry.available(k)[name].describe() for k in kinds if name in registry.available(k)]
    if not found:
        raise SourceDiscoveryError(f"no plugin named {name!r}")
    echo_json(found[0] if len(found) == 1 else found)


# -- config & profiles -------------------------------------------------------------------------------
@main.group()
def config() -> None:
    """Validate and show the effective configuration."""


@config.command("validate")
@click.pass_context
@handle_errors
def config_validate(ctx: click.Context) -> None:
    """Load the profile and instantiate every enabled plugin."""
    state = _state(ctx)
    loaded = state.loaded()
    # Validate against a scratch workspace so that checking a profile never writes to the real one.
    with tempfile.TemporaryDirectory(prefix="sd-validate-") as scratch, Pipeline(loaded, workspace=scratch) as pipeline:
        problems = pipeline.validate()
    workspace = resolve_workspace(state.workspace, loaded.profile.workspace)
    existing = workspace
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    if not os.access(existing, os.W_OK):
        problems.append(f"workspace {workspace}: {existing} is not writable")
    for problem in problems:
        click.echo(f"  ! {problem}", err=True)
    if problems:
        click.echo(f"profile {loaded.name}: {len(problems)} problem(s)", err=True)
        sys.exit(2)
    click.echo(f"profile {loaded.name} is valid ({', '.join(str(f) for f in loaded.files)})")


@config.command("show")
@click.option("--format", "fmt", type=click.Choice(["yaml", "json"]), default="yaml", show_default=True)
@click.pass_context
@handle_errors
def config_show(ctx: click.Context, fmt: str) -> None:
    """Print the effective profile after inheritance, overrides and env expansion."""
    loaded = _state(ctx).loaded()
    data = loaded.profile.model_dump(mode="json")
    if fmt == "json":
        echo_json(data)
    else:
        click.echo(f"# profile {loaded.name}, digest {loaded.digest}")
        click.echo(safe_dump(data), nl=False)


@config.command("schema")
def config_schema() -> None:
    """Print the JSON Schema of profile files."""
    echo_json(profile_json_schema())


@main.group()
def profiles() -> None:
    """Built-in and local profiles."""


@profiles.command("list")
@handle_errors
def profiles_list() -> None:
    """List profiles on the search path (./profiles, $SD_PROFILE_PATH, built-ins)."""
    items = list_profiles()
    click.echo(
        table([(p["name"], p["description"], p["path"]) for p in items], ["name", "description", "path"], max_width=70)
    )


@main.command()
@click.argument("directory", type=click.Path(file_okay=False), default=".")
@click.option(
    "--extends", "base", default="default", show_default=True, help="Built-in profile the new profile extends."
)
@click.option("--name", default="my-profile", show_default=True)
@handle_errors
def init(directory: str, base: str, name: str) -> None:
    """Create a starter profile (profile.yaml + seeds.txt) in DIRECTORY."""
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    profile_path = target / "profile.yaml"
    if profile_path.exists():
        raise SourceDiscoveryError(f"{profile_path} already exists")
    if not (builtin_profiles_dir() / f"{base}.yaml").exists():
        raise ConfigError(f"unknown built-in profile {base!r}")
    profile_path.write_text(STARTER_PROFILE.format(name=name, base=base), encoding="utf-8")
    seeds = target / "seeds.txt"
    if not seeds.exists():
        seeds.write_text("# One URL per line: url | kind | title\n", encoding="utf-8")
    gitignore = target / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("sd-workspace/\n", encoding="utf-8")
    click.echo(f"created {profile_path} and {seeds}")
    click.echo(f"next: source-discovery -p {profile_path} config validate")


STARTER_PROFILE = """\
# Profile created by `source-discovery init`. Every built-in setting can be changed here;
# see `source-discovery config show` for the effective configuration.
extends: {base}

profile:
  name: {name}
  description: Describe what you are looking for.

workspace: sd-workspace

# The languages wanted: where a site offers a choice, its pages are read in them, and the
# language criterion wants them.
vars:
  languages: [en]

http:
  contact: ${{SD_CONTACT:-}}

discovery:
  discoverers:
    - id: seeds
      params:
        files: [seeds.txt]

verification:
  criteria:
    - id: language
      # enabled: true        # uncomment to judge the language (ai-training does already)

prioritization:
  prioritizer:
    params:
      weights: {{}}
"""


# -- rules -----------------------------------------------------------------------------------------
@main.group()
def rules() -> None:
    """Work with rule expressions."""


@rules.command("test")
@click.argument("expression")
@click.option("--source", "source_ref", help="Evaluate against this source's evidence and results.")
@click.pass_context
@handle_errors
def rules_test(ctx: click.Context, expression: str, source_ref: str | None) -> None:
    """Evaluate an EXPRESSION (or structured YAML condition) and print the result."""
    from source_discovery.core.yamlio import safe_load
    from source_discovery.rules.conditions import compile_condition
    from source_discovery.rules.context import CONTEXT_NAMES, build_context
    from source_discovery.rules.expr import Expression, is_unknown

    spec: Any = expression
    if expression.lstrip().startswith(("{", "all:", "any:", "not:", "field:")):
        spec = safe_load(expression)
    context: dict[str, Any] = {name: {} for name in CONTEXT_NAMES}
    if source_ref:
        pipeline = _state(ctx).pipeline()
        source = pipeline.catalog.get_source(source_ref)
        if source is None:
            raise SourceDiscoveryError(f"no source matches {source_ref!r}")
        context = build_context(
            source,
            evidence=pipeline.store.latest(source.id),
            results=pipeline.catalog.results(source.id),
            labels=pipeline.catalog.labels(source.id),
            priority=pipeline.catalog.priority(source.id),
            variables=pipeline.profile.vars,
            suffixes=pipeline.knowledge.public_suffixes,
        )
    if isinstance(spec, str):
        value = Expression(spec, allowed_names=CONTEXT_NAMES).evaluate(context)
    else:
        value = compile_condition(spec, allowed_names=CONTEXT_NAMES).evaluate(context)
    click.echo("UNKNOWN" if is_unknown(value) else json.dumps(to_jsonable(value), ensure_ascii=False))


# -- misc ------------------------------------------------------------------------------------------
@main.command()
def version() -> None:
    """Print version information."""
    import platform

    click.echo(f"source-discovery {__version__} (Python {platform.python_version()}, {platform.machine()})")


@main.command("clean")
@click.option("--reports", is_flag=True, help="Delete generated reports.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@click.pass_context
@handle_errors
def clean(ctx: click.Context, reports: bool, yes: bool) -> None:
    """Delete generated report directories (the catalog and evidence are never touched)."""
    if not reports:
        click.echo("nothing to do (use --reports)")
        return
    pipeline = _state(ctx).pipeline()
    root, made = pipeline.reporting_engine().generated(pipeline.profile.name)
    if not made:
        click.echo(f"no report directories in {root}")
        return
    if not yes:
        click.confirm(f"delete {counted(len(made), 'report directory', 'report directories')} in {root}?", abort=True)
    for path in made:
        shutil.rmtree(path)
    with contextlib.suppress(OSError):
        root.rmdir()  # when nothing else is there
    click.echo(f"deleted {counted(len(made), 'report directory', 'report directories')} in {root}")


if __name__ == "__main__":  # pragma: no cover
    main()
