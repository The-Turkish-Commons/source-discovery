"""Reporting layer interfaces and the report data model."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, overload

from source_discovery.core.hashing import to_jsonable
from source_discovery.core.models import (
    CriterionResult,
    Evidence,
    Label,
    PriorityResult,
    Provenance,
    RunInfo,
    Source,
    isoformat,
)
from source_discovery.core.plugin import Plugin, PluginKind

__all__ = ["ReportData", "ReportRow", "ReportRows", "Reporter"]


@dataclass
class ReportRow:
    source: Source
    priority: PriorityResult | None = None
    results: dict[str, CriterionResult] = field(default_factory=dict)
    labels: dict[str, Label] = field(default_factory=dict)
    evidence: dict[str, Evidence] = field(default_factory=dict)
    discoveries: list[Provenance] = field(default_factory=list)

    @property
    def score(self) -> float | None:
        return self.priority.score if self.priority else None

    def evidence_index(self) -> dict[str, dict[str, Any]]:
        return {
            kind: {
                "id": ev.id,
                "digest": ev.digest,
                "method": ev.method,
                "confidence": ev.confidence,
                "subject": ev.subject,
                "retrieved_at": isoformat(ev.retrieved_at),
                "artifacts": [a.sha256 for a in ev.artifacts],
            }
            for kind, ev in sorted(self.evidence.items())
        }

    def to_dict(self, *, include_evidence_data: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source": self.source.model_dump(mode="json"),
            "priority": self.priority.model_dump(mode="json") if self.priority else None,
            "criteria": {k: r.model_dump(mode="json") for k, r in self.results.items()},
            "labels": {k: lab.model_dump(mode="json") for k, lab in self.labels.items()},
            "evidence": self.evidence_index(),
            "discoveries": [p.model_dump(mode="json") for p in self.discoveries],
        }
        if include_evidence_data:
            for kind, ev in self.evidence.items():
                data["evidence"][kind]["data"] = to_jsonable(ev.data)
        return data

    def flat(self, criteria: list[str], label_names: list[str]) -> dict[str, Any]:
        """One flat record (for CSV and tables)."""
        priority = self.priority
        record: dict[str, Any] = {
            "rank": priority.rank if priority else None,
            "score": round(priority.score, 2) if priority else None,
            "tier": priority.tier if priority else None,
            "excluded": priority.excluded if priority else None,
            "uri": self.source.uri,
            "title": self.source.title or "",
            "kind": self.source.kind,
            "host": self.source.host,
            "status": self.source.status,
            "discovered_by": ";".join(sorted({p.discoverer for p in self.discoveries})),
            "last_verified": isoformat(self.source.last_verified),
            "source_id": self.source.id,
        }
        for criterion in criteria:
            result = self.results.get(criterion)
            record[f"{criterion}.status"] = result.status.value if result else ""
            record[f"{criterion}.score"] = round(result.score, 3) if result and result.score is not None else ""
        for name in label_names:
            label = self.labels.get(name)
            value = label.value if label else ""
            record[f"label.{name}"] = ";".join(map(str, value)) if isinstance(value, list) else value
        record["reasons"] = "; ".join(priority.reasons) if priority else ""
        return record


class ReportRows(Sequence[ReportRow]):
    """The rows of a report, read when they are used.

    A report of a large catalog does not fit in memory. So the rows are not held: each pass
    over them, and each row taken by index, reads them again through ``load``, a batch of
    ids at a time. A slice is rows of this kind too. ``load`` leaves out the sources that
    are no longer in the catalog.
    """

    def __init__(self, ids: Sequence[str], load: Callable[[list[str]], list[ReportRow]], *, batch: int = 100) -> None:
        self._ids = ids
        self._load = load
        self._batch = batch

    def __len__(self) -> int:
        return len(self._ids)

    @overload
    def __getitem__(self, index: int) -> ReportRow: ...

    @overload
    def __getitem__(self, index: slice) -> ReportRows: ...

    def __getitem__(self, index: int | slice) -> ReportRow | ReportRows:
        if isinstance(index, slice):
            return ReportRows(self._ids[index], self._load, batch=self._batch)
        source_id = self._ids[index]
        rows = self._load([source_id])
        if not rows:
            raise LookupError(f"source {source_id} is no longer in the catalog")
        return rows[0]

    def __iter__(self) -> Iterator[ReportRow]:
        for start in range(0, len(self._ids), self._batch):
            yield from self._load(list(self._ids[start : start + self._batch]))


@dataclass
class ReportData:
    title: str
    generated_at: dt.datetime
    version: str
    profile: str
    profile_digest: str
    run: RunInfo | None
    criteria: list[str]
    rows: Sequence[ReportRow]
    criteria_descriptions: dict[str, str] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)
    labels: list[str] | None = None
    """The names of the rows' labels, when they are known without reading the rows."""
    counts: dict[str, Any] | None = None
    """What ``summary()`` returns, when it is known without reading the rows."""

    def label_names(self) -> list[str]:
        if self.labels is not None:
            return list(self.labels)
        names: set[str] = set()
        for row in self.rows:
            names.update(row.labels)
        return sorted(names)

    def summary(self) -> dict[str, Any]:
        """Rows in all, ranked, excluded and not prioritised, and the ranked rows by tier."""
        if self.counts is not None:
            return {**self.counts, "tiers": dict(self.counts["tiers"])}
        counts: dict[str, Any] = {"total": 0, "ranked": 0, "excluded": 0, "unscored": 0, "tiers": {}}
        for row in self.rows:
            counts["total"] += 1
            priority = row.priority
            if priority is None:
                counts["unscored"] += 1
            elif priority.excluded:
                counts["excluded"] += 1
            else:
                counts["ranked"] += 1
                if priority.tier:
                    counts["tiers"][priority.tier] = counts["tiers"].get(priority.tier, 0) + 1
        counts["tiers"] = dict(sorted(counts["tiers"].items()))
        return counts

    def header(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "generated_at": isoformat(self.generated_at),
            "generator": f"source-discovery {self.version}",
            "profile": self.profile,
            "profile_digest": self.profile_digest,
            "run": self.run.model_dump(mode="json") if self.run else None,
            "criteria": list(self.criteria),
            "criteria_descriptions": dict(self.criteria_descriptions),
            "stats": to_jsonable(self.stats),
            "sources": len(self.rows),
        }

    def to_dict(self, *, include_evidence_data: bool = False) -> dict[str, Any]:
        data = self.header()
        data["rows"] = [r.to_dict(include_evidence_data=include_evidence_data) for r in self.rows]
        return data


class Reporter(Plugin):
    """Writes a report. Must not change any state."""

    kind: ClassVar[PluginKind] = PluginKind.REPORTER

    def needs_evidence_data(self) -> bool:
        """Whether this reporter reads the data of the rows' evidence (``row.evidence[kind].data``).

        Rows carry their evidence without its data unless a reporter needs it: that data was
        most of a report's memory. A reporter that does not override this gets it.
        """
        return True

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:  # pragma: no cover
        raise NotImplementedError
