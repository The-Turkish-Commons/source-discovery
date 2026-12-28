#!/usr/bin/env python3
"""Run a profile's pipeline until enough sources meet every one of its conditions, then list them.

A source *meets the conditions* when the prioritiser has not excluded it and every gate of the
profile (``prioritization.prioritizer.params.gates``) has the status ``pass``. A ``warn`` (needs
review) or an ``unknown`` (undecided) gate does not count: the prioritiser keeps such sources
and only lowers their score, which is too loose for "meets the conditions". They are listed
apart, as candidates for review.

The script drives the ``source-discovery`` command line, one step at a time:

1. it discovers the candidates of a *wave*: a group of discoverers (``vars.collect_waves`` of
   the profile, or ``--wave``; without either, all discoverers form one wave);
2. it verifies them in rounds of ``--batch`` sources (verify, classify, prioritise) and counts
   the sources that meet the conditions after each round;
3. it stops when ``--target`` sources meet them, else it goes on with the next wave;
4. it writes the lists to ``--out`` (also when it was stopped by Ctrl-C or SIGTERM):
   ``qualified.csv`` and ``qualified.jsonl`` (the best ``--target`` sources that meet the
   conditions), ``review.csv`` (the others that no gate fails) and ``summary.md``.

Everything is kept in the workspace: the script can be stopped at any time and started again
with the same options, and it goes on where it stopped (a discoverer that completed is not run
again unless its settings changed, or ``--rediscover`` [names]). ``--status`` prints the counts and
``--export-only`` writes the lists, both without touching the network.

When what judges the sources changed since the last start (the profile, the data files it
names, or source-discovery itself: a ``git pull``), the sources verified before are judged again
from their stored evidence first (``source-discovery rescore``: no page is fetched again), so
that the count follows the conditions in force.

A long run on its own is guarded against what would otherwise spoil it:

* a source whose verification fails twice (a timeout, a crash) is set aside instead of being
  tried again in every round;
* when nearly every source of a round could not be reached for a temporary reason (the
  network or a platform is down), the round is undone and the run waits, then tries again;
  after four waits it stops, and starting it again later goes on from there;
* a discoverer that failed is tried again on its own, twice;
* the run waits while another source-discovery run uses the workspace (the systemd timer),
  and stops in order before the disk is full (``--min-free-gb``).

Exit codes: 0 enough sources meet the conditions; 3 stopped before that (all waves done, or a
limit reached); 1 a command failed; 2 usage or configuration error; 130 Ctrl-C; 143 SIGTERM
(129 SIGHUP).
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any, Protocol

import source_discovery
from source_discovery.config.loader import load_profile
from source_discovery.core.errors import ConfigError, SourceDiscoveryError
from source_discovery.core.models import PriorityResult, isoformat, utcnow
from source_discovery.pipeline import resolve_workspace
from source_discovery.storage.catalog import TRANSIENT_PREFIX, Catalog
from source_discovery.storage.lock import LOCK_FILE as RUN_LOCK

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_SHORT = 3
EXIT_INTERRUPTED = 130
EXIT_TERMINATED = 143

STATE_FILE = "collect-state.json"
#: Sources wanted when --target is given neither now nor at an earlier start in the workspace.
DEFAULT_TARGET = 1000
LOCK_FILE = "collect.lock"
#: Waits (seconds) when a round could reach almost none of its sources; then the run stops.
OUTAGE_PAUSES = (300, 900, 1800, 3600)
#: A round is taken for an outage when at least this many sources, and this share of them, failed.
OUTAGE_MIN_SOURCES = 5
OUTAGE_SHARE = 0.9
#: Rounds in a row that verify nothing (only failures) before the wave is given up.
MAX_IDLE_ROUNDS = 5
#: Files of source-discovery whose change can change a verdict (code and built-in data).
ENGINE_SUFFIXES = frozenset({".py", ".yaml", ".yml", ".json"})
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class Terminated(BaseException):
    """SIGTERM (``kill``, ``systemctl stop``) or SIGHUP (the terminal went away) arrived."""

    def __init__(self, signum: int = signal.SIGTERM) -> None:
        super().__init__(signum)
        self.signum = int(signum)

    @property
    def name(self) -> str:
        return signal.Signals(self.signum).name


class EngineFailed(Exception):
    """A source-discovery command kept failing."""


class BudgetExhausted(Exception):
    """``--max-rounds``, ``--max-hours`` or ``--min-free-gb`` reached."""


@dataclass
class Settings:
    workspace: Path
    out_dir: Path
    gates: list[str]
    target: int
    waves: list[list[str]]
    batch: int
    profile_name: str
    reverify_after: float
    retry_errors_after: float
    max_rounds: int | None = None
    max_seconds: float | None = None
    park_after: int = 2
    report: bool = False
    min_free_bytes: int = 2 * 1024**3
    busy_timeout: float = 6 * 3600
    rediscover: bool = False
    #: per discoverer, a digest of its settings: a completed discovery is run again when they change
    discoverer_keys: dict[str, str] = field(default_factory=dict)
    #: discoverers that read what was verified (outlinks): run again every time
    always_discover: set[str] = field(default_factory=set)
    #: a digest of what judges the sources (profile, data files, engine): a change judges them again
    judging_key: str = ""

    @property
    def catalog_path(self) -> Path:
        return self.workspace / "catalog.sqlite"


# -- the engine -------------------------------------------------------------------------------------
@dataclass
class Outcome:
    """What a source-discovery command returned: its exit code and its run record (``--json``)."""

    returncode: int
    run: dict[str, Any] | None = None

    @property
    def stats(self) -> dict[str, Any]:
        return (self.run or {}).get("stats") or {}


class Engine(Protocol):
    """What the collector needs from source-discovery (the tests bring one that runs in-process)."""

    def discover(self, wave: Sequence[str]) -> Outcome: ...

    def verify(self, limit: int) -> Outcome: ...

    def report(self, top: int) -> Outcome: ...

    def rescore(self) -> Outcome: ...


class NoEngine:
    """For ``--status`` and ``--export-only``: nothing is run."""

    def discover(self, wave: Sequence[str]) -> Outcome:
        raise EngineFailed("bu kipte komut çalıştırılmaz")

    def verify(self, limit: int) -> Outcome:
        raise EngineFailed("bu kipte komut çalıştırılmaz")

    def report(self, top: int) -> Outcome:
        raise EngineFailed("bu kipte komut çalıştırılmaz")

    def rescore(self) -> Outcome:
        raise EngineFailed("bu kipte komut çalıştırılmaz")


def parse_run(text: str) -> dict[str, Any] | None:
    """The run record in the JSON a command printed, or None."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    run = data.get("run") if isinstance(data, dict) else None
    return run if isinstance(run, dict) else None


