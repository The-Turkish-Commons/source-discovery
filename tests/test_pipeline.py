"""End-to-end runs of the pipeline against the simulated web in ``tests/mockweb.py``."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from source_discovery.pipeline import Pipeline
from tests.conftest import EXAMPLE_PROFILE
from tests.mockweb import TEXT_EN, MockWeb, html_page, paragraphs, text

EXTERNAL_DISCOVERERS = [
    "hf_turkish",
    "hf_multilingual",
    "zenodo_turkish",
    "doaj_turkish",
    "archive_turkish",
    "wikidata_public_bodies",
    "commoncrawl_tr",
    "ibb_open_data",
    "outlinks",
]


def run(pipeline: Pipeline, **kwargs: Any):  # type: ignore[no-untyped-def]
    return asyncio.run(pipeline.run(**kwargs))


def report_rows(pipeline: Pipeline, run_id: str) -> dict[str, dict[str, Any]]:
    report = json.loads((pipeline.workspace / "reports" / run_id / "report.json").read_text())
    return {row["source"]["host"]: row for row in report["rows"]}


def test_old_report_directories_are_deleted(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    pipeline = make_pipeline("default", overrides=["reporting.keep=3"])
    reports = pipeline.workspace / "reports"
    older = [f"2026120{day}T020000Z-{day:06x}" for day in range(1, 6)]  # five earlier runs
    for name in [*older, "notes", "2026-12-01"]:  # and directories that are not run reports
        (reports / name).mkdir(parents=True)
        (reports / name / "report.md").write_text("#")
    outcome = run(pipeline)
    kept = sorted(p.name for p in reports.iterdir())
    assert kept == sorted([*older[-2:], outcome.run.id, "notes", "2026-12-01", "latest"])
    assert (reports / outcome.run.id / "report.json").exists()


def test_reports_hold_evidence_data_only_when_written(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    # Report rows held the data of all their evidence (most of a report's memory) though only
    # a JSON reporter with include_evidence_data writes it; the JSON report was one string.
    pipeline = make_pipeline("default")
    outcome = run(pipeline)
    engine = pipeline.reporting_engine()
    report = engine.build(outcome.run, profile="default", profile_digest="d")
    evidence = [ev for row in report.rows for ev in row.evidence.values()]
    assert evidence
    assert all(ev.data == {} for ev in evidence)
    written = json.loads((pipeline.workspace / "reports" / outcome.run.id / "report.json").read_text())
    assert written["rows"] == json.loads(json.dumps(report.to_dict()))["rows"]  # written row by row
    assert len(engine.build(outcome.run, profile="default", profile_digest="d", top=1).rows) == 1

    with_data = make_pipeline(
        "default",
        overrides=['reporting.reporters=[{"id": "json", "params": {"include_evidence_data": true, "indent": null}}]'],
    )
    run(with_data)
    report = with_data.reporting_engine().build(None, profile="default", profile_digest="d")
    assert any(ev.data for row in report.rows for ev in row.evidence.values())
    (with_data.workspace / "compact").mkdir()
    path = with_data.reporting_engine().reporters[0].write(report, with_data.workspace / "compact")[0]
    assert path.read_text() == json.dumps(report.to_dict(include_evidence_data=True), ensure_ascii=False) + "\n"


def test_default_profile(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    pipeline = make_pipeline("default")
    assert pipeline.validate() == []
    outcome = run(pipeline)
    assert outcome.run.status == "completed"
    assert outcome.run.evidence_root
    assert len(outcome.run.evidence_root) == 64
    names = sorted(p.name for p in outcome.report_files)
    assert names == ["report.html", "report.json", "report.md", "sources.csv", "sources.jsonl"]
    assert (pipeline.workspace / "reports" / "latest" / "report.json").exists()

    rows = report_rows(pipeline, outcome.run.id)
    open_row, closed, arsiv = rows["open.example.org"], rows["closed.example.com"], rows["arsiv.example.tr"]
    assert open_row["criteria"]["license"]["status"] == "pass"
    assert open_row["criteria"]["license"]["details"]["license"] == "CC-BY-4.0"
    assert arsiv["criteria"]["license"]["details"]["license"] == "CC-BY-SA-4.0"
    assert closed["criteria"]["license"]["status"] == "fail"
    assert closed["criteria"]["ai_optout"]["status"] == "warn"  # the default profile only warns
    assert open_row["priority"]["score"] > closed["priority"]["score"]
    assert open_row["source"]["title"] == "Open Library"
    assert open_row["labels"]["platform"]["value"] == "wordpress"
    assert open_row["priority"]["rank"] == 1

    # evidence is sealed and verifiable
    assert pipeline.store.verify(outcome.run.id).ok
    assert pipeline.store.run_root(outcome.run.id) == outcome.run.evidence_root


def test_politeness(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    run(make_pipeline("default"))
    for host in ("open.example.org", "closed.example.com", "arsiv.example.tr"):
        paths = web.paths_requested(host)
        assert paths[0] == "/robots.txt", (host, paths)
        assert paths.count("/robots.txt") == 1
    assert "/yonetim/" not in web.paths_requested("arsiv.example.tr")
    agents = {r.headers.get("user-agent", "") for r in web.requests}
    assert all("SourceDiscovery" in agent for agent in agents)


def test_ai_training_profile(make_pipeline: Callable[..., Pipeline]) -> None:
    pipeline = make_pipeline("ai-training")
    outcome = run(pipeline)
    rows = report_rows(pipeline, outcome.run.id)
    closed = rows["closed.example.com"]
    assert closed["priority"]["excluded"]
    assert closed["criteria"]["ai_optout"]["status"] == "fail"
    signals = {f["signal"] for f in closed["criteria"]["ai_optout"]["details"]["signals"]}
    assert {"robots_agents", "content_usage", "tdmrep"} <= signals
    assert closed["criteria"]["usage_rights"]["status"] == "fail"
    assert rows["arsiv.example.tr"]["criteria"]["language"]["status"] == "fail"  # profile wants English
    assert rows["open.example.org"]["priority"]["tier"] == "A"


def test_turkish_commons_profile(make_pipeline: Callable[..., Pipeline]) -> None:
    overrides = [f"discovery.discoverers.{name}.enabled=false" for name in EXTERNAL_DISCOVERERS]
    overrides += ["discovery.discoverers.seeds.params.files=[]"]
    pipeline = make_pipeline(str(EXAMPLE_PROFILE), overrides)
    assert pipeline.validate() == []
    outcome = run(pipeline)
    rows = report_rows(pipeline, outcome.run.id)
    arsiv = rows["arsiv.example.tr"]
    assert arsiv["criteria"]["language"]["status"] == "pass"
    assert arsiv["priority"]["tier"] in ("A", "B")
    assert not arsiv["priority"]["excluded"]
    assert rows["open.example.org"]["priority"]["excluded"]  # English content is gated out
    assert any("gate language" in r for r in rows["open.example.org"]["priority"]["reasons"])
    report_md = (pipeline.workspace / "reports" / outcome.run.id / "report.md").read_text()
    assert "Açık Arşiv" in report_md


def test_discoverer_failures_are_isolated(make_pipeline: Callable[..., Pipeline]) -> None:
    pipeline = make_pipeline(str(EXAMPLE_PROFILE), ["discovery.discoverers.seeds.params.files=[]"])
    outcome = run(pipeline, stages=["discover"])
    assert outcome.run.status == "completed"
    discover = outcome.stats["discover"]
    assert discover["errors"]
    assert pipeline.catalog.count_sources() >= 3


def test_incremental_runs(make_pipeline: Callable[..., Pipeline]) -> None:
    pipeline = make_pipeline("default")
    first = run(pipeline)
    assert len(first.verified_ids) == 3
    second = run(pipeline)
    assert second.verified_ids == []  # nothing is due for re-verification yet
    third = run(pipeline, reverify=True, limit=1)
    assert len(third.verified_ids) == 1
    assert len(pipeline.catalog.runs()) == 3


def test_rescore_uses_stored_evidence_only(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, tmp_path: Path
) -> None:
    workspace = tmp_path / "shared"
    first = make_pipeline("default", workspace=workspace)
    outcome = run(first)
    before = report_rows(first, outcome.run.id)["closed.example.com"]
    assert before["criteria"]["ai_optout"]["status"] == "warn"
    first.close()
    requests_before = len(web.requests)

    # stricter judgement, new weights, a gate: no new requests are made
    stricter = make_pipeline(
        "default",
        [
            "verification.criteria.ai_optout.params.on_optout=fail",
            "prioritization.prioritizer.params.gates=[availability, ai_optout]",
        ],
        workspace=workspace,
    )
    rescored = run(stricter, stages=["rescore", "classify", "prioritize", "report"])
    assert len(web.requests) == requests_before
    assert rescored.stats["rescore"]["verified"] == 3
    after = report_rows(stricter, rescored.run.id)["closed.example.com"]
    assert after["criteria"]["ai_optout"]["status"] == "fail"
    assert after["priority"]["excluded"]
    # results cite the original evidence
    assert after["criteria"]["ai_optout"]["evidence"] == before["criteria"]["ai_optout"]["evidence"]
    assert outcome.run.evidence_root  # the first run sealed its evidence
    assert rescored.run.evidence_root is None  # the rescore recorded none: no root of nothing


def test_single_source_and_stage_selection(make_pipeline: Callable[..., Pipeline]) -> None:
    pipeline = make_pipeline("default", seeds=False)
    pipeline.add_sources(["https://open.example.org/"])
    outcome = run(pipeline, stages=["verify", "classify", "prioritize"], source_refs=["https://open.example.org/"])
    assert outcome.report_files == []
    assert pipeline.catalog.priority(outcome.verified_ids[0]) is not None


def test_private_addresses_are_refused(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    pipeline = make_pipeline("default", seeds=False)
    pipeline.add_sources(["http://127.0.0.1/", "http://intranet.localhost/"])
    outcome = run(pipeline, stages=["verify", "prioritize"])
    assert outcome.run.status == "completed"
    assert not web.requests
    for source in pipeline.catalog.sources():
        assert pipeline.catalog.results(source.id)["availability"].status.value in ("fail", "error")


def test_robots_disallow_all_blocks_pages(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    web.add("private.example.net", "/robots.txt", text("User-agent: *\nDisallow: /\n", "text/plain"))
    web.add("private.example.net", "/", text(html_page("Private", paragraphs(TEXT_EN))))
    pipeline = make_pipeline("default", seeds=False)
    pipeline.add_sources(["https://private.example.net/"])
    run(pipeline, stages=["verify"])
    assert web.paths_requested("private.example.net") == ["/robots.txt"]
    source = pipeline.catalog.get_source("https://private.example.net/")
    assert source is not None
    results = pipeline.catalog.results(source.id)
    assert results["robots"].status.value == "fail"


def test_server_errors_on_robots_mean_disallow(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    web.add("flaky.example.net", "/robots.txt", lambda request: httpx.Response(503, text="busy"))
    web.add("flaky.example.net", "/", text(html_page("Flaky", paragraphs(TEXT_EN))))
    pipeline = make_pipeline("default", seeds=False)
    pipeline.add_sources(["https://flaky.example.net/"])
    run(pipeline, stages=["verify"])
    assert "/" not in web.paths_requested("flaky.example.net")
    source = pipeline.catalog.get_source("https://flaky.example.net/")
    assert source is not None
    results = pipeline.catalog.results(source.id)
    # Not a refusal by the site: undecided, and verified again after retry_errors_after.
    assert results["robots"].status.value == "unknown"
    assert results["availability"].status.value == "unknown"
    assert (source.last_error or "").startswith("transient: ")
    assert pipeline.select_for_verification() == []
    pipeline.profile.verification.retry_errors_after = 0
    assert [s.uri for s in pipeline.select_for_verification()] == ["https://flaky.example.net/"]


def test_large_responses_are_truncated(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    huge = html_page("Huge", paragraphs(TEXT_EN, 4000))
    web.add("huge.example.net", "/robots.txt", text("User-agent: *\nAllow: /\n", "text/plain"))
    web.add("huge.example.net", "/", text(huge))
    pipeline = make_pipeline("default", ["http.max_bytes=200KB"], seeds=False)
    pipeline.add_sources(["https://huge.example.net/"])
    run(pipeline, stages=["verify"])
    source = pipeline.catalog.get_source("https://huge.example.net/")
    assert source is not None
    page = pipeline.store.latest(source.id, ["page"])["page"]
    assert page.data["truncated"] is True
    assert page.data["bytes"] <= 200_000


def test_unlisted_probes_are_created_on_demand(make_pipeline: Callable[..., Pipeline]) -> None:
    # A profile that lists no probes at all still collects the evidence its criteria need.
    pipeline = make_pipeline("default", ["verification.probes=[]"])
    assert pipeline.profile.verification.probes == []
    outcome = run(pipeline)
    rows = report_rows(pipeline, outcome.run.id)
    assert rows["open.example.org"]["criteria"]["license"]["status"] == "pass"
    assert rows["open.example.org"]["criteria"]["quality"]["status"] in ("pass", "warn")


def test_custom_plugin_module(make_pipeline: Callable[..., Pipeline], tmp_path: Path) -> None:
    module_dir = tmp_path / "plugins"
    module_dir.mkdir()
    (module_dir / "sd_custom_plugin.py").write_text(
        "from typing import ClassVar\n"
        "from source_discovery.verification.base import Criterion\n"
        "class HostLength(Criterion):\n"
        "    name: ClassVar[str] = 'host_length'\n"
        "    description: ClassVar[str] = 'Short host names score higher.'\n"
        "    def evaluate(self, ctx):\n"
        "        score = max(0.0, 1 - len(ctx.source.host) / 50)\n"
        "        return self.result('pass', score=score, message=f'{len(ctx.source.host)} characters')\n"
        "def register_plugins(registry):\n"
        "    registry.register(HostLength)\n"
    )
    pipeline = make_pipeline(
        "default",
        [
            "plugins.modules=[sd_custom_plugin]",
            f"plugins.paths=[{module_dir}]",
            "verification.criteria.host_length.plugin=host_length",
        ],
    )
    outcome = run(pipeline)
    rows = report_rows(pipeline, outcome.run.id)
    assert rows["open.example.org"]["criteria"]["host_length"]["status"] == "pass"


def test_a_faulty_probe_is_reported_and_isolated(
    make_pipeline: Callable[..., Pipeline], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    module_dir = tmp_path / "plugins"
    module_dir.mkdir()
    (module_dir / "sd_faulty_plugin.py").write_text(
        "from typing import ClassVar\n"
        "from source_discovery.verification.base import Criterion, Probe\n"
        "class Faulty(Probe):\n"
        "    name: ClassVar[str] = 'faulty'\n"
        "    provides: ClassVar[str] = 'faulty'\n"
        "    async def collect(self, ctx):\n"
        "        raise RuntimeError('boom')\n"
        "class NeedsFaulty(Criterion):\n"
        "    name: ClassVar[str] = 'needs_faulty'\n"
        "    description: ClassVar[str] = 'Uses the faulty probe.'\n"
        "    requires: ClassVar[tuple[str, ...]] = ('faulty',)\n"
        "    def evaluate(self, ctx):\n"
        "        return self.missing(ctx, 'faulty') or self.result('pass', score=1.0)\n"
        "def register_plugins(registry):\n"
        "    registry.register(Faulty)\n"
        "    registry.register(NeedsFaulty)\n"
    )
    pipeline = make_pipeline(
        "default",
        [
            "plugins.modules=[sd_faulty_plugin]",
            f"plugins.paths=[{module_dir}]",
            "verification.criteria.needs_faulty.plugin=needs_faulty",
        ],
    )
    with caplog.at_level(logging.WARNING, logger="source_discovery.verification.base"):
        outcome = run(pipeline)
    # The fault shows at the default log level, and only that criterion is affected.
    assert any(
        "probe faulty failed for https://open.example.org/: RuntimeError: boom" in r.message for r in caplog.records
    )
    rows = report_rows(pipeline, outcome.run.id)
    assert rows["open.example.org"]["criteria"]["needs_faulty"]["status"] != "pass"
    assert rows["open.example.org"]["criteria"]["license"]["status"] == "pass"


def test_probes_of_a_source_over_its_time_limit_are_stopped(
    make_pipeline: Callable[..., Pipeline], tmp_path: Path
) -> None:
    module_dir = tmp_path / "plugins"
    module_dir.mkdir()
    (module_dir / "sd_stuck_plugin.py").write_text(
        "import asyncio\n"
        "from typing import ClassVar\n"
        "from source_discovery.verification.base import Criterion, Probe\n"
        "EVENTS = []\n"
        "class Stuck(Probe):\n"
        "    name: ClassVar[str] = 'stuck'\n"
        "    provides: ClassVar[str] = 'stuck'\n"
        "    async def collect(self, ctx):\n"
        "        try:\n"
        "            await asyncio.sleep(30)\n"
        "        except asyncio.CancelledError:\n"
        "            EVENTS.append('cancelled')\n"
        "            raise\n"
        "class NeedsStuck(Criterion):\n"
        "    name: ClassVar[str] = 'needs_stuck'\n"
        "    description: ClassVar[str] = 'Uses the stuck probe.'\n"
        "    requires: ClassVar[tuple[str, ...]] = ('stuck',)\n"
        "    def evaluate(self, ctx):\n"
        "        return self.result('pass', score=1.0)\n"
        "def register_plugins(registry):\n"
        "    registry.register(Stuck)\n"
        "    registry.register(NeedsStuck)\n"
    )
    pipeline = make_pipeline(
        "default",
        [
            "plugins.modules=[sd_stuck_plugin]",
            f"plugins.paths=[{module_dir}]",
            "verification.criteria.needs_stuck.plugin=needs_stuck",
            "verification.source_timeout=1",
        ],
        seeds=False,
    )
    pipeline.add_sources(["https://open.example.org/"])
    import sd_stuck_plugin  # type: ignore[import-not-found]  # loaded with the profile's plugins

    async def scenario() -> tuple[Any, list[str]]:
        outcome = await pipeline.run(["verify"])
        return outcome, list(sd_stuck_plugin.EVENTS)  # before the event loop ends and cancels what is left

    started = time.monotonic()
    outcome, events = asyncio.run(scenario())
    assert time.monotonic() - started < 10
    assert outcome.stats["verify"]["errors"] == 1
    assert events == ["cancelled"]  # stopped with its source, not left running


@pytest.mark.parametrize("stage", ["nonsense"])
def test_unknown_stage(make_pipeline: Callable[..., Pipeline], stage: str) -> None:
    from source_discovery.core.errors import ConfigError

    with pytest.raises(ConfigError):
        run(make_pipeline("default"), stages=[stage])


def test_one_run_per_workspace(make_pipeline: Callable[..., Pipeline]) -> None:
    from source_discovery.core.errors import WorkspaceBusy
    from source_discovery.storage.lock import workspace_lock

    pipeline = make_pipeline(
        str(EXAMPLE_PROFILE), [f"discovery.discoverers.{n}.enabled=false" for n in EXTERNAL_DISCOVERERS]
    )
    with workspace_lock(pipeline.workspace), pytest.raises(WorkspaceBusy, match="another run"):
        asyncio.run(pipeline.run(stages=["classify"]))
    asyncio.run(pipeline.run(stages=["classify"]))  # released when the holder is done
    asyncio.run(pipeline.run(stages=["classify"]))  # and by every run
