"""scripts/collect_qualified.py: collecting sources that meet every condition of a profile.

The collector runs against a simulated web: its engine here calls the pipeline in this process
instead of the ``source-discovery`` command line, which is checked on its own (offline).
"""

from __future__ import annotations

import asyncio
import csv
import importlib.util
import json
import os
import signal
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import yaml

from source_discovery.config.loader import load_profile
from source_discovery.core.errors import ConfigError
from source_discovery.pipeline import Pipeline
from source_discovery.storage.catalog import Catalog
from source_discovery.verification.engine import VerificationEngine
from tests.mockweb import TEXT_EN, TEXT_TR, MockWeb, closed_site, html_page, open_site, paragraphs, text, turkish_site

ROOT = Path(__file__).resolve().parent.parent
COMMONS = ROOT / "examples" / "profiles" / "turkish-commons"
GATES = ["availability", "robots", "ai_optout", "license", "usage_rights", "language"]
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="signals, sessions and flock are POSIX")


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("collect_qualified", ROOT / "scripts" / "collect_qualified.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["collect_qualified"] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


cq = load_script()

# Wave A: two sources that meet every condition, two that are kept apart for review (a warning
# on the language, an undecided licence) and three that fail a condition. Wave B: two more.
PASSING_A = ["arsiv.example.tr", "ikinci.example.tr"]
REVIEW = ["yarisi.example.tr", "belirsiz.example.tr"]
FAILING = ["open.example.org", "closed.example.com", "kapali.example.tr"]
PASSING_B = ["ucuncu.example.tr", "dorduncu.example.tr"]
LICENCE = (
    'Bu eser <a rel="license" href="https://creativecommons.org/licenses/by-sa/4.0/deed.tr">'
    "Creative Commons Atıf-AynıLisanslaPaylaş 4.0 Uluslararası Lisansı</a> ile lisanslanmıştır."
)
PAGES = ("/", "/about", "/articles/one", "/articles/two")
OPEN_ROBOTS = "User-agent: *\nDisallow: /yonetim/\n"


def turkish_closed_site(web: MockWeb, host: str) -> None:
    """Turkish text, but robots.txt turns AI crawlers away and the rights are reserved."""
    footer = "© 2026 Kapalı Yayın A.Ş. Tüm hakları saklıdır."
    robots = "User-agent: GPTBot\nDisallow: /\n\nUser-agent: CCBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
    web.add(host, "/robots.txt", text(robots, "text/plain"))
    for path in PAGES:
        web.add(host, path, text(html_page("Kapalı", paragraphs(TEXT_TR, 12, path), lang="tr", footer=footer)))


def half_english_site(web: MockWeb, host: str) -> None:
    """An open licence, but only half of the sampled pages are Turkish: a warning on the language."""
    web.add(host, "/robots.txt", text(OPEN_ROBOTS, "text/plain"))
    for path, language in zip(PAGES, "TTEE", strict=True):
        body = paragraphs(TEXT_TR if language == "T" else TEXT_EN, 12, path)
        web.add(host, path, text(html_page("Karma", body, lang="tr" if language == "T" else "en", footer=LICENCE)))


def unlicensed_site(web: MockWeb, host: str) -> None:
    """Turkish text and nothing said about the licence or the terms: undecided."""
    web.add(host, "/robots.txt", text(OPEN_ROBOTS, "text/plain"))
    for path in PAGES:
        web.add(host, path, text(html_page("Belirsiz", paragraphs(TEXT_TR, 12, path), lang="tr")))


@pytest.fixture
def web() -> MockWeb:
    web = MockWeb()
    for host in (*PASSING_A, *PASSING_B):
        turkish_site(web, host)
    open_site(web)
    closed_site(web)
    turkish_closed_site(web, "kapali.example.tr")
    half_english_site(web, "yarisi.example.tr")
    unlicensed_site(web, "belirsiz.example.tr")
    return web


def flaky_network(web: MockWeb) -> dict[str, bool]:
    """Every request fails, as on a machine whose network is down, while ``state["down"]``.

    Call it before the pipeline is made: the pipeline's transport takes the handler then.
    """
    state = {"down": True}
    serve = web.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if state["down"]:
            raise httpx.ConnectError("network is unreachable", request=request)
        return serve(request)

    web.handler = handler  # type: ignore[method-assign]
    return state


def urls(hosts: Sequence[str]) -> list[str]:
    return [f"https://{host}/" for host in hosts]


def write_profile(directory: Path, wave_a: Sequence[str], wave_b: Sequence[str]) -> Path:
    """The bulk profile of The Turkish Commons with two waves of fixed URLs instead of the platforms."""
    switched_off = [
        "seeds",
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
        "dergipark_oai",
        "corpus_search_tr",
        "corpus_scan_tr",
        "outlinks",
    ]
    profile = {
        "extends": str(COMMONS / "ttc-1000.yaml"),
        "profile": {"name": "collect-test"},
        # relative to the profile's directory, which is not the example's here
        "data": {"licenses": [str(COMMONS / "licenses.yaml")]},
        "vars": {"collect_waves": [["wave_a"], ["wave_b"]]},
        "discovery": {
            "discoverers": [
                *({"id": name, "enabled": False} for name in switched_off),
                {"id": "wave_a", "plugin": "seeds", "params": {"urls": list(wave_a)}},
                {"id": "wave_b", "plugin": "seeds", "params": {"urls": list(wave_b)}},
            ]
        },
    }
    path = directory / "collect-test.yaml"
    path.write_text(yaml.safe_dump(profile, allow_unicode=True), encoding="utf-8")
    return path


class InProcessEngine:
    """The collector's engine on a pipeline in this process (the command line does the same)."""

    def __init__(self, pipeline: Pipeline) -> None:
        self.pipeline = pipeline
        self.discovered: list[tuple[str, ...]] = []
        self.verified: list[int] = []
        self.reported: list[int] = []
        self.rescored = 0

    def discover(self, wave: Sequence[str]) -> Any:
        self.discovered.append(tuple(wave))
        return self.execute(["discover"], discoverers=list(wave))

    def verify(self, limit: int) -> Any:
        self.verified.append(limit)
        return self.execute(["verify", "classify", "prioritize"], limit=limit)

    def report(self, top: int) -> Any:
        self.reported.append(top)
        return self.execute(["report"], top=top, force_report=True)

    def rescore(self) -> Any:
        self.rescored += 1
        return self.execute(["rescore", "classify", "prioritize"])

    def execute(self, stages: list[str], **options: Any) -> Any:
        result = asyncio.run(self.pipeline.run(stages, **options))
        return cq.Outcome(0, result.run.model_dump(mode="json"))


class Scripted(InProcessEngine):
    """Answers the first discoveries as told, then does the work."""

    def __init__(self, pipeline: Pipeline, discover: Sequence[Any]) -> None:
        super().__init__(pipeline)
        self.queued = list(discover)

    def discover(self, wave: Sequence[str]) -> Any:
        if self.queued:
            self.discovered.append(tuple(wave))
            return self.queued.pop(0)
        return super().discover(wave)


@dataclass
class Rig:
    tmp_path: Path
    profile: Path
    pipeline: Pipeline
    engine: InProcessEngine
    lines: list[str] = field(default_factory=list)
    sleeps: list[float] = field(default_factory=list)

    @property
    def out(self) -> Path:
        return self.tmp_path / "out"

    def argv(self, *options: str) -> list[str]:
        # whatever the free space of the machine that runs the tests
        base = ["-p", str(self.profile), "-w", str(self.pipeline.workspace), "--out", str(self.out)]
        return [*base, "--min-free-gb", "0", *options]

    def settings(self, *options: str) -> Any:
        return cq.build_settings(cq.parse_args(self.argv(*options)))

    def collector(self, *options: str, engine: Any = None, **kwargs: Any) -> Any:
        kwargs.setdefault("sleep", self.sleeps.append)
        return cq.Collector(engine or self.engine, self.settings(*options), log=self.lines.append, **kwargs)

    def catalog(self) -> Catalog:
        return Catalog(self.pipeline.workspace / "catalog.sqlite")

    def hosts(self, name: str) -> list[str]:
        return [row["host"] for row in read_csv(self.out / name)]

    def logged(self, text: str) -> bool:
        return any(text in line for line in self.lines)


@pytest.fixture
def rig(tmp_path: Path, make_pipeline: Callable[..., Pipeline]) -> Callable[..., Rig]:
    def build(extra_a: Sequence[str] = ()) -> Rig:
        profile = write_profile(tmp_path, urls([*PASSING_A, *FAILING, *REVIEW, *extra_a]), urls(PASSING_B))
        pipeline = make_pipeline(str(profile), seeds=False, workspace=tmp_path / "ws")
        return Rig(tmp_path, profile, pipeline, InProcessEngine(pipeline))

    return build


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# -- which sources count -----------------------------------------------------------------------------
def test_only_sources_meeting_every_condition_count(rig: Callable[..., Rig]) -> None:
    r = rig()
    code = r.collector("--target", "10").run()

    assert code == cq.EXIT_SHORT  # both waves done, fewer than wanted
    assert r.engine.discovered == [("wave_a",), ("wave_b",)]
    assert sorted(r.hosts("qualified.csv")) == sorted([*PASSING_A, *PASSING_B])
    # No condition failed, but one is a warning or undecided: kept apart, not counted.
    assert sorted(r.hosts("review.csv")) == sorted(REVIEW)
    # What fails a condition is in no list.
    listed = {*r.hosts("qualified.csv"), *r.hosts("review.csv")}
    assert not listed & set(FAILING)
    assert not (r.out / "qualified-extra.csv").exists()
    status = {row["host"]: row for row in read_csv(r.out / "review.csv")}
    assert status["yarisi.example.tr"]["language.status"] == "warn"
    assert status["belirsiz.example.tr"]["license.status"] == "unknown"
    # Each says why it is only a candidate, in the words of the gates it does not pass.
    assert status["belirsiz.example.tr"]["review_reasons"].startswith("license: no licence statement found")
    assert status["yarisi.example.tr"]["review_reasons"].startswith("language: ")
    assert {row["review_reasons"] for row in read_csv(r.out / "qualified.csv")} == {""}
    # A prioritiser that keeps such sources and only lowers their score would list them as found.
    catalog = r.pipeline.catalog
    kept = {catalog.get_source(p.source_id).host for p in catalog.best_priorities()}
    assert set(REVIEW) <= kept
    qualified, review = cq.split_standing(catalog.priorities().values(), GATES)  # excluded ones too
    assert {catalog.get_source(p.source_id).host for p in [*qualified, *review]}.isdisjoint(FAILING)
    summary = (r.out / "summary.md").read_text(encoding="utf-8")
    assert "Hedefe ulaşılamadı: 4 kaynak" in summary
    assert "hedef 10" in summary


def test_stops_as_soon_as_the_target_is_met(rig: Callable[..., Rig]) -> None:
    r = rig()
    code = r.collector("--target", "2", "--report").run()

    assert code == cq.EXIT_OK
    assert r.engine.discovered == [("wave_a",)]  # the second wave is not even discovered
    assert r.engine.reported == [2]
    with r.catalog() as catalog:
        hosts = {s.host for s in catalog.sources()}
    assert hosts.isdisjoint(PASSING_B)
    assert sorted(r.hosts("qualified.csv")) == sorted(PASSING_A)
    assert "Hedefe ulaşıldı: 2 kaynak" in (r.out / "summary.md").read_text(encoding="utf-8")
    assert r.logged("HEDEFE ULAŞILDI")


def test_goes_on_with_the_next_wave_and_keeps_the_best_in_the_list(rig: Callable[..., Rig]) -> None:
    r = rig()
    code = r.collector("--target", "3").run()

    assert code == cq.EXIT_OK
    assert r.engine.discovered == [("wave_a",), ("wave_b",)]
    best, extra = read_csv(r.out / "qualified.csv"), read_csv(r.out / "qualified-extra.csv")
    assert len(best) == 3
    assert len(extra) == 1  # beyond the target: a file of its own
    assert [int(row["rank"]) for row in best] == [1, 2, 3]
    assert [int(row["rank"]) for row in extra] == [4]
    scores = [float(row["score"]) for row in [*best, *extra]]
    assert scores == sorted(scores, reverse=True)
    assert len((r.out / "qualified.jsonl").read_text(encoding="utf-8").splitlines()) == 3
    # Written again for a larger target, the lists hold no file left from before.
    assert cq.main(r.argv("--target", "10", "--export-only")) == cq.EXIT_SHORT
    assert not (r.out / "qualified-extra.csv").exists()
    assert len(read_csv(r.out / "qualified.csv")) == 4


def test_status_counts_against_the_target_of_the_last_start(
    rig: Callable[..., Rig], capsys: pytest.CaptureFixture[str]
) -> None:
    r = rig()
    assert cq.main(r.argv("--status")) == cq.EXIT_SHORT  # no catalog yet
    r.collector("--target", "3").run()
    capsys.readouterr()
    assert cq.main(r.argv("--status")) == cq.EXIT_OK
    assert "/3 " in capsys.readouterr().out  # the --target of the run, not the default 1000
    assert cq.main(r.argv("--status", "--target", "10")) == cq.EXIT_SHORT
    assert "/10 " in capsys.readouterr().out


def test_lists_describe_every_source(rig: Callable[..., Rig]) -> None:
    r = rig()
    r.collector("--target", "10").run()

    rows = read_csv(r.out / "qualified.csv")
    header = list(rows[0])
    assert header[:4] == ["rank", "score", "tier", "uri"]
    for column in (
        "title",
        "kind",
        "host",
        "license",
        "license_family",
        "language_score",
        "discovered_by",
        "source_id",
    ):
        assert column in header
    for row in rows:
        assert row["license"] == "CC-BY-SA-4.0"
        assert row["discovered_by"] in ("wave_a", "wave_b")
        assert all(row[f"{gate}.status"] == "pass" for gate in GATES)
    records = [json.loads(line) for line in (r.out / "qualified.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [rec["uri"] for rec in records] == [row["uri"] for row in rows]
    for record in records:
        assert sorted(record["gates"]) == sorted(GATES)
        assert all(gate["status"] == "pass" for gate in record["gates"].values())
        assert all(gate["evidence"] for gate in record["gates"].values())  # every decision cites its evidence
    summary = (r.out / "summary.md").read_text(encoding="utf-8")
    for gate in GATES:
        assert f"| {gate} |" in summary
    assert not list(r.out.glob(".*.tmp"))  # written through temporary files, all moved in place


def test_titles_from_the_web_cannot_inject_formulas(tmp_path: Path) -> None:
    entries = [
        cq.Entry({"rank": 1, "title": title, "score": -1.5}, {})
        for title in ('=HYPERLINK("http://evil")', "+1", "-2", "@cmd", "\tx", "Normal")
    ]
    cq.write_csv(tmp_path / "list.csv", entries)
    titles = [row["title"] for row in read_csv(tmp_path / "list.csv")]
    assert titles == ['\'=HYPERLINK("http://evil")', "'+1", "'-2", "'@cmd", "'\tx", "Normal"]
    assert read_csv(tmp_path / "list.csv")[0]["score"] == "-1.5"  # numbers stay numbers


def test_an_empty_list_has_a_header(tmp_path: Path) -> None:
    cq.write_csv(tmp_path / "list.csv", [])
    assert (tmp_path / "list.csv").read_text(encoding="utf-8").strip() == "rank,uri"


# -- stopping and starting again ---------------------------------------------------------------------
def test_an_interrupted_collection_goes_on_where_it_stopped(rig: Callable[..., Rig]) -> None:
    r = rig()

    class Interrupted(InProcessEngine):
        def verify(self, limit: int) -> Any:
            if len(self.verified) == 1:  # Ctrl-C during the second round
                raise KeyboardInterrupt
            return super().verify(limit)

    options = ("--wave", "wave_a", "--target", "10", "--batch", "3")
    assert r.collector(*options, engine=Interrupted(r.pipeline)).run() == cq.EXIT_INTERRUPTED
    assert (r.out / "qualified.csv").exists()  # the lists are written whatever stopped the run
    with r.catalog() as catalog:
        verified = {s.id: s.last_verified for s in catalog.sources(status="verified")}
        pending = len(catalog.sources(status="new"))
    assert len(verified) == 3
    assert pending == 4

    assert r.collector(*options).run() == cq.EXIT_SHORT  # nothing more to find in this wave
    assert r.engine.discovered == []  # the discovery completed before: not run again
    with r.catalog() as catalog:
        sources = catalog.sources()
    assert {s.status for s in sources} == {"verified"}
    assert len(sources) == 7
    for source in sources:
        if source.id in verified:
            assert source.last_verified == verified[source.id]  # not verified a second time


def test_a_completed_discovery_is_run_again_only_when_asked_or_changed(rig: Callable[..., Rig]) -> None:
    r = rig()
    assert r.collector("--target", "10").run() == cq.EXIT_SHORT
    assert r.engine.discovered == [("wave_a",), ("wave_b",)]
    assert r.collector("--target", "10").run() == cq.EXIT_SHORT
    assert r.engine.discovered == [("wave_a",), ("wave_b",)]
    assert r.logged("daha önce tamamlanan keşif atlandı: wave_a")
    assert r.collector("--target", "10", "--rediscover").run() == cq.EXIT_SHORT
    assert r.engine.discovered[2:] == [("wave_a",), ("wave_b",)]
    # Other settings (here a larger budget) are a new discovery.
    assert r.collector("--target", "10", "--set", "discovery.max_candidates=500").run() == cq.EXIT_SHORT
    assert r.engine.discovered[4:] == [("wave_a",), ("wave_b",)]
    # Named, only those are done again; a name that is in no wave is a mistake, not a quiet no-op.
    assert r.collector("--target", "10", "--set", "discovery.max_candidates=500", "--rediscover", "wave_b").run() == (
        cq.EXIT_SHORT
    )
    assert r.engine.discovered[6:] == [("wave_b",)]
    with pytest.raises(
        ConfigError, match=r"dalgalarda olmayan keşifçi\(ler\): wave_c \(dalgalardakiler: wave_a, wave_b\)"
    ):
        r.settings("--rediscover", "wave_c")


# -- conditions that change ----------------------------------------------------------------------------
# CC BY-SA, the licence of the passing sites, is no longer enough.
STRICTER = "verification.criteria.license.params.allowed_families=[public_domain, permissive]"


def stricter_engine(r: Rig, make_pipeline: Callable[..., Pipeline]) -> InProcessEngine:
    """What ``--set STRICTER`` passes to every command of the real engine."""
    return InProcessEngine(make_pipeline(str(r.profile), [STRICTER], seeds=False, workspace=r.pipeline.workspace))


def test_a_change_of_conditions_judges_what_was_verified_again(
    rig: Callable[..., Rig], make_pipeline: Callable[..., Pipeline]
) -> None:
    r = rig()
    assert r.collector("--target", "10").run() == cq.EXIT_SHORT
    assert r.engine.rescored == 0  # nothing had been verified when it started
    assert sorted(r.hosts("qualified.csv")) == sorted([*PASSING_A, *PASSING_B])
    assert r.collector("--target", "10").run() == cq.EXIT_SHORT
    assert r.engine.rescored == 0  # the same conditions: nothing to judge again
    assert not r.logged("yeniden değerlendir")

    # What was verified is judged again from its stored evidence, and no page is fetched again.
    stricter = stricter_engine(r, make_pipeline)
    with r.catalog() as catalog:
        verified = {s.id: s.last_verified for s in catalog.sources()}
    assert r.collector("--target", "10", "--set", STRICTER, engine=stricter).run() == cq.EXIT_SHORT
    assert stricter.rescored == 1
    assert r.logged("doğrulanmış 9 kaynak saklı kanıtlarıyla yeniden değerlendiriliyor (sayfalar yeniden indirilmez)")
    assert r.logged("yeniden değerlendirildi: uygun 4 → 0, incelemeye aday 2 → 6")
    assert r.hosts("qualified.csv") == []
    assert sorted(r.hosts("review.csv")) == sorted([*PASSING_A, *PASSING_B, *REVIEW])
    assert stricter.verified == []
    with r.catalog() as catalog:
        assert {s.id: s.last_verified for s in catalog.sources()} == verified
    assert r.collector("--target", "10", "--set", STRICTER, engine=stricter).run() == cq.EXIT_SHORT
    assert stricter.rescored == 1  # judged once


def test_a_failed_rejudging_is_done_again_at_the_next_start(
    rig: Callable[..., Rig], make_pipeline: Callable[..., Pipeline]
) -> None:
    r = rig()
    assert r.collector("--target", "10").run() == cq.EXIT_SHORT

    class Failing(InProcessEngine):
        def rescore(self) -> Any:
            self.rescored += 1
            return cq.Outcome(1)

    failing = Failing(r.pipeline)
    assert r.collector("--target", "10", "--set", STRICTER, engine=failing).run() == cq.EXIT_FAILED
    assert failing.rescored == 3
    assert failing.verified == []  # nothing is counted under conditions that were not applied
    assert r.logged("yeniden değerlendirme 3 denemede de başarısız oldu")
    stricter = stricter_engine(r, make_pipeline)
    assert r.collector("--target", "10", "--set", STRICTER, engine=stricter).run() == cq.EXIT_SHORT
    assert stricter.rescored == 1
    assert r.hosts("qualified.csv") == []


def test_what_judges_the_sources_has_a_key(tmp_path: Path) -> None:
    (tmp_path / "licenses.yaml").write_text("licenses: []\n", encoding="utf-8")
    profile = tmp_path / "profile.yaml"
    content = {
        "extends": str(COMMONS / "ttc-1000.yaml"),
        "profile": {"name": "k"},
        "data": {"licenses": ["licenses.yaml"]},
    }
    profile.write_text(yaml.safe_dump(content), encoding="utf-8")
    package = tmp_path / "engine"
    (package / "__pycache__").mkdir(parents=True)
    (package / "criteria.py").write_text("A = 1\n", encoding="utf-8")

    def key(*overrides: str) -> str:
        return str(cq.judging_key(load_profile(str(profile), overrides=list(overrides)), package))

    first = key()
    assert key() == first
    (package / "__pycache__" / "criteria.cpython-313.pyc").write_bytes(b"compiled")
    (package / "notes.txt").write_text("not code", encoding="utf-8")
    assert key() == first  # what does not judge
    (tmp_path / "licenses.yaml").write_text("licenses: [{id: LicenseRef-X, name: X}]\n", encoding="utf-8")
    second = key()
    assert second != first  # a data file of the profile
    (package / "criteria.py").write_text("A = 2\n", encoding="utf-8")
    third = key()
    assert third != second  # the engine: a git pull
    assert key("verification.criteria.language.params.min_share=0.9") != third  # the profile


def test_sigterm_stops_in_order(rig: Callable[..., Rig]) -> None:
    r = rig()

    class Terminated(InProcessEngine):
        def verify(self, limit: int) -> Any:
            raise cq.Terminated

    assert r.collector("--wave", "wave_a", engine=Terminated(r.pipeline)).run() == cq.EXIT_TERMINATED
    assert (r.out / "summary.md").exists()


def test_limits_stop_the_collection(rig: Callable[..., Rig]) -> None:
    r = rig()
    code = r.collector("--wave", "wave_a", "--target", "10", "--batch", "2", "--max-rounds", "2").run()
    assert code == cq.EXIT_SHORT
    assert len(r.engine.verified) == 2
    assert r.logged("tur sınırına")


def test_the_run_stops_before_the_disk_is_full(rig: Callable[..., Rig]) -> None:
    r = rig()
    collector = r.collector("--min-free-gb", "1", disk_free=lambda: 300 * 1024**2)
    assert collector.run() == cq.EXIT_SHORT
    assert r.engine.discovered == []
    assert r.engine.verified == []
    assert r.logged("diskte yer azaldı (0.3 GB boş")
    assert (r.out / "summary.md").exists()  # a few kilobytes: written all the same


def test_a_source_that_keeps_failing_is_set_aside(rig: Callable[..., Rig], monkeypatch: pytest.MonkeyPatch) -> None:
    r = rig(extra_a=["bozuk.example.tr"])
    original = VerificationEngine.verify_source

    async def crashing(self: VerificationEngine, source: Any, run_id: str) -> Any:
        if source.host == "bozuk.example.tr":
            raise RuntimeError("beklenmeyen hata")
        return await original(self, source, run_id)

    monkeypatch.setattr(VerificationEngine, "verify_source", crashing)
    options = ("--wave", "wave_a", "--target", "10", "--max-rounds", "5")
    assert r.collector(*options).run() == cq.EXIT_SHORT

    # Never verified, it would be picked again in every round: tried twice, then set aside.
    assert len(r.engine.verified) == 2
    with r.catalog() as catalog:
        broken = next(s for s in catalog.sources() if s.host == "bozuk.example.tr")
    assert broken.status == "error"
    assert "beklenmeyen hata" in str(broken.last_error)
    assert broken.last_verified is not None
    assert any("ayrıldı" in line and "bozuk.example.tr" in line for line in r.lines)
    state = json.loads((r.pipeline.workspace / cq.STATE_FILE).read_text(encoding="utf-8"))
    assert state["attempts"] == {broken.id: 2}

    # Started again, it is left alone; the others are not verified again either.
    assert r.collector(*options).run() == cq.EXIT_SHORT
    assert len(r.engine.verified) == 2
    assert "| doğrulanamayan (hata; ayrılanlar dahil) | 1 |" in (r.out / "summary.md").read_text(encoding="utf-8")


def test_an_outage_undoes_the_round_and_waits(rig: Callable[..., Rig], web: MockWeb) -> None:
    network = flaky_network(web)
    r = rig()

    def wait(seconds: float) -> None:
        r.sleeps.append(seconds)
        network["down"] = False  # back while the run waits

    assert r.collector("--wave", "wave_a", "--target", "2", sleep=wait).run() == cq.EXIT_OK
    assert r.sleeps == [cq.OUTAGE_PAUSES[0]]
    assert r.logged("geçici bir hatayla ulaşılamadı")
    assert len(r.engine.verified) == 2  # the round undone, then the same sources again
    assert sorted(r.hosts("qualified.csv")) == sorted(PASSING_A)  # not excluded for the outage


def test_a_lasting_outage_stops_the_run_for_later(rig: Callable[..., Rig], web: MockWeb) -> None:
    flaky_network(web)
    r = rig()
    assert r.collector("--wave", "wave_a", "--target", "2").run() == cq.EXIT_FAILED
    assert r.sleeps == list(cq.OUTAGE_PAUSES)
    assert len(r.engine.verified) == len(cq.OUTAGE_PAUSES) + 1
    assert r.logged("Ağ bağlantısını")
    with r.catalog() as catalog:
        sources = catalog.sources()
    assert len(sources) == 7
    assert all(s.last_verified is None for s in sources)  # all due again when the run is started again


def test_a_few_unreachable_sites_are_no_outage(rig: Callable[..., Rig], web: MockWeb) -> None:
    serve = web.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in FAILING:  # three dead sites among seven
            raise httpx.ConnectError("connection refused", request=request)
        return serve(request)

    web.handler = handler  # type: ignore[method-assign]
    r = rig()
    assert r.collector("--wave", "wave_a", "--target", "10").run() == cq.EXIT_SHORT
    assert r.sleeps == []
    assert len(r.engine.verified) == 1
    assert sorted(r.hosts("qualified.csv")) == sorted(PASSING_A)
    summary = (r.out / "summary.md").read_text(encoding="utf-8")
    assert "| geçici bir hatayla ulaşılamayan (bir gün sonra yeniden denenir) | 3 |" in summary
    # Undecided for now, they wait for review with the reason; they are tried again a day later.
    reasons = {row["host"]: row["last_error"] for row in read_csv(r.out / "review.csv")}
    assert all(reasons[host].startswith("transient: ") for host in FAILING)
    assert not any(reasons[host] for host in REVIEW)


def test_two_collectors_cannot_share_a_workspace(tmp_path: Path) -> None:
    first = cq.exclusive(tmp_path / "ws")
    with first, pytest.raises(ConfigError, match="başka bir toplayıcı"), cq.exclusive(tmp_path / "ws"):
        raise AssertionError("the second collector must not start")
    with cq.exclusive(tmp_path / "ws"):  # released with the first
        pass


def test_the_run_waits_while_another_run_uses_the_workspace(rig: Callable[..., Rig]) -> None:
    r = rig()
    answers = iter([True, True])
    assert r.collector("--target", "2", busy=lambda: next(answers, False)).run() == cq.EXIT_OK
    assert r.sleeps == [60, 60]
    assert r.logged("başka bir source-discovery çalıştırması kullanıyor")

    stuck = r.collector("--target", "10", busy=lambda: True)  # the second wave is still to be discovered
    stuck.settings.busy_timeout = 120
    assert stuck.run() == cq.EXIT_FAILED
    assert r.logged("saattir başka bir çalıştırmanın elinde")


@posix_only
def test_the_run_lock_of_source_discovery_is_seen(tmp_path: Path) -> None:
    from source_discovery.storage.lock import workspace_lock

    assert not cq.run_lock_held(tmp_path)
    with workspace_lock(tmp_path):
        assert cq.run_lock_held(tmp_path)
    assert not cq.run_lock_held(tmp_path)


# -- commands that fail ------------------------------------------------------------------------------
def test_a_failing_command_is_tried_again_and_then_reported(rig: Callable[..., Rig]) -> None:
    r = rig()
    engine = Scripted(r.pipeline, discover=[cq.Outcome(1)] * 3)
    assert r.collector(engine=engine).run() == cq.EXIT_FAILED
    assert r.sleeps == [30, 60]  # waits a little longer each time, not after the last try
    assert r.logged("3 denemede de başarısız")
    assert (r.out / "summary.md").exists()  # what was found so far is listed in any case


def test_a_usage_error_of_a_command_is_not_retried(rig: Callable[..., Rig]) -> None:
    r = rig()
    engine = Scripted(r.pipeline, discover=[cq.Outcome(2)])
    assert r.collector(engine=engine).run() == cq.EXIT_FAILED
    assert r.sleeps == []


def test_a_command_killed_for_memory_is_explained(rig: Callable[..., Rig]) -> None:
    r = rig()
    engine = Scripted(r.pipeline, discover=[cq.Outcome(-9)])
    assert r.collector("--target", "2", engine=engine).run() == cq.EXIT_OK
    assert any("SIGKILL" in line and "verification.concurrency" in line for line in r.lines)
    assert r.sleeps == [30]


def test_a_discoverer_that_fails_is_tried_again(rig: Callable[..., Rig]) -> None:
    r = rig()
    blocked = cq.Outcome(0, {"stats": {"discover": {"emitted": 0, "new": 0, "errors": ["wave_a: HTTP 503"]}}})
    engine = Scripted(r.pipeline, discover=[blocked, blocked])
    assert r.collector("--target", "2", engine=engine).run() == cq.EXIT_OK
    assert r.sleeps == [60, 120]
    assert engine.discovered == [("wave_a",)] * 3
    assert r.logged("wave_a: HTTP 503")


def test_only_the_discoverers_that_failed_are_tried_again(rig: Callable[..., Rig]) -> None:
    r = rig()
    by = {"wave_a": {"emitted": 5, "new": 4}, "wave_b": {"emitted": 0, "new": 0, "budget_reached": 1}}
    found = {"emitted": 5, "new": 4, "errors": ["wave_b: timed out"], "by_discoverer": by}
    engine = Scripted(r.pipeline, discover=[cq.Outcome(0, {"stats": {"discover": found}})])
    assert r.collector("--wave", "wave_a,wave_b", "--target", "2", engine=engine).run() == cq.EXIT_OK
    assert engine.discovered == [("wave_a", "wave_b"), ("wave_b",)]
    assert r.sleeps == [60]
    # What each discoverer of the wave found, under the total.
    at = r.lines.index(next(line for line in r.lines if line.endswith("keşif: 5 aday, 4 yeni, 1 hata")))
    assert r.lines[at + 1].endswith("    wave_a: 5 aday, 4 yeni")
    assert r.lines[at + 2].endswith("    wave_b: 0 aday, 0 yeni (hata, bütçe doldu)")
    assert r.lines[at + 3].endswith("    ! wave_b: timed out")


def test_a_discoverer_still_failing_is_tried_again_on_the_next_run(rig: Callable[..., Rig]) -> None:
    r = rig()
    blocked = cq.Outcome(0, {"stats": {"discover": {"emitted": 0, "new": 0, "errors": ["wave_a: HTTP 503"]}}})
    engine = Scripted(r.pipeline, discover=[blocked] * 3)
    assert r.collector("--wave", "wave_a", "--target", "2", engine=engine).run() == cq.EXIT_SHORT
    assert r.logged("hâlâ hata veren keşifçiler")
    assert r.collector("--wave", "wave_a", "--target", "2").run() == cq.EXIT_OK
    assert r.engine.discovered == [("wave_a",)]


def test_a_discoverer_that_failed_at_the_last_start_is_not_waited_for(rig: Callable[..., Rig]) -> None:
    r = rig()
    blocked = cq.Outcome(0, {"stats": {"discover": {"emitted": 0, "new": 0, "errors": ["wave_a: timeout"]}}})
    partly = cq.Outcome(0, {"stats": {"discover": {"emitted": 3, "new": 3, "errors": ["wave_a: timeout"]}}})
    first = Scripted(r.pipeline, discover=[blocked] * 3)
    assert r.collector("--wave", "wave_a", "--target", "2", engine=first).run() == cq.EXIT_SHORT
    assert r.sleeps == [60, 120]
    # The next start: tried once, and the run goes on without waiting for it.
    r.sleeps.clear()
    second = Scripted(r.pipeline, discover=[blocked])
    assert r.collector("--wave", "wave_a", "--wave", "wave_b", "--target", "2", engine=second).run() == cq.EXIT_OK
    assert second.discovered == [("wave_a",), ("wave_b",)]
    assert r.sleeps == []
    assert r.logged("wave_a: önceki başlatmada da hata verdi, beklemeden geçiliyor")
    assert r.logged("--set discovery.discoverers.wave_a.enabled=false")
    # Once it works again, it is waited for as before when it fails.
    r.sleeps.clear()
    worked = cq.Outcome(0, {"stats": {"discover": {"emitted": 1, "new": 0}}})
    more = ("--wave", "wave_a", "--target", "50", "--rediscover")
    assert r.collector(*more, engine=Scripted(r.pipeline, discover=[worked])).run() == cq.EXIT_SHORT
    assert "wave_a" not in json.loads((r.pipeline.workspace / "collect-state.json").read_text())["failing"]
    assert r.collector(*more, engine=Scripted(r.pipeline, discover=[partly] * 3)).run() == cq.EXIT_SHORT
    assert r.sleeps == [60, 120]


def test_only_a_discoverer_that_failed_before_is_not_waited_for(rig: Callable[..., Rig]) -> None:
    r = rig()
    state = r.pipeline.workspace / "collect-state.json"
    state.write_text(json.dumps({"failing": {"wave_a": "2026-12-01T00:00:00Z"}}), encoding="utf-8")
    errors = ["wave_a: timed out", "wave_b: HTTP 503"]
    both = cq.Outcome(0, {"stats": {"discover": {"emitted": 0, "new": 0, "errors": errors}}})
    engine = Scripted(r.pipeline, discover=[both])
    assert r.collector("--wave", "wave_a,wave_b", "--target", "2", engine=engine).run() == cq.EXIT_OK
    assert engine.discovered == [("wave_a", "wave_b"), ("wave_b",)]  # wave_b is waited for, wave_a is not
    assert r.sleeps == [60]
    failing = json.loads(state.read_text(encoding="utf-8"))["failing"]
    assert list(failing) == ["wave_a"]
    assert failing["wave_a"] > "2026-12-01T00:00:00Z"  # when it last failed
    assert r.logged("hâlâ hata veren keşifçiler (betik yeniden çalıştırılınca yeniden denenir): wave_a")


def test_an_unexpected_error_is_reported_and_the_lists_written(rig: Callable[..., Rig]) -> None:
    r = rig()

    class Broken(InProcessEngine):
        def verify(self, limit: int) -> Any:
            raise ValueError("bozuk veri")

    assert r.collector("--wave", "wave_a", engine=Broken(r.pipeline)).run() == cq.EXIT_FAILED
    assert r.logged("beklenmeyen hata: ValueError: bozuk veri")
    assert (r.out / "summary.md").exists()


# -- the configuration -------------------------------------------------------------------------------
def test_the_profile_gives_the_conditions_and_the_waves(tmp_path: Path) -> None:
    args = cq.parse_args(["-p", str(COMMONS / "ttc-1000.yaml"), "-w", str(tmp_path / "ws")])
    settings = cq.build_settings(args)
    assert settings.gates == GATES
    assert settings.waves == [
        [
            "seeds",
            "zenodo_turkish",
            "doaj_turkish",
            "hf_turkish",
            "hf_multilingual",
            "hf_turkish_tur",
            "hf_multilingual_tur",
            "zenodo_turkish_pub",
            "corpus_scan_tr",
        ],
        ["wikidata_public_bodies", "commoncrawl_tr"],
        ["outlinks"],
    ]
    assert settings.target == 1000
    assert settings.batch == 100
    assert settings.out_dir == tmp_path / "ws" / "collected"
    assert settings.profile_name == "turkish-commons-1000"
    assert settings.always_discover == {"outlinks"}  # it follows what was verified since
    assert settings.min_free_bytes == 2 * 1024**3


def test_a_discoverer_the_profile_switches_off_stays_off(tmp_path: Path) -> None:
    base = ["-p", str(COMMONS / "ttc-1000.yaml"), "-w", str(tmp_path / "ws")]
    asked = cq.build_settings(cq.parse_args([*base, "--wave", "hf_turkish", "--wave", "outlinks"]))
    assert asked.waves == [["hf_turkish"], ["outlinks"]]
    # Asked for by name, it is not dropped without a word: the message says how to switch it on.
    with pytest.raises(ConfigError, match=r"kapalı: 'archive_turkish'.*archive_turkish\.enabled=true"):
        cq.build_settings(cq.parse_args([*base, "--wave", "archive_turkish,hf_turkish"]))
    # One switched on that is in no wave is not forgotten: it comes last.
    on = cq.build_settings(cq.parse_args([*base, "--set", "discovery.discoverers.archive_turkish.enabled=true"]))
    assert on.waves[-1] == ["archive_turkish"]
    assert len(on.waves) == 4


def test_a_seed_list_that_changed_is_discovered_again(tmp_path: Path) -> None:
    seeds = tmp_path / "liste.txt"
    seeds.write_text("https://arsiv.example.tr/\n", encoding="utf-8")
    profile = tmp_path / "plain.yaml"
    discoverers = [
        {"id": "seeds", "params": {"files": ["liste.txt"]}},  # relative to the profile
        {"id": "more", "plugin": "seeds", "params": {"urls": ["https://ikinci.example.tr/"]}},
    ]
    profile.write_text(yaml.safe_dump({"extends": "default", "discovery": {"discoverers": discoverers}}))
    argv = ["-p", str(profile), "-w", str(tmp_path / "ws"), "--gate", "availability"]
    before = cq.build_settings(cq.parse_args(argv)).discoverer_keys
    assert cq.build_settings(cq.parse_args(argv)).discoverer_keys == before  # the same settings, the same key
    seeds.write_text("https://arsiv.example.tr/\nhttps://ucuncu.example.tr/\n", encoding="utf-8")
    after = cq.build_settings(cq.parse_args(argv)).discoverer_keys
    assert after["seeds"] != before["seeds"]
    assert after["more"] == before["more"]


def test_without_waves_all_discoverers_form_one(tmp_path: Path) -> None:
    profile = tmp_path / "plain.yaml"
    profile.write_text(
        yaml.safe_dump({"extends": "default", "discovery": {"discoverers": [{"id": "seeds", "params": {"urls": []}}]}})
    )
    argv = ["-p", str(profile), "-w", str(tmp_path / "ws"), "--gate", "availability"]
    settings = cq.build_settings(cq.parse_args(argv))
    assert len(settings.waves) == 1
    assert "seeds" in settings.waves[0]
    assert settings.gates == ["availability"]


@pytest.mark.parametrize(
    "options",
    [["--wave", "nowhere"], ["--gate", "nonsense"], ["--wave", " , "]],
    ids=["unknown discoverer", "unknown condition", "empty wave"],
)
def test_wrong_options_are_a_usage_error(
    options: list[str], capsys: pytest.CaptureFixture[str], rig: Callable[..., Rig]
) -> None:
    r = rig()
    assert cq.main(r.argv(*options), engine=r.engine) == cq.EXIT_USAGE
    assert "yapılandırma hatası" in capsys.readouterr().err
    assert r.engine.discovered == []


@pytest.mark.parametrize(
    "options",
    [["--target", "0"], ["--batch", "0"], ["--max-rounds", "0"], ["--max-hours", "0"], ["--min-free-gb", "-1"]],
)
def test_impossible_numbers_are_refused(options: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cq.parse_args(["-p", "x", *options])
    assert stopped.value.code == cq.EXIT_USAGE


def test_main_runs_the_collection_and_restores_the_signal_handlers(rig: Callable[..., Rig]) -> None:
    r = rig()
    before = signal.getsignal(signal.SIGTERM)
    assert cq.main(r.argv("--target", "2"), engine=r.engine) == cq.EXIT_OK
    assert signal.getsignal(signal.SIGTERM) == before
    assert sorted(r.hosts("qualified.csv")) == sorted(PASSING_A)


@posix_only
def test_sigterm_and_a_hangup_stop_the_collection_unless_nohup_ignores_it() -> None:
    before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
    with cq.stop_signals():
        assert signal.getsignal(signal.SIGTERM) is cq._on_stop_signal
        assert signal.getsignal(signal.SIGHUP) is cq._on_stop_signal
        with pytest.raises(cq.Terminated) as stop:
            cq._on_stop_signal(signal.SIGHUP, None)
        assert stop.value.name == "SIGHUP"
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_DFL  # a second one ends the process
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)) == before

    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as nohup leaves it
    try:
        with cq.stop_signals():
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_status_and_export_use_no_network(rig: Callable[..., Rig], capsys: pytest.CaptureFixture[str]) -> None:
    r = rig()
    assert cq.main(r.argv("--status")) == cq.EXIT_SHORT  # nothing collected yet; no engine was given
    assert "uygun 0/1000" in capsys.readouterr().out
    assert r.collector("--target", "2").run() == cq.EXIT_OK
    (r.out / "qualified.csv").unlink()
    assert cq.main(r.argv("--target", "2", "--export-only")) == cq.EXIT_OK
    assert "uygun 2/2" in capsys.readouterr().out
    assert sorted(r.hosts("qualified.csv")) == sorted(PASSING_A)
    assert cq.count_by_status(r.pipeline.workspace / "catalog.sqlite")["verified"] >= 2
    assert cq.count_by_status(r.pipeline.workspace / "nowhere.sqlite") == {}


def test_status_of_a_workspace_without_a_catalog_creates_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "typo"
    assert cq.main(["-p", str(COMMONS / "ttc-1000.yaml"), "-w", str(workspace), "--status"]) == cq.EXIT_SHORT
    assert "henüz katalog yok" in capsys.readouterr().out
    assert not workspace.exists()


# -- the command line engine -------------------------------------------------------------------------
def test_the_command_line_engine_builds_its_commands() -> None:
    engine = cq.CliEngine(profile="p.yaml", workspace=Path("/w"), overrides=["a=1", "b=2"])
    assert engine.command("discover", "--json") == [
        sys.executable,
        "-m",
        "source_discovery",
        "-p",
        "p.yaml",
        "-w",
        "/w",
        "--set",
        "a=1",
        "--set",
        "b=2",
        "discover",
        "--json",
    ]
    assert "-p" not in cq.CliEngine(profile=None, workspace=Path("/w")).command("report")


def test_the_batch_is_what_a_round_verifies(rig: Callable[..., Rig]) -> None:
    r = rig()
    args = cq.parse_args(r.argv("--batch", "250", "--set", "http.max_concurrency=4"))
    engine = cq.cli_engine(args, cq.build_settings(args))
    assert engine.overrides == ["http.max_concurrency=4", "verification.max_sources=250"]


def test_a_heartbeat_never_stops_the_step(tmp_path: Path) -> None:
    args = cq.parse_args(["-p", str(COMMONS / "ttc-1000.yaml"), "-w", str(tmp_path / "ws")])
    settings = cq.build_settings(args)
    settings.workspace.mkdir()
    settings.catalog_path.write_text("not a database", encoding="utf-8")
    engine = cq.cli_engine(args, settings)
    assert engine.heartbeat is not None
    engine.heartbeat()  # an unreadable catalog is no reason to stop a verification


def test_runs_that_printed_no_record_have_none() -> None:
    assert cq.parse_run("") is None
    assert cq.parse_run("not json") is None
    assert cq.parse_run("[1, 2]") is None
    assert cq.parse_run('{"run": {"stats": {"verify": {"verified": 3}}}}') == {"stats": {"verify": {"verified": 3}}}
    assert cq.Outcome(0).stats == {}


def test_the_real_commands_run_offline(rig: Callable[..., Rig], tmp_path: Path) -> None:
    # Seeds need no network; with an empty catalog neither does a verification, nor a report.
    r = rig()
    engine = cq.CliEngine(
        profile=str(r.profile),
        workspace=tmp_path / "cli-ws",
        overrides=["http.per_host_delay=0", "verification.extraction.ocr.enabled=false"],
    )
    empty = engine.verify(5)
    assert empty.returncode == 0
    assert empty.stats["verify"]["verified"] == 0

    found = engine.discover(["wave_a"])
    assert found.returncode == 0
    assert engine.command("discover", verbose=True)[-2:] == ["-v", "discover"]  # the discoverers' reports
    assert found.stats["discover"]["new"] == len(PASSING_A) + len(FAILING) + len(REVIEW)
    assert found.stats["discover"]["by_discoverer"].keys() == {"wave_a"}
    assert cq.count_by_status(tmp_path / "cli-ws" / "catalog.sqlite") == {"new": 7}

    assert engine.report(5).returncode == 0
    rescored = engine.rescore()
    assert rescored.returncode == 0
    assert rescored.stats["rescore"]["verified"] == 0  # nothing verified yet: nothing to judge again
    failed = cq.CliEngine(profile=str(tmp_path / "missing.yaml"), workspace=tmp_path / "cli-ws").verify(5)
    assert failed.returncode == cq.EXIT_USAGE  # a configuration error, which is not retried
    assert failed.run is None


def test_the_real_rescore_judges_the_verified_sources_again(rig: Callable[..., Rig]) -> None:
    # Verified here, on the simulated web; judged again by the command line, which fetches nothing.
    r = rig()
    assert r.collector("--target", "10").run() == cq.EXIT_SHORT
    with r.catalog() as catalog:
        verified = {s.id: s.last_verified for s in catalog.sources()}
    engine = cq.CliEngine(profile=str(r.profile), workspace=r.pipeline.workspace, overrides=[STRICTER])
    rescored = engine.rescore()
    assert rescored.returncode == 0
    assert rescored.stats["rescore"]["verified"] == 9
    assert rescored.stats["prioritize"]
    with r.catalog() as catalog:
        qualified, review = cq.split_standing(catalog.best_priorities(), r.settings().gates)
        assert {s.id: s.last_verified for s in catalog.sources()} == verified
    assert (len(qualified), len(review)) == (0, 6)  # as with the engine in this process


def fake_command(code: str) -> Callable[..., list[str]]:
    return lambda *args, verbose=False: [sys.executable, "-c", code]


@posix_only
def test_a_long_command_is_reported_on_while_it_runs(tmp_path: Path) -> None:
    beats: list[int] = []
    engine = cq.CliEngine(
        profile=None, workspace=tmp_path, heartbeat=lambda: beats.append(1), heartbeat_every=0.1, grace=5
    )
    engine.command = fake_command(  # type: ignore[method-assign]
        'import time; time.sleep(0.6); print(\'{"run": {"stats": {"discover": {"new": 4}}}}\')'
    )
    outcome = engine.discover(["x"])
    assert outcome.returncode == 0
    assert outcome.stats == {"discover": {"new": 4}}
    assert len(beats) >= 2


@posix_only
@pytest.mark.parametrize("answers", [True, False], ids=["stops in order", "has to be killed"])
def test_a_stop_is_passed_on_to_the_running_command(tmp_path: Path, answers: bool) -> None:
    pid_file, signal_file = tmp_path / "pid", tmp_path / "signalled"
    child = f"""
import os, signal, sys, time
def stop(signum, frame):
    open({str(signal_file)!r}, "w").write("sigint")
    sys.exit(0)
signal.signal(signal.SIGINT, stop if {answers} else signal.SIG_IGN)
open({str(pid_file)!r}, "w").write(str(os.getpid()))
time.sleep(60)
"""

    def interrupt() -> None:
        deadline = time.monotonic() + 10
        while not pid_file.exists() or not pid_file.read_text():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        raise KeyboardInterrupt

    engine = cq.CliEngine(profile=None, workspace=tmp_path, heartbeat=interrupt, heartbeat_every=0.2, grace=1.5)
    engine.command = fake_command(child)  # type: ignore[method-assign]
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        engine.discover(["x"])
    assert time.monotonic() - started < 20
    assert signal_file.exists() is answers
    with pytest.raises(ProcessLookupError):  # gone either way: it never outlives the collector
        os.kill(int(pid_file.read_text()), 0)


@posix_only
def test_an_error_in_a_heartbeat_stops_the_command_too(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    child = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"

    def broken() -> None:
        if pid_file.exists() and pid_file.read_text():
            raise RuntimeError("heartbeat failed")

    engine = cq.CliEngine(profile=None, workspace=tmp_path, heartbeat=broken, heartbeat_every=0.1, grace=5)
    engine.command = fake_command(child)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        engine.discover(["x"])
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
