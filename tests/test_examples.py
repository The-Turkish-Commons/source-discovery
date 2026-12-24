"""The example plugin package works with the engine without being installed."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

from source_discovery.pipeline import Pipeline

PLUGIN_SRC = Path(__file__).resolve().parent.parent / "examples" / "plugins" / "sd-readability" / "src"


def test_readability_plugins_in_a_pipeline(make_pipeline: Callable[..., Pipeline]) -> None:
    pipeline = make_pipeline(
        "default",
        [
            f"plugins.paths=[{PLUGIN_SRC}]",
            "plugins.modules=[sd_readability]",
            "verification.criteria.readability.plugin=readability",
            "verification.criteria.readability.params.fail_score=10",
            "reporting.reporters.urls.plugin=url_list",
        ],
    )
    assert pipeline.validate() == []
    outcome = asyncio.run(pipeline.run())
    report_dir = pipeline.workspace / "reports" / outcome.run.id
    rows = {row["source"]["host"]: row for row in json.loads((report_dir / "report.json").read_text())["rows"]}

    english = rows["open.example.org"]["criteria"]["readability"]
    turkish = rows["arsiv.example.tr"]["criteria"]["readability"]
    assert english["details"]["formula"] == "flesch"
    assert turkish["details"]["formula"] == "atesman"
    assert english["status"] in ("pass", "warn")
    assert turkish["status"] in ("pass", "warn")
    assert english["evidence"]  # cites the readability evidence

    urls = (report_dir / "urls.txt").read_text().splitlines()
    ranked = sorted((r for r in rows.values() if not r["priority"]["excluded"]), key=lambda r: r["priority"]["rank"])
    assert urls == [r["source"]["uri"] for r in ranked]

    # thresholds are re-applied from stored evidence
    stricter = make_pipeline(
        "default",
        [
            f"plugins.paths=[{PLUGIN_SRC}]",
            "plugins.modules=[sd_readability]",
            "verification.criteria.readability.plugin=readability",
            "verification.criteria.readability.params.fail_score=100",
            "verification.criteria.readability.params.pass_score=100",
        ],
        workspace=pipeline.workspace,
    )
    rescored = asyncio.run(stricter.run(["rescore", "classify", "prioritize", "report"]))
    report = json.loads((stricter.workspace / "reports" / rescored.run.id / "report.json").read_text())
    statuses = {row["source"]["host"]: row["criteria"]["readability"]["status"] for row in report["rows"]}
    assert statuses["open.example.org"] == "fail"