class CliEngine:
    """Runs the ``source-discovery`` command line, one process per step (its memory is freed after it).

    The command runs in a session of its own: Ctrl-C, or the terminal going away, reaches only
    this script, which passes the stop on once, so that the command can stop in order (it seals
    its evidence).
    """

    def __init__(
        self,
        *,
        profile: str | None,
        workspace: Path,
        overrides: Sequence[str] = (),
        heartbeat: Callable[[], None] | None = None,
        heartbeat_every: float = 600.0,
        grace: float = 300.0,
    ) -> None:
        self.profile = profile
        self.workspace = workspace
        self.overrides = list(overrides)
        self.heartbeat = heartbeat
        self.heartbeat_every = heartbeat_every
        self.grace = grace

    def command(self, *args: str, verbose: bool = False) -> list[str]:
        command = [sys.executable, "-m", "source_discovery"]
        if self.profile:
            command += ["-p", self.profile]
        command += ["-w", str(self.workspace)]
        for item in self.overrides:
            command += ["--set", item]
        if verbose:
            command.append("-v")
        return [*command, *args]

    def discover(self, wave: Sequence[str]) -> Outcome:
        args = ["discover", "--json"]
        for discoverer in wave:
            args += ["--discoverer", discoverer]
        # With the discoverers' reports (how far a corpus search is, what it read and kept).
        return self._run(args, verbose=True)

    def verify(self, limit: int) -> Outcome:
        return self._run(["run", "--stages", "verify,classify,prioritize", "--limit", str(limit), "--json"])

    def report(self, top: int) -> Outcome:
        return self._run(["report", "--top", str(top), "--json"])

    def rescore(self) -> Outcome:
        return self._run(["rescore", "--no-report", "--json"])

    def _run(self, args: Sequence[str], *, verbose: bool = False) -> Outcome:
        process = subprocess.Popen(
            self.command(*args, verbose=verbose),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            start_new_session=True,
        )
        try:
            while True:
                try:
                    out, _ = process.communicate(timeout=self.heartbeat_every)
                    break
                except subprocess.TimeoutExpired:
                    if self.heartbeat is not None:
                        self.heartbeat()
        except BaseException as stop:  # Ctrl-C, SIGTERM, or anything else: the command never outlives us
            self._stop(process, signal.SIGTERM if isinstance(stop, Terminated) else signal.SIGINT)
            raise
        return Outcome(process.returncode, parse_run(out or ""))

    def _stop(self, process: subprocess.Popen[str], sig: int) -> None:
        """Ask the command to end, wait for it to seal its evidence, and kill it if it does not."""
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(sig)
        try:
            process.communicate(timeout=self.grace)
        except BaseException:  # it did not end in time, or a second Ctrl-C: no more waiting
            process.kill()
            process.communicate()


def run_lock_held(workspace: Path) -> bool:
    """Whether a source-discovery run holds the workspace's run lock (``storage/lock.py``)."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows: runs are not serialised there
        return False
    path = workspace / RUN_LOCK
    if not path.exists():
        return False
    with path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return False


# -- what counts ------------------------------------------------------------------------------------
def gate_statuses(priority: PriorityResult) -> dict[str, str]:
    return {item.criterion: item.status.value for item in priority.contributions}


def split_standing(
    priorities: Iterable[PriorityResult], gates: Sequence[str]
) -> tuple[list[PriorityResult], list[PriorityResult]]:
    """``(meets the conditions, the others)`` among the sources the prioritiser has not excluded.

    The others have no failed gate, but at least one is a warning or undecided: review candidates.
    """
    qualified: list[PriorityResult] = []
    review: list[PriorityResult] = []
    for priority in priorities:
        if priority.excluded:
            continue
        statuses = gate_statuses(priority)
        (qualified if all(statuses.get(gate) == "pass" for gate in gates) else review).append(priority)
    return qualified, review


def count_by_status(catalog_path: Path) -> dict[str, int]:
    """Sources per status, read without disturbing a command that is writing (WAL: readers never wait)."""
    if not catalog_path.exists():
        return {}
    db = sqlite3.connect(f"{catalog_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        return dict(db.execute("SELECT status, COUNT(*) FROM sources GROUP BY status"))
    finally:
        db.close()


# -- the lists --------------------------------------------------------------------------------------
def _safe(value: Any) -> Any:
    """Neutralise spreadsheet formula injection in untrusted text cells (titles come from the web)."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _number(value: Any, digits: int) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    return round(value) if digits == 0 else round(value, digits)


@contextlib.contextmanager
def replacing(path: Path) -> Iterator[IO[str]]:
    """Write *path* through a temporary file: a run stopped half-way never leaves half a list."""
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        yield handle
    os.replace(temporary, path)


@dataclass
class Entry:
    """One source of a list: the flat row (CSV) and the full record (JSON Lines)."""

    row: dict[str, Any]
    record: dict[str, Any]


