from __future__ import annotations

import contextlib
import errno
import functools
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from source_discovery import __version__, cli
from source_discovery.core.models import RunInfo
from source_discovery.pipeline import Pipeline
from source_discovery.storage.catalog import Catalog
from tests.mockweb import TEXT_EN, MockWeb, html_page, no_sleep, paragraphs, public_resolver, text


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, web: MockWeb, tmp_path: Path) -> CliRunner:
    monkeypatch.setattr(
        cli,
        "Pipeline",
        functools.partial(Pipeline, transport=web.transport(), resolver=public_resolver, sleep=no_sleep),
    )
    monkeypatch.chdir(tmp_path)
    return CliRunner()


BASE = ["-w", "ws", "--set", "http.per_host_delay=0", "--set", "http.retries=0"]


def invoke(runner: CliRunner, *args: str, code: int = 0):  # type: ignore[no-untyped-def]
    outcome = runner.invoke(cli.main, [*BASE, *args], catch_exceptions=False)
    assert outcome.exit_code == code, outcome.output
    return outcome


def test_version_and_help(runner: CliRunner) -> None:
    assert __version__ in invoke(runner, "--version").output
    assert __version__ in invoke(runner, "version").output
    help_text = invoke(runner, "--help").output
    for command in ("run", "evaluate", "sources", "evidence", "plugins", "config", "init", "rules"):
        assert command in help_text


def test_evaluate_and_inspect(runner: CliRunner) -> None:
    output = invoke(runner, "evaluate", "https://open.example.org/").output
    assert "https://open.example.org/" in output
    assert "license" in output

    data = json.loads(invoke(runner, "evaluate", "--json", "https://closed.example.com/").output)
    criteria = data["results"][0]["criteria"]
    assert criteria["license"]["status"] == "fail"

    listing = invoke(runner, "sources", "list").output
    assert "open.example.org" in listing
    assert "closed.example.com" in listing
    shown = invoke(runner, "sources", "show", "https://open.example.org/").output
    assert "CC-BY-4.0" in shown
    evidence = invoke(runner, "evidence", "show", "https://open.example.org/", "--kind", "license").output
    assert "CC-BY-4.0" in evidence
    verify = json.loads(invoke(runner, "evidence", "verify", "--json").output)
    assert verify["ok"] is True
    runs = invoke(runner, "runs", "list").output
    assert "completed" in runs


def test_full_run_with_reports_and_exports(runner: CliRunner, tmp_path: Path) -> None:
    invoke(
        runner,
        "--set",
        "discovery.discoverers.seeds.params.urls=[https://open.example.org/, https://arsiv.example.tr/]",
        "run",
    )
    latest = tmp_path / "ws" / "reports" / "latest"
    assert (latest / "report.html").exists()
    assert (latest / "report.md").read_text().startswith("#")
    invoke(runner, "evidence", "export", "--format", "jsonl", "-o", "out/evidence.jsonl")
    assert (tmp_path / "out" / "evidence.jsonl").stat().st_size > 0
    invoke(runner, "evidence", "export", "--format", "bagit", "-o", "out/bag")
    assert (tmp_path / "out" / "bag" / "manifest-sha256.txt").exists()
    invoke(runner, "evidence", "export", "--format", "warc", "-o", "out/evidence.warc.gz")
    assert (tmp_path / "out" / "evidence.warc.gz").stat().st_size > 0
    report = json.loads(invoke(runner, "report", "--json").output)
    assert report


def test_clean_deletes_only_what_reports_made(runner: CliRunner, tmp_path: Path) -> None:
    reports = tmp_path / "ws" / "reports"
    assert "no report directories" in invoke(runner, "clean", "--reports", "--yes").output
    invoke(runner, "report")
    invoke(runner, "report")
    kept = reports / "2025 by hand"
    kept.mkdir()
    (kept / "notes.txt").write_text("mine", encoding="utf-8")
    refused = runner.invoke(cli.main, [*BASE, "clean", "--reports"], input="n\n")
    assert refused.exit_code == 1
    assert "delete 3 report directories" in refused.output
    assert "deleted 3 report directories" in invoke(runner, "clean", "--reports", "--yes").output
    assert [p.name for p in reports.iterdir()] == ["2025 by hand"]
    (kept / "notes.txt").unlink()
    kept.rmdir()
    elsewhere = ["--set", "reporting.output_dir=published/{run_id}"]
    invoke(runner, *elsewhere, "report")
    assert "deleted 2 report directories" in invoke(runner, *elsewhere, "clean", "--reports", "--yes").output
    assert not (tmp_path / "ws" / "published").exists()


