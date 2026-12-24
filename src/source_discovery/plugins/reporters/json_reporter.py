"""JSON and JSON Lines reporters."""

from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

from source_discovery.core.plugin import Params
from source_discovery.reporting.base import ReportData, Reporter


class JsonParams(Params):
    filename: str = "report.json"
    include_evidence_data: bool = False
    indent: int | None = 2


class JsonReporter(Reporter):
    """Writes the whole report (header, criteria, rows) as one JSON document."""

    name: ClassVar[str] = "json"
    version: ClassVar[str] = "1.0.0"
    Params = JsonParams
    params: JsonParams

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        path = output_dir / self.params.filename
        data = report.to_dict(include_evidence_data=self.params.include_evidence_data)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=self.params.indent, sort_keys=False) + "\n", encoding="utf-8"
        )
        return [path]


class JsonLinesParams(Params):
    filename: str = "sources.jsonl"
    include_evidence_data: bool = False


class JsonLinesReporter(Reporter):
    """Writes one JSON object per source, ranked order."""

    name: ClassVar[str] = "jsonl"
    version: ClassVar[str] = "1.0.0"
    Params = JsonLinesParams
    params: JsonLinesParams

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        path = output_dir / self.params.filename
        with path.open("w", encoding="utf-8") as handle:
            for row in report.rows:
                record = row.to_dict(include_evidence_data=self.params.include_evidence_data)
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return [path]
