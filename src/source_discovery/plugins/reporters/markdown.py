"""Markdown reporter: a readable summary with a ranked table and per-source details."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

from source_discovery.core.models import Status, isoformat
from source_discovery.core.plugin import Params
from source_discovery.reporting.base import ReportData, Reporter, ReportRow

STATUS_ICONS = {
    Status.PASS: "✅",
    Status.WARN: "⚠️",
    Status.FAIL: "❌",
    Status.UNKNOWN: "❔",
    Status.ERROR: "💥",
    Status.SKIPPED: "➖",
}


def cell(value: Any, limit: int = 120) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").replace("\r", " ")
    for char in "<>[]`*_":
        text = text.replace(char, "\\" + char)
    return text if len(text) <= limit else text[: limit - 1] + "…"


class MarkdownParams(Params):
    filename: str = "report.md"
    max_rows: int = 200
    details_top: int = 25
    icons: bool = True


class MarkdownReporter(Reporter):
    """Writes ``report.md``: summary, ranking table and the reasons behind each decision."""

    name: ClassVar[str] = "markdown"
    version: ClassVar[str] = "1.0.0"
    Params = MarkdownParams
    params: MarkdownParams

    def needs_evidence_data(self) -> bool:
        return False

    def status(self, status: Status) -> str:
        return f"{STATUS_ICONS[status]} {status.value}" if self.params.icons else status.value

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        path = output_dir / self.params.filename
        lines: list[str] = [f"# {cell(report.title, 200)}", ""]
        lines.append(f"- Generated: {isoformat(report.generated_at)} by source-discovery {report.version}")
        lines.append(f"- Profile: `{report.profile}` (digest `{report.profile_digest[:16]}`)")
        if report.run is not None:
            lines.append(f"- Run: `{report.run.id}` ({report.run.status})")
            if report.run.evidence_root:
                lines.append(f"- Evidence root: `{report.run.evidence_root}`")
        ranked = [r for r in report.rows if r.priority and not r.priority.excluded]
        excluded = [r for r in report.rows if r.priority and r.priority.excluded]
        unscored = [r for r in report.rows if not r.priority]
        lines.append(
            f"- Sources: {len(report.rows)} ({len(ranked)} ranked, {len(excluded)} excluded, "
            f"{len(unscored)} not prioritised)"
        )
        lines += [
            "",
            "> Automated, evidence-based assessment. Licence and terms findings are heuristics, not legal advice.",
            "",
        ]
        if report.criteria_descriptions:
            lines += ["## Criteria", "", "| Criterion | Description |", "|---|---|"]
            for criterion in report.criteria:
                lines.append(f"| `{criterion}` | {cell(report.criteria_descriptions.get(criterion, ''), 200)} |")
            lines.append("")
        lines += ["## Ranking", ""]
        header = ["#", "Score", "Tier", "Source", "Kind", *report.criteria]
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "---|" * len(header))
        for row in report.rows[: self.params.max_rows]:
            lines.append(self._table_row(row, report.criteria))
        if len(report.rows) > self.params.max_rows:
            lines.append(f"\n_{len(report.rows) - self.params.max_rows} more sources in the JSON/CSV reports._")
        lines.append("")
        if self.params.details_top > 0:
            lines += ["## Details", ""]
            for row in report.rows[: self.params.details_top]:
                lines.extend(self._details(row))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return [path]

    def _table_row(self, row: ReportRow, criteria: list[str]) -> str:
        priority = row.priority
        rank = "–" if not priority or priority.rank is None else str(priority.rank)
        score = f"{priority.score:.1f}" if priority else ""
        tier = "excluded" if priority and priority.excluded else (priority.tier or "") if priority else ""
        title = cell(row.source.title or row.source.host, 60)
        source = f"[{title}](<{row.source.uri.replace('>', '%3E')}>)"
        statuses = []
        for criterion in criteria:
            result = row.results.get(criterion)
            statuses.append(
                STATUS_ICONS[result.status] if result and self.params.icons else (result.status.value if result else "")
            )
        return "| " + " | ".join([rank, score, tier, source, cell(row.source.kind), *statuses]) + " |"

    def _details(self, row: ReportRow) -> list[str]:
        priority = row.priority
        title = cell(row.source.title or row.source.uri, 150)
        lines = [
            f"### {title}",
            "",
            f"- URI: <{row.source.uri.replace('>', '%3E')}>",
            f"- Source id: `{row.source.id}`",
        ]
        if priority:
            state = "excluded" if priority.excluded else f"rank {priority.rank}, tier {priority.tier}"
            lines.append(f"- Score: **{priority.score:.1f}** ({state})")
            for reason in priority.reasons[:6]:
                lines.append(f"  - {cell(reason, 300)}")
            for adjustment in priority.adjustments[:6]:
                lines.append(f"  - adjustment: {cell(adjustment, 300)}")
        if row.labels:
            labels = ", ".join(f"{k}={cell(v.value, 60)}" for k, v in sorted(row.labels.items()))
            lines.append(f"- Labels: {labels}")
        lines += ["", "| Criterion | Status | Score | Confidence | Finding |", "|---|---|---|---|---|"]
        for criterion, result in row.results.items():
            score = "" if result.score is None else f"{result.score:.2f}"
            lines.append(
                f"| `{criterion}` | {self.status(result.status)} | {score} | {result.confidence:.2f} | "
                f"{cell(result.message, 200)} |"
            )
        if row.evidence:
            cited = ", ".join(f"{kind}:`{ev.id[:12]}`" for kind, ev in sorted(row.evidence.items()))
            lines += ["", f"Evidence: {cited}"]
        lines.append("")
        return lines