def describe(catalog: Catalog, priority: PriorityResult, gates: Sequence[str], position: int) -> Entry | None:
    source = catalog.get_source(priority.source_id)
    if source is None:
        return None
    results = catalog.results(source.id)
    labels = {name: label.value for name, label in catalog.labels(source.id).items()}
    discovered_by = sorted({p.discoverer for p in catalog.discoveries(source.id)})

    def details(criterion: str) -> dict[str, Any]:
        result = results.get(criterion)
        return result.details if result is not None else {}

    licence, language, volume = results.get("license"), results.get("language"), details("volume")
    # Why a source is only a candidate for review: the gates it does not pass, in their own words.
    pending = [gate for gate in gates if gate in results and results[gate].status.value != "pass"]
    reasons = " | ".join(f"{gate}: {' '.join(results[gate].message.split())}" for gate in pending)
    row: dict[str, Any] = {
        "rank": position,
        "score": round(priority.score, 2),
        "tier": priority.tier or "",
        "uri": source.uri,
        "title": source.title or "",
        "kind": source.kind,
        "host": source.host,
        "license": details("license").get("license", ""),
        "license_family": details("license").get("family", ""),
        "license_confidence": _number(licence.confidence if licence else None, 2),
        "language_score": _number(language.score if language else None, 3),
        "language_basis": details("language").get("basis", ""),
        "text_bytes": _number(volume.get("value") if volume.get("metric") == "text_bytes" else None, 0),
        "sector": labels.get("sector", ""),
        "needs_legal_review": labels.get("needs_legal_review", ""),
        "review_reasons": reasons,
        "discovered_by": ";".join(discovered_by),
        "last_verified": isoformat(source.last_verified) or "",
        "last_error": source.last_error or "",
        "source_id": source.id,
    }
    for criterion in sorted(results):
        row[f"{criterion}.status"] = results[criterion].status.value
    record: dict[str, Any] = {
        "rank": position,
        "score": round(priority.score, 2),
        "tier": priority.tier,
        "uri": source.uri,
        "title": source.title,
        "kind": source.kind,
        "host": source.host,
        "source_id": source.id,
        "last_verified": isoformat(source.last_verified),
        "last_error": source.last_error,
        "discovered_by": discovered_by,
        "labels": labels,
        "gates": {
            gate: {
                "status": results[gate].status.value,
                "score": results[gate].score,
                "confidence": results[gate].confidence,
                "message": results[gate].message,
                "evidence": results[gate].evidence,
            }
            for gate in gates
            if gate in results
        },
        "criteria": {name: result.status.value for name, result in sorted(results.items())},
        "reasons": priority.reasons,
    }
    return Entry(row, record)


def describe_all(
    catalog: Catalog, priorities: Sequence[PriorityResult], gates: Sequence[str], start: int = 1
) -> list[Entry]:
    entries = []
    for position, priority in enumerate(priorities, start=start):
        entry = describe(catalog, priority, gates, position)
        if entry is not None:
            entries.append(entry)
    return entries


def write_csv(path: Path, entries: Sequence[Entry]) -> None:
    fields: list[str] = []
    for entry in entries:  # the criteria differ a little between sources: the union, in order of appearance
        fields += [key for key in entry.row if key not in fields]
    with replacing(path) as handle:
        writer = csv.DictWriter(handle, fieldnames=fields or ["rank", "uri"], restval="")
        writer.writeheader()
        for entry in entries:
            writer.writerow({key: _safe(value) for key, value in entry.row.items()})


def write_jsonl(path: Path, entries: Sequence[Entry]) -> None:
    with replacing(path) as handle:
        for entry in entries:
            handle.write(json.dumps(entry.record, ensure_ascii=False, sort_keys=True) + "\n")


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return lines


def _distribution(title: str, label: str, counter: Counter[str], limit: int = 12) -> list[str]:
    if not counter:
        return []
    rows = [(name or "(yok)", n) for name, n in counter.most_common(limit)]
    return ["", f"### {title}", "", *_table([label, "kaynak"], rows)]


@dataclass
class Written:
    """What the lists hold."""

    qualified: int = 0
    extra: int = 0
    review: int = 0
    files: list[Path] = field(default_factory=list)


def write_lists(catalog: Catalog, settings: Settings) -> Written:
    """Write the lists and the summary to ``settings.out_dir``."""
    out = settings.out_dir
    out.mkdir(parents=True, exist_ok=True)
    qualified, review = split_standing(catalog.best_priorities(), settings.gates)
    best = describe_all(catalog, qualified[: settings.target], settings.gates)
    extra = describe_all(catalog, qualified[settings.target :], settings.gates, start=settings.target + 1)
    to_review = describe_all(catalog, review, settings.gates)
    written = Written(qualified=len(best), extra=len(extra), review=len(to_review))

    for name, entries in (("qualified", best), ("qualified-extra", extra), ("review", to_review)):
        path = out / f"{name}.csv"
        if entries or name == "qualified":
            write_csv(path, entries)
            written.files.append(path)
        else:
            path.unlink(missing_ok=True)  # left from an earlier export, it would be out of date
    write_jsonl(out / "qualified.jsonl", best)
    with replacing(out / "summary.md") as handle:
        handle.write(render_summary(catalog, settings, best, written))
    written.files += [out / "qualified.jsonl", out / "summary.md"]
    return written


def count_cut_short(catalog: Catalog) -> int:
    """Sources whose last verification a temporary failure cut short (they are tried again later)."""
    with catalog.transaction() as db:
        row = db.execute("SELECT COUNT(*) FROM sources WHERE last_error LIKE ?", (TRANSIENT_PREFIX + "%",)).fetchone()
    return int(row[0])


