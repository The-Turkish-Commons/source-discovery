"""End-to-end runs of the pipeline against the simulated web in ``tests/mockweb.py``."""

from __future__ import annotations

import asyncio
import dataclasses
import gzip
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from source_discovery.cli import Terminated
from source_discovery.core.errors import SourceDiscoveryError, StorageError
from source_discovery.core.models import EvidenceDraft, PriorityResult, RunInfo, utcnow
from source_discovery.evidence.base import make_evidence
from source_discovery.pipeline import Pipeline
from source_discovery.plugins.prioritizers.weighted import WeightedPrioritizer
from source_discovery.prioritization.base import Prioritizer
from source_discovery.reporting.base import ReportRow, ReportRows
from tests.conftest import EXAMPLE_PROFILE
from tests.mockweb import TEXT_EN, MockWeb, html_page, paragraphs, text

EXTERNAL_DISCOVERERS = [
    "hf_turkish",
    "hf_multilingual",
    "hf_turkish_tur",
    "hf_multilingual_tur",
    "zenodo_turkish",
    "zenodo_turkish_pub",
    "doaj_turkish",
    "archive_turkish",
    "wikidata_public_bodies",
    "commoncrawl_tr",
    "ibb_open_data",
    "corpus_search_tr",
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


def commons(make_pipeline: Callable[..., Pipeline], *overrides: str) -> Pipeline:
    """The Turkish Commons profile on the simulated web, which excludes some of its sources."""
    items = [f"discovery.discoverers.{name}.enabled=false" for name in EXTERNAL_DISCOVERERS]
    items += ["discovery.discoverers.seeds.params.files=[]", *overrides]
    return make_pipeline(str(EXAMPLE_PROFILE), items)


def test_report_rows_are_read_as_they_are_used(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    # A report held all its rows: a catalog of a few thousand sources took a gigabyte. Rows
    # are now read from the catalog a batch at a time, for each pass over them.
    pipeline = commons(make_pipeline)
    outcome = run(pipeline)
    engine = pipeline.reporting_engine()
    report = engine.build(outcome.run, profile="default", profile_digest="d")
    assert isinstance(report.rows, ReportRows)
    ids = [row.source.id for row in report.rows]
    assert len(ids) == len(report.rows) >= 3
    assert ids == pipeline.catalog.source_ids(status=["verified", "error"])

    # What the reporters count, and the label columns, come from the catalog without the rows.
    assert report.summary() == dataclasses.replace(report, counts=None).summary()
    assert report.summary()["excluded"] >= 1
    assert report.label_names() == dataclasses.replace(report, labels=None).label_names()

    reads: list[int] = []

    def load(chunk: list[str]) -> list[ReportRow]:
        reads.append(len(chunk))
        return engine.rows(chunk)

    rows = ReportRows(ids, load, batch=2)
    assert not reads  # nothing is read until it is used
    assert [row.source.id for row in rows] == ids
    assert reads == [2] * (len(ids) // 2) + [len(ids) % 2] * (len(ids) % 2)
    assert rows[1].source.id == ids[1]
    assert rows[-1].source.id == ids[-1]
    assert isinstance(rows[1:3], ReportRows)
    assert [row.source.id for row in rows[1:3]] == ids[1:3]
    with pytest.raises(IndexError):
        rows[len(ids)]
    pipeline.catalog.delete_source(ids[0])  # a source removed while the report is written
    assert [row.source.id for row in rows] == ids[1:]
    with pytest.raises(LookupError):
        rows[0]


def test_report_without_excluded_sources_or_rows(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    pipeline = commons(make_pipeline, "reporting.include_excluded=false")
    outcome = run(pipeline)
    engine = pipeline.reporting_engine()
    report = engine.build(outcome.run, profile="default", profile_digest="d")
    assert report.rows
    assert all(row.priority is None or not row.priority.excluded for row in report.rows)
    assert report.summary()["excluded"] == 0
    assert any(p.excluded for p in pipeline.catalog.priorities().values())

    empty = engine.build(outcome.run, profile="default", profile_digest="d", top=0)
    assert len(empty.rows) == 0
    assert empty.summary() == {"total": 0, "ranked": 0, "excluded": 0, "unscored": 0, "tiers": {}}
    out = pipeline.workspace / "empty"
    out.mkdir()
    for reporter in engine.reporters:
        reporter.write(empty, out)
    assert (out / "sources.csv").read_text().splitlines() == ["rank,score,tier,excluded,uri,title,kind,host,status"]
    assert json.loads((out / "report.json").read_text())["rows"] == []
    assert (out / "sources.jsonl").read_text() == ""


def test_ranks_are_those_of_the_prioritizer(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Results are saved as they are scored and ranked afterwards: the ranks must be those of
    # Prioritizer.rank. A prioritizer with a ranking of its own is given every result.
    pipeline = commons(make_pipeline)
    run(pipeline)
    saved = pipeline.catalog.priorities()
    assert any(p.excluded for p in saved.values())
    ranked = pipeline.prioritization_engine().prioritizer.rank(list(saved.values()))
    assert {p.source_id: p.rank for p in saved.values()} == {r.source_id: r.rank for r in ranked}

    def by_id(self: Prioritizer, results: list[PriorityResult]) -> list[PriorityResult]:
        ordered = sorted(results, key=lambda r: r.source_id, reverse=True)
        return [r.model_copy(update={"rank": n}) for n, r in enumerate(ordered, start=1)]

    monkeypatch.setattr(WeightedPrioritizer, "rank", by_id, raising=False)
    outcome = run(pipeline, stages=["prioritize"])
    assert outcome.run.status == "completed"
    saved = pipeline.catalog.priorities()
    assert [p.rank for _, p in sorted(saved.items(), reverse=True)] == list(range(1, len(saved) + 1))


class FailingStage:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    def run(self, sources: Any, run_id: str) -> Any:
        raise self.error


@pytest.mark.parametrize(
    ("error", "status", "message"),
    [
        (RuntimeError("boom"), "failed", "RuntimeError: boom"),
        (KeyboardInterrupt(), "interrupted", "KeyboardInterrupt"),
        (Terminated(), "interrupted", "Terminated"),  # what SIGTERM raises in the command-line tool
    ],
)
def test_a_run_that_does_not_end_seals_its_evidence(
    make_pipeline: Callable[..., Pipeline],
    web: MockWeb,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    status: str,
    message: str,
) -> None:
    # Only completed runs sealed their evidence: what a failed or stopped run stored was in no
    # run manifest.
    pipeline = make_pipeline("default")
    monkeypatch.setattr(pipeline, "classification_engine", lambda: FailingStage(error))
    with pytest.raises(type(error)):
        run(pipeline, stages=["discover", "verify", "classify"])
    [record] = pipeline.catalog.runs()
    assert (record.status, record.stats["error"]) == (status, message)
    assert record.finished_at is not None
    assert record.evidence_root is not None
    assert pipeline.store.run_root(record.id) == record.evidence_root
    integrity = pipeline.store.verify(record.id)
    assert integrity.ok, integrity.problems
    assert integrity.runs_checked == 1
    assert integrity.evidence_checked > 0


def test_a_run_cancelled_during_a_stage_stops_before_the_next(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # SIGTERM cancels the run, which stops at its next await: the stages after verification
    # do not await, and went on to the end.
    pipeline = make_pipeline("default")
    run(pipeline, stages=["discover", "verify"])

    class Cancelling:
        def run(self, sources: Any, run_id: str) -> dict[str, int]:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()  # what SIGTERM does while a stage runs
            return {"classified": 0}

    monkeypatch.setattr(pipeline, "classification_engine", lambda: Cancelling())
    with pytest.raises(asyncio.CancelledError):
        run(pipeline, stages=["classify", "prioritize", "report"])
    record = pipeline.catalog.runs()[0]
    assert record.status == "interrupted"
    assert "classify" in record.stats
    assert "prioritize" not in record.stats
    assert not (pipeline.workspace / "reports" / record.id).exists()


def test_a_killed_run_is_found_by_the_next_one(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    # A run killed outright (SIGKILL: out of memory, or not stopped in time) stayed "running"
    # for ever, and its evidence unsealed; failed runs did not seal theirs either. A stopped
    # run whose sealing failed (disk full) is sealed later too.
    pipeline = make_pipeline("default")
    run(pipeline, stages=["discover", "verify"])
    source = pipeline.catalog.sources()[0]
    killed = RunInfo(id="20260101T000000Z-killed", started_at=utcnow(), stages=["verify"])
    failed = RunInfo(id="20260101T000001Z-failed", started_at=utcnow(), stages=["verify"], status="failed")
    stopped = RunInfo(id="20260101T000002Z-stopped", started_at=utcnow(), stages=["verify"], status="interrupted")
    for earlier in (killed, failed, stopped):
        pipeline.catalog.save_run(earlier)
        draft = EvidenceDraft(kind="page", subject=source.uri, data={"status": 200, "run": earlier.id})
        pipeline.store.add(
            make_evidence(draft, source_id=source.id, probe="page", probe_version="1", run_id=earlier.id)
        )

    with caplog.at_level(logging.WARNING, logger="source_discovery.pipeline"):
        run(pipeline, stages=["classify"])

    runs = {r.id: r for r in pipeline.catalog.runs()}
    assert runs[killed.id].status == "interrupted"
    assert runs[killed.id].stats["error"] == "the run did not record its end"
    assert runs[failed.id].status == "failed"
    assert runs[stopped.id].status == "interrupted"
    assert "error" not in runs[stopped.id].stats
    for earlier in (killed, failed, stopped):
        root = runs[earlier.id].evidence_root
        assert root is not None
        assert pipeline.store.run_root(earlier.id) == root
    assert f"run {killed.id} did not record its end" in caplog.text
    assert f"run {stopped.id} did not record its end" not in caplog.text
    integrity = pipeline.store.verify()
    assert integrity.ok, integrity.problems
    # Done once: the next run finds nothing to close.
    assert pipeline.catalog.unfinished_runs() == []


def test_old_artifacts_are_pruned_after_a_run(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    # Raw artifacts were kept for ever: about 290 KB for each source verified, 21 GB a year at
    # 200 sources a day (and the discovery responses).
    pipeline = make_pipeline("default")
    run(pipeline, stages=["discover", "verify"])
    source = pipeline.catalog.get_source("https://open.example.org/")
    assert source is not None
    first = pipeline.store.latest(source.id)
    page, robots = first["page"].artifacts[0].sha256, first["robots"].artifacts[0].sha256
    others = {
        a.sha256
        for s in pipeline.catalog.sources()
        if s.id != source.id
        for e in pipeline.store.latest(s.id).values()
        for a in e.artifacts
    }
    # A hundred days later the page has changed, robots.txt has not.
    old = "2020-01-01T00:00:00Z"
    pipeline.store.db.execute("UPDATE artifacts SET created_at = ?, seen_at = ?", (old, old))
    web.add("open.example.org", "/", text(html_page("Open Library", paragraphs(TEXT_EN, label="Changed"))))

    outcome = run(pipeline, stages=["verify"], source_refs=[source.id])

    assert outcome.stats["prune"]["artifacts"] >= 1
    assert not pipeline.store.has_artifact(page)
    assert pipeline.store.has_artifact(robots)  # stored again
    assert others
    assert all(pipeline.store.has_artifact(sha) for sha in others)  # their latest evidence cites them
    integrity = pipeline.store.verify()
    assert integrity.ok, integrity.problems
    assert integrity.artifacts_pruned >= 1
    with pytest.raises(StorageError, match="pruned"):
        pipeline.store.get_artifact(page)
    # Kept for ever: nothing is pruned.
    keep = make_pipeline("default", ["evidence.keep_artifacts_for=0"], workspace=pipeline.workspace)
    assert "prune" not in run(keep, stages=["verify"], source_refs=[source.id]).stats


def test_older_reports_are_compressed(make_pipeline: Callable[..., Pipeline], web: MockWeb, tmp_path: Path) -> None:
    # Each run's JSON reports hold every reported source (about 50 KB each), for every run kept.
    pipeline = make_pipeline("default")
    first = run(pipeline)
    second = run(pipeline, stages=["report"])
    reports = pipeline.workspace / "reports"
    older, newest = reports / first.run.id, reports / second.run.id
    assert sorted(p.name for p in older.iterdir()) == [
        "report.html",
        "report.json.gz",
        "report.md",
        "sources.csv",
        "sources.jsonl.gz",
    ]
    assert json.loads(gzip.decompress((older / "report.json.gz").read_bytes()))["run"]["id"] == first.run.id
    assert len(gzip.decompress((older / "sources.jsonl.gz").read_bytes()).splitlines()) == 3
    assert {p.suffix for p in newest.iterdir()} == {".html", ".json", ".md", ".csv", ".jsonl"}
    latest = reports / "latest" / "report.json"
    assert latest.read_bytes() == (newest / "report.json").read_bytes()
    assert latest.stat().st_ino == (newest / "report.json").stat().st_ino  # linked: no second copy

    # A directory that is not named after its run may be written again in place: copied.
    plain = make_pipeline(
        "default",
        overrides=["reporting.compress_older=false", "reporting.output_dir=out/{date}"],
        workspace=tmp_path / "plain",
    )
    run(plain)
    run(plain, stages=["report"])
    (written,) = [p for p in (plain.workspace / "out").iterdir() if p.name != "latest"]
    copy = plain.workspace / "out" / "latest" / "report.json"
    assert copy.read_bytes() == (written / "report.json").read_bytes()
    assert copy.stat().st_ino != (written / "report.json").stat().st_ino
    assert not list((plain.workspace / "out").rglob("*.gz"))


def test_a_source_found_again_keeps_its_first_and_latest_discovery(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    # Each discovery added a row for every source it found again: a year of daily runs listed
    # 365 discoveries per source and discoverer in every report.
    pipeline = make_pipeline("default")
    runs = [run(pipeline, stages=["discover"]).run.id for _ in range(4)]
    for source in pipeline.catalog.sources():
        found = pipeline.catalog.discoveries(source.id)
        assert [p.run_id for p in found] == [runs[0], runs[-1]]
        assert {p.discoverer for p in found} == {"seeds"}


def test_sources_listed_in_an_exclusion_file_are_left_out(
    make_pipeline: Callable[..., Pipeline], tmp_path: Path
) -> None:
    listed = tmp_path / "taken.txt"
    listed.write_text("# taken in an earlier release\nhttps://closed.example.com\n\n", encoding="utf-8")
    pipeline = make_pipeline("default", [f"discovery.exclude_uri_files=[{listed}]"])
    run(pipeline, stages=["discover"])
    hosts = {source.host for source in pipeline.catalog.sources()}
    assert "closed.example.com" not in hosts
    assert {"open.example.org", "arsiv.example.tr"} <= hosts


def test_a_missing_exclusion_file_is_an_error(make_pipeline: Callable[..., Pipeline], tmp_path: Path) -> None:
    pipeline = make_pipeline("default", [f"discovery.exclude_uri_files=[{tmp_path / 'none.txt'}]"])
    with pytest.raises(SourceDiscoveryError, match="exclude_uri_files"):
        run(pipeline, stages=["discover"])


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