def test_reports_asked_for_are_written_with_reporting_off(runner: CliRunner, tmp_path: Path) -> None:
    off = [
        "--set",
        "reporting.enabled=false",
        "--set",
        "discovery.discoverers.seeds.params.urls=[https://open.example.org/]",
    ]
    reports = tmp_path / "ws" / "reports"
    invoke(runner, *off, "run")
    invoke(runner, *off, "rescore")
    assert not reports.exists()
    assert "report:" in invoke(runner, *off, "report").output
    assert (reports / "latest" / "report.html").exists()
    written = {p.name for p in reports.iterdir()}
    assert "report:" in invoke(runner, *off, "evaluate", "--report", "https://open.example.org/").output
    assert len({p.name for p in reports.iterdir()} - written) == 1


def test_evidence_prune(runner: CliRunner, web: MockWeb, tmp_path: Path) -> None:
    def change_page(label: str) -> None:
        web.add("open.example.org", "/", text(html_page("Open Library", paragraphs(TEXT_EN, label=label))))

    invoke(runner, "evaluate", "https://open.example.org/")
    change_page("Changed")
    invoke(runner, "evaluate", "https://open.example.org/")  # the first page is no longer cited
    output = invoke(runner, "evidence", "prune", "--older-than", "0s", "--yes").output
    assert re.fullmatch(r"pruned [1-9]\d* artifact\(s\), \d+\.\d MB freed\n", output), output
    # A hundred days later the page has changed again: the run deletes the one it replaced.
    with contextlib.closing(sqlite3.connect(tmp_path / "ws" / "evidence" / "evidence.sqlite")) as db, db:
        db.execute("UPDATE artifacts SET created_at = ?, seen_at = ?", ("2020-01-01T00:00:00Z",) * 2)
    change_page("Changed again")
    output = invoke(runner, "run", "--stages", "verify", "--source", "https://open.example.org/").output
    assert re.search(r"prune: +[1-9]\d* old artifact\(s\) deleted, \d+\.\d MB freed", output), output
    verify = invoke(runner, "evidence", "verify").output
    pruned = re.search(r"artifacts: \d+ \(and (\d+) pruned\)", verify)
    assert pruned, verify
    assert int(pruned.group(1)) >= 2  # the two pages replaced
    assert verify.endswith("OK\n")
    again = json.loads(invoke(runner, "evidence", "prune", "--older-than", "0s", "--yes", "--json").output)
    assert again == {"artifacts": 0, "bytes": 0}
    # Kept for ever unless a limit is given; a limit that is not a duration.
    refused = invoke(runner, "--set", "evidence.keep_artifacts_for=0", "evidence", "prune", "--yes", code=2)
    assert "give --older-than" in refused.output
    assert "invalid duration" in invoke(runner, "evidence", "prune", "--older-than", "soon", code=2).output