def render_summary(catalog: Catalog, settings: Settings, best: Sequence[Entry], written: Written) -> str:
    counts = catalog.status_counts()
    priorities = catalog.priorities()
    found = written.qualified + written.extra
    verdict = "ulaşıldı" if written.qualified >= settings.target else "ulaşılamadı"
    gates = ", ".join(f"`{gate}`" for gate in settings.gates)
    lines = [
        f"# {settings.profile_name}: koşullara uyan kaynaklar",
        "",
        f"Hazırlanma zamanı: {isoformat(utcnow(), 'seconds')} · çalışma alanı: `{settings.workspace}`",
        "",
        f"**Hedefe {verdict}: {found} kaynak koşulların hepsine uyuyor (hedef {settings.target}).**",
        "",
        f"Bir kaynak, önceliklendirici onu elememişse ve şu koşulların hepsi `pass` ise uyar: {gates}. "
        "`warn` (insan incelemesi gerekir) ve `unknown` (karar verilemedi) uymak sayılmaz; "
        "bunlar `review.csv` dosyasındadır.",
        "",
        "## Dosyalar",
        "",
        f"* `qualified.csv`, `qualified.jsonl`: koşulların hepsine uyan en iyi {written.qualified} kaynak, puana göre. "
        "JSONL dosyası her koşulun durumunu, mesajını ve dayandığı kanıt kimliklerini içerir "
        "(`source-discovery sources show <adres>` tam açıklamayı verir).",
    ]
    if written.extra:
        lines.append(f"* `qualified-extra.csv`: hedefin ötesinde uyan {written.extra} kaynak daha.")
    lines += [
        f"* `review.csv`: hiçbir koşulu başarısız olmayan ama en az biri `warn` veya `unknown` olan {written.review} "
        "kaynak (insan incelemesi için aday; hedefe sayılmaz).",
        "",
        "## Durum",
        "",
        *_table(
            ["", "kaynak"],
            [
                ("doğrulanan", counts.get("verified", 0)),
                ("koşulların hepsine uyan", found),
                ("incelemeye aday", written.review),
                (
                    "elenen (bir koşulu başarısız ya da bir kural dışarıda bıraktı)",
                    sum(p.excluded for p in priorities.values()),
                ),
                ("geçici bir hatayla ulaşılamayan (bir gün sonra yeniden denenir)", count_cut_short(catalog)),
                ("doğrulanmayı bekleyen", counts.get("new", 0)),
                ("doğrulanamayan (hata; ayrılanlar dahil)", counts.get("error", 0)),
            ],
        ),
        "",
        "## Koşul başına sonuçlar (doğrulanan tüm kaynaklar)",
        "",
    ]
    statuses = ["pass", "warn", "fail", "unknown", "error"]
    per_gate: dict[str, Counter[str]] = {gate: Counter() for gate in settings.gates}
    for priority in priorities.values():
        for gate, status in gate_statuses(priority).items():
            if gate in per_gate:
                per_gate[gate][status] += 1
    lines += _table(["koşul", *statuses], [(gate, *(per_gate[gate][s] for s in statuses)) for gate in settings.gates])
    by_discoverer = Counter(name for entry in best for name in str(entry.row["discovered_by"]).split(";") if name)
    lines += _distribution("Keşfeden (listedeki kaynaklar)", "keşifçi", by_discoverer)
    lines += _distribution("Lisans", "lisans", Counter(str(entry.row["license"]) for entry in best))
    lines += _distribution("Tür", "tür", Counter(str(entry.row["kind"]) for entry in best))
    lines += _distribution("Sektör", "sektör", Counter(str(entry.row["sector"]) for entry in best))
    lines += [
        "",
        "## Uyarı",
        "",
        "Bulgular insan incelemesi için kanıttır, hukuki tavsiye değildir. Lisans, kullanım koşulu ve "
        "yapay zekâ ret sinyali tespiti sezgiseldir; resmî eserler (FSEK m.31), veritabanı hakları ve "
        "KVKK ayrıca değerlendirilmelidir. Kanıtlar çalışma alanındadır: `source-discovery evidence verify`.",
        "",
    ]
    return "\n".join(lines)


# -- the collector ----------------------------------------------------------------------------------
def stamp_log(message: str) -> None:
    """Print a line with the time; never fails (the terminal may be gone)."""
    with contextlib.suppress(OSError, ValueError):
        print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


