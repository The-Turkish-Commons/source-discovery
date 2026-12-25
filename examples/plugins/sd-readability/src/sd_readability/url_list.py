"""A reporter that writes the URLs of the best sources, one per line (e.g. for a crawler)."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

from pydantic import Field
from source_discovery.core.plugin import Params
from source_discovery.reporting.base import ReportData, Reporter


class UrlListParams(Params):
    filename: str = "urls.txt"
    tiers: list[str] = Field(default_factory=list, description="Only sources in these tiers (empty: all).")
    include_excluded: bool = False


class UrlListReporter(Reporter):
    """Writes ``urls.txt``: source URLs in rank order."""

    name: ClassVar[str] = "url_list"
    version: ClassVar[str] = "0.1.0"
    Params = UrlListParams
    params: UrlListParams

    def needs_evidence_data(self) -> bool:
        return False  # only URLs and priorities: the report can leave the evidence data out

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        lines = []
        for row in report.rows:  # rows arrive in rank order
            priority = row.priority
            if priority is not None and priority.excluded and not self.params.include_excluded:
                continue
            if self.params.tiers and (priority is None or priority.tier not in self.params.tiers):
                continue
            lines.append(row.source.uri)
        path = output_dir / self.params.filename
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        return [path]
