"""Reporting layer interfaces and the report data model."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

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

__all__ = ["ReportData", "ReportRow", "Reporter"]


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


@dataclass
class ReportData:
    title: str
    generated_at: dt.datetime
    version: str
    profile: str
    profile_digest: str
    run: RunInfo | None
    criteria: list[str]
    rows: list[ReportRow]
    criteria_descriptions: dict[str, str] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)

    def label_names(self) -> list[str]:
        names: set[str] = set()
        for row in self.rows:
            names.update(row.labels)
        return sorted(names)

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