def test_a_terminated_run_is_recorded(tmp_path: Path) -> None:
    # systemd stops a run with SIGTERM (when the service is stopped, or out of time): Python
    # ended the process at once, and the run stayed "running", its evidence unsealed, the
    # browser and the connections open.
    script = tmp_path / "slow.py"
    script.write_text(
        textwrap.dedent(
            """
            import asyncio, sys
            from pathlib import Path
            from source_discovery import cli, pipeline

            class Renderer:
                # Like Playwright: closing waits for an answer that a task of its own reads.
                def __init__(self):
                    self.requests = asyncio.Queue()
                    self.reader = asyncio.ensure_future(self.serve())

                async def serve(self):
                    while True:
                        (await self.requests.get()).set_result("closed")

                async def close(self):
                    answer = asyncio.get_running_loop().create_future()
                    await self.requests.put(answer)
                    Path(sys.argv[2]).write_text(await answer)
                    self.reader.cancel()

            class Slow:
                async def run(self, *args, **kwargs):
                    print("started", flush=True)
                    await asyncio.sleep(60)

            pipeline.Pipeline.renderer = lambda self, fetcher: Renderer()
            pipeline.Pipeline.verification_engine = lambda self, *args, **kwargs: Slow()
            cli.main(["-w", sys.argv[1], "run", "--stages", "verify"])
            """
        )
    )
    workspace, closed = tmp_path / "ws", tmp_path / "closed"
    env = {k: v for k, v in os.environ.items() if not k.startswith("SD_")}
    process = subprocess.Popen(
        [sys.executable, str(script), str(workspace), str(closed)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == "started\n"
        process.send_signal(signal.SIGTERM)
        _, errors = process.communicate(timeout=60)  # closing the browser waited for ever
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == -signal.SIGTERM, errors  # ended by the signal, as systemd expects
    assert errors.rstrip().endswith("terminated")  # after the run was recorded
    assert closed.read_text() == "closed"
    with Pipeline(cli.load_profile("default"), workspace=workspace) as pipeline:
        [record] = pipeline.catalog.runs()
        assert record.status == "interrupted"
        assert record.stats["error"] == "CancelledError"
        assert record.finished_at is not None
        assert pipeline.store.run_root(record.id) is not None  # sealed, with no evidence


def test_a_full_disk_is_an_error_not_a_traceback(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    # A run on a full disk ended with the traceback of a database write (or of a file write).
    invoke(runner, "sources", "add", "https://example.org/a")
    failures = [
        sqlite3.OperationalError("database or disk is full"),
        OSError(errno.ENOSPC, "No space left on device", "reports/x"),
    ]

    def save_run(self: Catalog, run: RunInfo) -> None:
        raise failures[0]

    monkeypatch.setattr(Catalog, "save_run", save_run)
    output = invoke(runner, "run", "--stages", "classify", code=1).output
    assert output.strip().splitlines()[-1] == "error: workspace database: database or disk is full"
    failures.pop(0)
    output = invoke(runner, "run", "--stages", "classify", code=1).output
    assert output.strip().splitlines()[-1] == "error: [Errno 28] No space left on device: 'reports/x'"
    # Output piped to a program that stopped reading (| head): Click ends quietly.
    failures[0] = OSError(errno.EPIPE, "Broken pipe")
    assert "error" not in invoke(runner, "run", "--stages", "classify", code=1).output


def test_sigterm_handler_is_restored_after_a_command(runner: CliRunner) -> None:
    before = signal.getsignal(signal.SIGTERM)
    invoke(runner, "version")
    assert signal.getsignal(signal.SIGTERM) is before


def test_rescore_command(runner: CliRunner, web: MockWeb) -> None:
    invoke(runner, "evaluate", "https://closed.example.com/")
    count = len(web.requests)
    output = invoke(runner, "--set", "verification.criteria.ai_optout.params.on_optout=fail", "rescore").output
    assert "re-judged" in output
    assert len(web.requests) == count


def test_sources_add_remove(runner: CliRunner) -> None:
    assert "added" in invoke(runner, "sources", "add", "https://example.org/a").output
    assert "exists" in invoke(runner, "sources", "add", "https://example.org/a").output
    invoke(runner, "sources", "remove", "https://example.org/a")
    assert "example.org" not in invoke(runner, "sources", "list").output
    # Not a web address: a usage error, not a traceback, and nothing added.
    refused = invoke(runner, "sources", "add", "mailto:someone@example.org", code=2)
    assert "not a web address: unsupported URL scheme 'mailto'" in refused.output
    assert "unsupported URL scheme" in invoke(runner, "evaluate", "ftp://example.org/x", code=2).output
    assert "example.org" not in invoke(runner, "sources", "list").output


def test_run_arguments_are_checked_before_the_run(runner: CliRunner) -> None:
    refused = invoke(runner, "run", "--stages", "verify", "--source", "https://nowhere.example/", code=2)
    assert "unknown source 'https://nowhere.example/'" in refused.output
    refused = invoke(runner, "run", "--discoverer", "no_such_discoverer", code=2)
    assert "unknown discoverer(s) 'no_such_discoverer'; the profile has: seeds" in refused.output
    refused = invoke(
        runner, "--set", "discovery.discoverers.seeds.enabled=false", "run", "--discoverer", "seeds", code=2
    )
    assert "disabled in the profile" in refused.output
    assert json.loads(invoke(runner, "runs", "list", "--json").output) == []  # nothing was recorded


def test_plugins_and_config(runner: CliRunner) -> None:
    listing = invoke(runner, "plugins", "list").output
    for name in ("commoncrawl", "ai_optout", "weighted", "html", "local"):
        assert name in listing
    description = invoke(runner, "plugins", "describe", "ai_optout").output
    assert "signals" in description
    assert "valid" in invoke(runner, "config", "validate").output
    shown = invoke(runner, "--profile", "ai-training", "config", "show", "--format", "json").output
    assert json.loads(shown)["profile"]["name"] == "ai-training"
    schema = json.loads(invoke(runner, "config", "schema").output)
    assert "properties" in schema
    assert "default" in invoke(runner, "profiles", "list").output


def test_rules_test(runner: CliRunner) -> None:
    assert "true" in invoke(runner, "rules", "test", "host_in('a.gov.tr', ['gov.tr']) and 2 > 1").output.lower()
    assert "unknown" in invoke(runner, "rules", "test", "evidence.license.found").output.lower()
    invoke(runner, "rules", "test", "__import__('os')", code=2)


def test_init_creates_a_valid_profile(runner: CliRunner, tmp_path: Path) -> None:
    invoke(runner, "init", "myproject", "--extends", "open-data", "--name", "demo")
    profile = tmp_path / "myproject" / "profile.yaml"
    assert profile.exists()
    assert (tmp_path / "myproject" / "seeds.txt").exists()
    assert "valid" in invoke(runner, "--profile", str(profile), "config", "validate").output


@pytest.mark.parametrize("base", ["default", "open-data", "ai-training"])
def test_a_started_profile_sets_its_languages_in_one_place(runner: CliRunner, tmp_path: Path, base: str) -> None:
    invoke(runner, "init", base, "--extends", base, "--name", "demo")
    profile = tmp_path / base / "profile.yaml"
    text = profile.read_text(encoding="utf-8").replace("languages: [en]", "languages: [tr]")
    assert text.count("languages: [tr]") == 1
    profile.write_text(text, encoding="utf-8")
    shown = yaml.safe_load(invoke(runner, "--profile", str(profile), "config", "show").output)
    assert shown["vars"]["languages"] == ["tr"]
    (language,) = [c for c in shown["verification"]["criteria"] if c["id"] == "language"]
    assert (language.get("params") or {}).get("languages") is None  # so it wants vars.languages
    assert language["enabled"] is (base == "ai-training")


def test_config_validate_does_not_create_the_workspace(runner: CliRunner, tmp_path: Path) -> None:
    assert "valid" in invoke(runner, "config", "validate").output
    assert not (tmp_path / "ws").exists()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root can write anywhere")
def test_config_validate_reports_an_unwritable_workspace(runner: CliRunner, tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    outcome = runner.invoke(cli.main, ["-w", str(locked / "ws"), "config", "validate"])
    assert outcome.exit_code == 2
    assert "not writable" in outcome.output


def test_configuration_errors_exit_with_code_2(runner: CliRunner) -> None:
    outcome = runner.invoke(cli.main, [*BASE, "--profile", "missing-profile", "config", "validate"])
    assert outcome.exit_code == 2
    assert "missing-profile" in outcome.output
    outcome = runner.invoke(cli.main, [*BASE, "--set", "http.timeout=fast", "config", "validate"])
    assert outcome.exit_code == 2


def test_unknown_source(runner: CliRunner) -> None:
    outcome = runner.invoke(cli.main, [*BASE, "sources", "show", "nope"])
    assert outcome.exit_code != 0
