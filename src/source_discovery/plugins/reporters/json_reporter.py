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

    def needs_evidence_data(self) -> bool:
        return self.params.include_evidence_data

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        """Write the header, then the rows one at a time: the same document as one ``json.dumps``
        of :meth:`ReportData.to_dict`, without the dictionary and the string of all rows."""
        path = output_dir / self.params.filename
        indent = self.params.indent
        head = json.dumps(report.header(), ensure_ascii=False, indent=indent)
        with path.open("w", encoding="utf-8") as handle:
            if not report.rows:
                data = {**report.header(), "rows": []}
                handle.write(json.dumps(data, ensure_ascii=False, indent=indent) + "\n")
                return [path]
            if indent is None:
                handle.write(head[:-1] + ', "rows": [')
                separator, end = ", ", "]}"
            else:
                pad = " " * indent
                handle.write(f'{head[:-2]},\n{pad}"rows": [\n')
                separator, end = ",\n", f"\n{pad}]\n}}"
            for number, row in enumerate(report.rows):
                text = json.dumps(
                    row.to_dict(include_evidence_data=self.params.include_evidence_data),
                    ensure_ascii=False,
                    indent=indent,
                )
                if indent is not None:  # a row is two levels deep; JSON strings hold no line breaks
                    text = "\n".join(pad * 2 + line for line in text.split("\n"))
                handle.write((separator if number else "") + text)
            handle.write(end + "\n")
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

    def needs_evidence_data(self) -> bool:
        return self.params.include_evidence_data

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        path = output_dir / self.params.filename
        with path.open("w", encoding="utf-8") as handle:
            for row in report.rows:
                record = row.to_dict(include_evidence_data=self.params.include_evidence_data)
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return [path]