class Collector:
    def __init__(
        self,
        engine: Engine,
        settings: Settings,
        *,
        log: Callable[[str], None] = stamp_log,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        disk_free: Callable[[], int] | None = None,
        busy: Callable[[], bool] | None = None,
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.log = log
        self.sleep = sleep
        self.clock = clock
        self.disk_free = disk_free or (lambda: shutil.disk_usage(settings.workspace).free)
        self.busy = busy or (lambda: run_lock_held(settings.workspace))
        self.started = clock()
        self.qualified = 0
        self.review = 0
        self.outages = 0

    # what is kept between runs: how often a source failed to verify, which discoveries completed
    def _state(self) -> dict[str, Any]:
        try:
            data = json.loads((self.settings.workspace / STATE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, state: dict[str, Any]) -> None:
        path = self.settings.workspace / STATE_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with replacing(path) as handle:
            handle.write(json.dumps(state, indent=1, sort_keys=True))

    @staticmethod
    def _section(state: dict[str, Any], name: str) -> dict[str, Any]:
        value = state.get(name)
        if not isinstance(value, dict):
            value = state[name] = {}
        return value

    # counting
    def refresh(self) -> dict[str, int]:
        with Catalog(self.settings.catalog_path) as catalog:
            qualified, review = split_standing(catalog.best_priorities(), self.settings.gates)
            counts = catalog.status_counts()
        self.qualified, self.review = len(qualified), len(review)
        return counts

    def reached(self) -> bool:
        return self.qualified >= self.settings.target

    def has_pending(self) -> bool:
        """Whether the next verification would pick a source (as ``select_for_verification`` does)."""
        now = utcnow()
        with Catalog(self.settings.catalog_path) as catalog:
            due = catalog.sources(
                verified_before=now - timedelta(seconds=self.settings.reverify_after),
                retry_before=now - timedelta(seconds=self.settings.retry_errors_after),
                limit=1,
            )
        return bool(due)

    def line(self, counts: dict[str, int], *, round_number: int | None = None, gained: int | None = None) -> str:
        target = self.settings.target
        parts = [f"tur {round_number}"] if round_number is not None else []
        parts += [
            f"doğrulanan {counts.get('verified', 0)}",
            f"uygun {self.qualified}/{target} (%{100 * self.qualified // target})",
            f"incelemeye aday {self.review}",
            f"bekleyen {counts.get('new', 0)}",
            f"hata {counts.get('error', 0)}",
        ]
        if gained is not None:
            parts.append(f"bu turda {gained:+d} uygun")
        return " · ".join(parts)

    # limits
    def check_budget(self, rounds: int) -> None:
        settings = self.settings
        if settings.max_rounds is not None and rounds >= settings.max_rounds:
            raise BudgetExhausted(f"tur sınırına ({settings.max_rounds}) ulaşıldı")
        if settings.max_seconds is not None and self.clock() - self.started >= settings.max_seconds:
            raise BudgetExhausted("süre sınırına ulaşıldı")
        free = self.disk_free()
        if free < settings.min_free_bytes:
            raise BudgetExhausted(
                f"diskte yer azaldı ({free / 1024**3:.1f} GB boş; en az {settings.min_free_bytes / 1024**3:.1f} GB "
                "isteniyor). Yer açıp betiği yeniden çalıştırın"
            )

    def wait_for_workspace(self) -> None:
        """Wait while another source-discovery run holds the workspace (the systemd timer's, one by hand)."""
        waited = 0.0
        while self.busy():
            if waited >= self.settings.busy_timeout:
                raise EngineFailed(f"çalışma alanı {waited / 3600:.1f} saattir başka bir çalıştırmanın elinde")
            if waited == 0:
                self.log("çalışma alanını başka bir source-discovery çalıştırması kullanıyor; bitmesi bekleniyor")
            self.sleep(60)
            waited += 60

    # steps
    def step(self, label: str, call: Callable[[], Outcome]) -> Outcome:
        """A command, tried up to three times (a network failure, a busy workspace, a killed process)."""
        attempts = 3
        for attempt in range(1, attempts + 1):
            self.wait_for_workspace()
            outcome = call()
            if outcome.returncode == 0:
                return outcome
            if outcome.returncode == EXIT_USAGE:
                raise EngineFailed(f"{label}: yapılandırma hatası (çıkış kodu 2); yukarıdaki iletiye bakın")
            if outcome.returncode < 0:
                name = signal.Signals(-outcome.returncode).name
                hint = " (bellek yetmemiş olabilir: --set verification.concurrency=2)" if name == "SIGKILL" else ""
                self.log(f"{label}: komut {name} ile sonlandırıldı{hint}, deneme {attempt}/{attempts}")
            else:
                self.log(f"{label} başarısız oldu (çıkış kodu {outcome.returncode}), deneme {attempt}/{attempts}")
            if attempt < attempts:
                self.sleep(30 * attempt)
        raise EngineFailed(f"{label} {attempts} denemede de başarısız oldu; yukarıdaki iletilere bakın")

    def discover(self, wave: Sequence[str]) -> None:
        settings = self.settings
        done = self._section(self._state(), "discovered")
        todo = [
            name
            for name in wave
            if settings.rediscover
            or name in settings.always_discover
            or not settings.discoverer_keys.get(name)
            or done.get(name) != settings.discoverer_keys[name]
        ]
        skipped = [name for name in wave if name not in todo]
        if skipped:
            self.log(
                f"  daha önce tamamlanan keşif atlandı: {', '.join(skipped)} "
                "(yeniden yapmak için --rediscover AD, hepsi için --rediscover)"
            )
        if not todo:
            return
        # A discoverer that failed at the last start too (a site unreachable from this machine) is
        # tried once, not waited for: it is tried again at the next start.
        failing_before = set(self._section(self._state(), "failing"))
        given_up: list[str] = []
        for attempt in range(1, 4):
            outcome = self.step("keşif", lambda names=tuple(todo): self.engine.discover(names))
            info = outcome.stats.get("discover") or {}
            errors = [str(error) for error in info.get("errors") or []]
            failed = [name for name in todo if any(error.startswith(f"{name}: ") for error in errors)]
            self.log(f"  keşif: {info.get('emitted', 0)} aday, {info.get('new', 0)} yeni, {len(errors)} hata")
            if len(todo) > 1:
                self.log_by_discoverer(todo, info.get("by_discoverer") or {}, failed)
            for error in errors[:5]:
                self.log(f"    ! {error[:200]}")
            self.mark_discovered([name for name in todo if name not in failed])
            for name in failed:
                if name in failing_before:
                    given_up.append(name)
                    self.log(
                        f"  {name}: önceki başlatmada da hata verdi, beklemeden geçiliyor (bir sonraki "
                        f"başlatmada yeniden denenir; kapatmak için --set discovery.discoverers.{name}.enabled=false)"
                    )
            todo = [name for name in failed if name not in failing_before]
            if not todo or attempt == 3:
                break
            self.log(f"  {', '.join(todo)}: {60 * attempt} saniye sonra yeniden deneniyor")
            self.sleep(60 * attempt)
        still = [*given_up, *todo]
        if still:
            self.mark_failing(still)
            self.log(f"  hâlâ hata veren keşifçiler (betik yeniden çalıştırılınca yeniden denenir): {', '.join(still)}")

    def log_by_discoverer(self, names: Sequence[str], counts: dict[str, Any], failed: Sequence[str]) -> None:
        for name in names:
            mine = counts.get(name) if isinstance(counts.get(name), dict) else {}
            notes = [note for note, on in (("hata", name in failed), ("bütçe doldu", mine.get("budget_reached"))) if on]
            self.log(
                f"    {name}: {mine.get('emitted', 0)} aday, {mine.get('new', 0)} yeni"
                + (f" ({', '.join(notes)})" if notes else "")
            )

    def mark_discovered(self, names: Sequence[str]) -> None:
        keys = {name: self.settings.discoverer_keys[name] for name in names if self.settings.discoverer_keys.get(name)}
        state = self._state()
        failing = self._section(state, "failing")
        cleared = [name for name in names if name in failing]
        if keys or cleared:
            self._section(state, "discovered").update(keys)
            for name in cleared:
                del failing[name]
            self._save_state(state)

    def mark_failing(self, names: Sequence[str]) -> None:
        """Remember the discoverers that still fail at the end of a start (``failing``: when they last did)."""
        state = self._state()
        self._section(state, "failing").update({name: isoformat(utcnow()) for name in names})
        self._save_state(state)

    def park_failed(self, failures: Sequence[str]) -> None:
        """Set aside the sources that failed to verify a second time (see the module docstring).

        The run record lists at most 50 failures a round: the others are counted when they fail again.
        """
        state = self._state()
        attempts = self._section(state, "attempts")
        with Catalog(self.settings.catalog_path) as catalog:
            for source in catalog.sources(status="error", unverified_only=True):
                if not any(failure.startswith(f"{source.uri}: ") for failure in failures):
                    continue
                attempts[source.id] = int(attempts.get(source.id, 0)) + 1
                if attempts[source.id] >= self.settings.park_after:
                    catalog.update_source_status(source.id, last_verified=utcnow())
                    self.log(f"  ayrıldı ({attempts[source.id]} kez doğrulanamadı): {source.uri}: {source.last_error}")
        self._save_state(state)

    def cut_short_since(self, started: datetime) -> list[tuple[str, str]]:
        """``(id, host)`` of the sources whose verification since *started* a temporary failure cut short."""
        with Catalog(self.settings.catalog_path) as catalog, catalog.transaction() as db:
            rows = db.execute(
                "SELECT id, host FROM sources WHERE last_error LIKE ? AND last_verified >= ?",
                (TRANSIENT_PREFIX + "%", isoformat(started)),
            ).fetchall()
        return [(row[0], row[1]) for row in rows]

    def undo(self, ids: Sequence[str]) -> None:
        """Make sources due for verification again, as if they had not been verified."""
        with Catalog(self.settings.catalog_path) as catalog, catalog.transaction() as db:
            db.executemany("UPDATE sources SET last_verified = NULL WHERE id = ?", [(i,) for i in ids])

    def outage(self, started: datetime, verified: int) -> bool:
        """Whether the round could reach almost none of its sources: then it is undone, after a wait."""
        cut = self.cut_short_since(started)
        if verified < OUTAGE_MIN_SOURCES or len(cut) < max(OUTAGE_MIN_SOURCES, OUTAGE_SHARE * verified):
            self.outages = 0
            return False
        self.undo([source_id for source_id, _ in cut])
        hosts = Counter(host for _, host in cut)
        where = ", ".join(f"{host} ({n})" for host, n in hosts.most_common(3))
        if self.outages >= len(OUTAGE_PAUSES):
            raise EngineFailed(
                f"kaynaklara art arda {self.outages + 1} turdur ulaşılamıyor ({where}). Ağ bağlantısını ve "
                "platformların durumunu denetleyip betiği yeniden çalıştırın: kaldığı yerden devam eder"
            )
        pause = OUTAGE_PAUSES[self.outages]
        self.outages += 1
        self.log(
            f"  bu turdaki {verified} kaynağın {len(cut)} tanesine geçici bir hatayla ulaşılamadı ({where}); "
            f"ağ ya da platform sorunu olabilir. Tur geri alındı, {pause // 60} dakika sonra yeniden denenecek"
        )
        self.sleep(pause)
        return True

    def verify_wave(self, rounds: int) -> int:
        """Verify in rounds until the target is reached or nothing is left; returns the rounds done so far."""
        idle = 0
        while not self.reached() and self.has_pending():
            self.check_budget(rounds)
            rounds += 1
            before = self.qualified
            started = utcnow()
            outcome = self.step("doğrulama", lambda: self.engine.verify(self.settings.batch))
            verify = outcome.stats.get("verify") or {}
            verified, errors = int(verify.get("verified") or 0), int(verify.get("errors") or 0)
            if errors:
                self.park_failed([str(failure) for failure in verify.get("failures") or []])
            if self.outage(started, verified):
                continue
            counts = self.refresh()
            self.log(self.line(counts, round_number=rounds, gained=self.qualified - before))
            if not (verified or errors):
                self.log("  bu turda doğrulanacak kaynak seçilmedi; dalga bitirildi")
                break
            idle = 0 if verified else idle + 1
            if idle >= MAX_IDLE_ROUNDS:
                self.log(f"  art arda {idle} turda hiçbir kaynak doğrulanamadı; dalga bitirildi")
                break
        return rounds

    def rejudge(self, counts: dict[str, int]) -> None:
        """Judge what was verified again when the profile or the engine changed since the last start."""
        key = self.settings.judging_key
        if not key or self._state().get("judged") == key:
            return
        verified = counts.get("verified", 0)
        if verified:
            before, review = self.qualified, self.review
            self.log(
                f"koşullar ya da source-discovery değişti: doğrulanmış {verified} kaynak saklı kanıtlarıyla "
                "yeniden değerlendiriliyor (sayfalar yeniden indirilmez)"
            )
            self.step("yeniden değerlendirme", self.engine.rescore)
            self.refresh()
            self.log(
                f"  yeniden değerlendirildi: uygun {before} → {self.qualified}, "
                f"incelemeye aday {review} → {self.review}"
            )
        state = self._state()
        state["judged"] = key
        self._save_state(state)

    def collect(self) -> int:
        settings = self.settings
        self.log(f"hedef: {settings.target} kaynak · koşullar (hepsi pass olmalı): {', '.join(settings.gates)}")
        counts = self.refresh()
        self.log("başlangıç: " + self.line(counts))
        self.rejudge(counts)
        rounds = 0
        for index, wave in enumerate(settings.waves, start=1):
            if self.reached():
                break
            self.check_budget(rounds)
            self.log(f"dalga {index}/{len(settings.waves)}: {', '.join(wave)}")
            self.discover(wave)
            self.refresh()
            rounds = self.verify_wave(rounds)
        if not settings.waves:  # no discoverer to run: what was discovered before is verified
            rounds = self.verify_wave(rounds)
        counts = self.refresh()
        if self.reached():
            self.log(f"HEDEFE ULAŞILDI: {self.line(counts)}")
            return EXIT_OK
        self.log(f"hedefe ulaşılamadı: {self.line(counts)}")
        return EXIT_SHORT

    def export(self) -> Written | None:
        try:
            with Catalog(self.settings.catalog_path) as catalog:
                written = write_lists(catalog, self.settings)
        except (OSError, sqlite3.Error, SourceDiscoveryError) as exc:
            self.log(f"listeler yazılamadı: {exc}")
            return None
        self.log(
            f"listeler yazıldı: {self.settings.out_dir} ({written.qualified + written.extra} uygun, "
            f"{written.review} incelemeye aday)"
        )
        return written

    def guarded(self, call: Callable[[], int]) -> int:
        """*call*'s exit code, or that of what stopped it (which is logged)."""
        try:
            return call()
        except KeyboardInterrupt:
            self.log("durduruldu (Ctrl-C); aynı komutla kaldığı yerden devam edilebilir")
            return EXIT_INTERRUPTED
        except Terminated as stop:
            self.log(f"durduruldu ({stop.name}); aynı komutla kaldığı yerden devam edilebilir")
            return 128 + stop.signum
        except BudgetExhausted as exc:
            self.log(f"durduruldu: {exc}; aynı komutla kaldığı yerden devam edilebilir")
            return EXIT_SHORT
        except EngineFailed as exc:
            self.log(f"hata: {exc}")
            return EXIT_FAILED
        except Exception as exc:  # a bug, a full disk, a broken database: the lists are still written
            self.log(f"beklenmeyen hata: {type(exc).__name__}: {exc}")
            for text in traceback.format_exc().rstrip().splitlines():
                self.log(f"    {text}")
            return EXIT_FAILED

    def write_report(self) -> int:
        self.wait_for_workspace()
        outcome = self.engine.report(self.settings.target)
        self.log("source-discovery raporu yazıldı" if outcome.returncode == 0 else "rapor yazılamadı")
        return EXIT_OK

    def run(self) -> int:
        state = self._state()
        if state.get("target") != self.settings.target:
            state["target"] = self.settings.target  # --status and --export-only count against it later
            self._save_state(state)
        code = self.guarded(self.collect)
        written = self.export()
        if written is None and code in (EXIT_OK, EXIT_SHORT):
            return EXIT_FAILED
        if self.settings.report and code in (EXIT_OK, EXIT_SHORT):
            stopped = self.guarded(self.write_report)
            code = stopped if stopped != EXIT_OK else code
        return code


# -- command line -----------------------------------------------------------------------------------
def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="collect_qualified.py",
        description="Profilin tüm koşullarına uyan kaynaklar bulunana kadar source-discovery'yi çalıştırır.",
    )
    parser.add_argument("-p", "--profile", default=os.environ.get("SD_PROFILE"), help="profil adı veya yolu")
    parser.add_argument("-w", "--workspace", default=os.environ.get("SD_WORKSPACE"), help="çalışma alanı dizini")
    parser.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument(
        "--target",
        type=int,
        default=None,
        help=f"koşullara uyması istenen kaynak sayısı (verilmezse bu çalışma alanında son verilen, o da yoksa "
        f"{DEFAULT_TARGET})",
    )
    parser.add_argument("--out", help="listelerin yazılacağı dizin (<çalışma alanı>/collected)")
    parser.add_argument("--wave", action="append", metavar="A,B", help="bir dalganın keşifçileri (tekrarlanabilir)")
    parser.add_argument("--gate", action="append", metavar="CRITERION", help="uyulacak koşul (varsayılan: gate'ler)")
    parser.add_argument("--batch", type=int, help="bir turda doğrulanan kaynak (profilin verification.max_sources)")
    parser.add_argument("--max-rounds", type=int, help="en çok bu kadar doğrulama turu")
    parser.add_argument("--max-hours", type=float, help="en çok bu kadar saat çalış")
    parser.add_argument("--min-free-gb", type=float, default=2.0, help="diskte bundan az yer kalınca dur (2)")
    parser.add_argument(
        "--rediscover",
        nargs="*",
        metavar="KEŞİFÇİ",
        help="tamamlanmış keşifleri de yeniden yap: adı verilenleri, ad verilmezse hepsini",
    )
    parser.add_argument("--report", action="store_true", help="sonunda source-discovery raporlarını da yaz")
    parser.add_argument("--status", action="store_true", help="sayıları yaz ve çık")
    parser.add_argument("--export-only", action="store_true", help="yalnızca listeleri yaz (ağ kullanılmaz)")
    args = parser.parse_args(argv)
    for name, value in (("--target", args.target), ("--batch", args.batch), ("--max-rounds", args.max_rounds)):
        if value is not None and value < 1:
            parser.error(f"{name} en az 1 olmalı")
    if args.max_hours is not None and args.max_hours <= 0:
        parser.error("--max-hours sıfırdan büyük olmalı")
    if args.min_free_gb < 0:
        parser.error("--min-free-gb eksi olamaz")
    return args


def waves_of(profile: Any, requested: Sequence[str] | None) -> list[list[str]]:
    """The waves to run: ``--wave``, else ``vars.collect_waves``, else all discoverers in one wave."""
    known = {d.instance_id: d.enabled for d in profile.discovery.discoverers}
    from_profile = not requested
    if requested:
        waves = [[name.strip() for name in item.split(",") if name.strip()] for item in requested]
        if not all(waves):
            raise ConfigError("--wave boş olamaz")
    else:
        configured = profile.vars.get("collect_waves")
        waves = (
            [[str(name) for name in (wave if isinstance(wave, list) else [wave])] for wave in configured]
            if isinstance(configured, list)
            else []
        )
    for wave in waves:
        for name in wave:
            if name not in known:
                raise ConfigError(f"keşifçi yok: {name!r} (profildekiler: {', '.join(sorted(known))})")
            if requested and not known[name]:
                raise ConfigError(
                    f"keşifçi profilde kapalı: {name!r} (açmak için --set discovery.discoverers.{name}.enabled=true)"
                )
    # A discoverer the profile switches off stays off, whatever its waves say.
    waves = [wave for wave in ([name for name in wave if known[name]] for wave in waves) if wave]
    if from_profile:
        # One that was switched on (--set …enabled=true) but is in no wave is not forgotten: it comes last.
        named = {name for wave in waves for name in wave}
        last = [name for name, enabled in known.items() if enabled and name not in named]
        waves = [*waves, last] if waves and last else waves or [last]
    return [wave for wave in waves if wave]


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _file_digests(params: Any, base_dir: Path) -> dict[str, str]:
    """The content digest of each file a discoverer's settings name (a seed list that was added to)."""
    digests = {}
    for value in _strings(params):
        if not value or len(value) > 1024 or "\n" in value or "://" in value:
            continue
        with contextlib.suppress(OSError, ValueError):
            path = Path(value).expanduser()
            for candidate in (path,) if path.is_absolute() else (base_dir / path, Path.cwd() / path):
                if candidate.is_file():
                    digests[value] = hashlib.sha256(candidate.read_bytes()).hexdigest()
                    break
    return digests


def discoverer_keys(profile: Any, base_dir: Path) -> dict[str, str]:
    """A digest of each discoverer's settings, of the files they name, and of the budget they share."""
    keys = {}
    for item in profile.discovery.discoverers:
        settings = item.model_dump(mode="json")
        files = _file_digests(settings.get("params"), base_dir)
        text = json.dumps([settings, files, profile.discovery.max_candidates], sort_keys=True, default=str)
        keys[item.instance_id] = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return keys


def engine_digest(package: Path | None = None) -> str:
    """A digest of the code and built-in data of the source-discovery that runs."""
    root = package or Path(source_discovery.__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.suffix in ENGINE_SUFFIXES and "__pycache__" not in path.parts and path.is_file():
            digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def judging_key(loaded: Any, package: Path | None = None) -> str:
    """A digest of what judges the sources: the profile, the data files it names, and the engine.

    It changes with a ``git pull`` that brings new criteria or licence knowledge, an edited
    profile or another ``--set``: what was verified before is then judged again.
    """
    data = _file_digests(loaded.profile.data.model_dump(mode="json"), loaded.base_dir)
    text = json.dumps([loaded.digest, data, engine_digest(package)], sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def saved_target(workspace: Path) -> int | None:
    """The --target of the last start in *workspace*, so that --status counts against it too."""
    try:
        data = json.loads((workspace / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    target = data.get("target") if isinstance(data, dict) else None
    return target if isinstance(target, int) and not isinstance(target, bool) and target > 0 else None


def build_settings(args: argparse.Namespace) -> Settings:
    loaded = load_profile(args.profile, overrides=args.overrides)
    profile = loaded.profile
    gates = list(args.gate or profile.prioritization.prioritizer.params.get("gates") or [])
    if not gates:
        raise ConfigError("profilin gate'i yok; --gate ile koşulları verin")
    enabled = {c.instance_id for c in profile.enabled_criteria()}
    missing = [gate for gate in gates if gate not in enabled]
    if missing:
        raise ConfigError(f"koşul olarak verilen kriter(ler) profilde kapalı veya yok: {', '.join(missing)}")
    workspace = resolve_workspace(args.workspace, profile.workspace)
    waves = waves_of(profile, args.wave)
    # --rediscover alone: every discoverer; with names: those only (a misspelt one would be no rediscovery).
    named = set(args.rediscover or [])
    unknown = sorted(named - {name for wave in waves for name in wave})
    if unknown:
        raise ConfigError(
            f"--rediscover: dalgalarda olmayan keşifçi(ler): {', '.join(unknown)} "
            f"(dalgalardakiler: {', '.join(name for wave in waves for name in wave)})"
        )
    return Settings(
        workspace=workspace,
        out_dir=Path(args.out).expanduser().resolve() if args.out else workspace / "collected",
        gates=gates,
        target=args.target or saved_target(workspace) or DEFAULT_TARGET,
        waves=waves,
        batch=args.batch or profile.verification.max_sources,
        profile_name=profile.name,
        reverify_after=profile.verification.reverify_after,
        retry_errors_after=profile.verification.retry_errors_after,
        max_rounds=args.max_rounds,
        max_seconds=args.max_hours * 3600 if args.max_hours else None,
        report=args.report,
        min_free_bytes=int(args.min_free_gb * 1024**3),
        rediscover=args.rediscover == [],
        discoverer_keys=discoverer_keys(profile, loaded.base_dir),
        always_discover=named
        | {d.instance_id for d in profile.discovery.discoverers if (d.plugin or d.id) == "outlinks"},
        judging_key=judging_key(loaded),
    )


@contextlib.contextmanager
def exclusive(workspace: Path) -> Iterator[None]:
    """Keep a second collector from running on the same workspace."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        yield
        return
    workspace.mkdir(parents=True, exist_ok=True)
    with open(workspace / LOCK_FILE, "a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigError(f"bu çalışma alanında başka bir toplayıcı çalışıyor: {workspace}") from None
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _on_stop_signal(signum: int, frame: Any) -> None:
    signal.signal(signum, signal.SIG_DFL)  # the same signal again ends the process at once
    raise Terminated(signum)


@contextlib.contextmanager
def stop_signals() -> Iterator[None]:
    """SIGTERM, and SIGHUP unless it is ignored (``nohup``), stop the collection in order."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous: dict[int, Any] = {}
    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None and signal.getsignal(signum) is not signal.SIG_IGN:
            previous[signum] = signal.signal(signum, _on_stop_signal)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def cli_engine(args: argparse.Namespace, settings: Settings) -> CliEngine:
    started = time.monotonic()

    def heartbeat() -> None:  # a report on a long step; whatever goes wrong here must not stop the step
        try:
            counts = count_by_status(settings.catalog_path)
        except (OSError, sqlite3.Error):
            return
        minutes = (time.monotonic() - started) / 60
        stamp_log(
            f"  çalışıyor ({minutes:.0f}. dakika): doğrulanan {counts.get('verified', 0)}, "
            f"bekleyen {counts.get('new', 0)}"
        )

    # A round verifies at most verification.max_sources sources: --batch sets it for the commands.
    overrides = [*args.overrides, f"verification.max_sources={settings.batch}"]
    return CliEngine(profile=args.profile, workspace=settings.workspace, overrides=overrides, heartbeat=heartbeat)


def main(argv: Sequence[str] | None = None, *, engine: Engine | None = None) -> int:
    args = parse_args(argv)
    try:
        settings = build_settings(args)
        if args.status or args.export_only:
            if not settings.catalog_path.exists():
                print(f"bu çalışma alanında henüz katalog yok: {settings.workspace}")
                return EXIT_SHORT
            collector = Collector(NoEngine(), settings)
            print(collector.line(collector.refresh()))
            if args.export_only and collector.export() is None:
                return EXIT_FAILED
            return EXIT_OK if collector.reached() else EXIT_SHORT
        if not os.environ.get("SD_CONTACT"):
            stamp_log("uyarı: SD_CONTACT tanımlı değil; sitelere iletişim adresiniz User-Agent'ta gitmez (önerilir)")
        with exclusive(settings.workspace), stop_signals():
            collector = Collector(engine if engine is not None else cli_engine(args, settings), settings)
            try:
                return collector.run()
            except KeyboardInterrupt:  # a second Ctrl-C while the lists were written
                return EXIT_INTERRUPTED
            except Terminated as stop:
                return 128 + stop.signum
    except (ConfigError, SourceDiscoveryError) as exc:
        print(f"yapılandırma hatası: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
