"""CSV reporter: one flat row per source."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, ClassVar

from source_discovery.core.plugin import Params
from source_discovery.reporting.base import ReportData, Reporter

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe(value: Any) -> Any:
    """Neutralise spreadsheet formula injection in untrusted text cells."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


class CsvParams(Params):
    filename: str = "sources.csv"
    delimiter: str = ","
    include_labels: bool = True
    sanitize_formulas: bool = True


class CsvReporter(Reporter):
    """Writes ``sources.csv`` with scores, criterion statuses and labels."""

    name: ClassVar[str] = "csv"
    version: ClassVar[str] = "1.0.0"
    Params = CsvParams
    params: CsvParams

    def needs_evidence_data(self) -> bool:
        return False

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        path = output_dir / self.params.filename
        labels = report.label_names() if self.params.include_labels else []
        records = [row.flat(report.criteria, labels) for row in report.rows]
        fields: list[str] = []
        for record in records:
            for key in record:
                if key not in fields:
                    fields.append(key)
        if not fields:
            fields = ["rank", "score", "tier", "excluded", "uri", "title", "kind", "host", "status"]
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, delimiter=self.params.delimiter, extrasaction="ignore")
            writer.writeheader()
            for record in records:
                if self.params.sanitize_formulas:
                    record = {k: _safe(v) for k, v in record.items()}
                writer.writerow(record)
        return [path]
