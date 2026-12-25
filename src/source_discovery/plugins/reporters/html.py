"""HTML reporter: one self-contained page (no external assets), auto-escaped."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import jinja2
from pydantic import Field

from source_discovery.core.plugin import Params
from source_discovery.core.urls import is_http_url
from source_discovery.reporting.base import ReportData, Reporter

TEMPLATE_PACKAGE = "source_discovery.reporting"


class HtmlParams(Params):
    filename: str = "report.html"
    template: str | None = Field(default=None, description="Path to a custom Jinja2 template.")
    max_rows: int = 2000
    lang: str = "en"


class HtmlReporter(Reporter):
    """Writes ``report.html`` with a sortable, filterable ranking."""

    name: ClassVar[str] = "html"
    version: ClassVar[str] = "1.0.0"
    Params = HtmlParams
    params: HtmlParams

    def needs_evidence_data(self) -> bool:
        return False

    def _environment(self) -> tuple[jinja2.Environment, str]:
        if self.params.template:
            template_path = Path(self.params.template)
            loader: jinja2.BaseLoader = jinja2.FileSystemLoader(str(template_path.parent))
            name = template_path.name
        else:
            loader = jinja2.PackageLoader(TEMPLATE_PACKAGE, "templates")
            name = "report.html.j2"
        environment = jinja2.Environment(
            loader=loader, autoescape=True, undefined=jinja2.StrictUndefined, trim_blocks=True, lstrip_blocks=True
        )
        return environment, name

    def write(self, report: ReportData, output_dir: Path) -> list[Path]:
        environment, name = self._environment()
        template = environment.get_template(name)
        rows: list[dict[str, Any]] = []
        tiers: dict[str, int] = {}
        for row in report.rows:
            priority = row.priority
            if priority and not priority.excluded and priority.tier:
                tiers[priority.tier] = tiers.get(priority.tier, 0) + 1
        for row in report.rows[: self.params.max_rows]:
            priority = row.priority
            results = [
                {"criterion": key, "status": r.status.value, "score": r.score, "message": r.message}
                for key, r in row.results.items()
            ]
            labels = ", ".join(f"{k}={v.value}" for k, v in sorted(row.labels.items()))
            rows.append(
                {
                    "rank": priority.rank if priority else None,
                    "score": priority.score if priority else None,
                    "tier": priority.tier if priority else None,
                    "excluded": bool(priority and priority.excluded),
                    "uri": row.source.uri if is_http_url(row.source.uri) else "#",
                    "title": row.source.title or row.source.uri,
                    "host": row.source.host,
                    "kind": row.source.kind,
                    "labels": labels,
                    "reasons": priority.reasons if priority else [],
                    "adjustments": priority.adjustments if priority else [],
                    "results": results,
                    "by_criterion": {r["criterion"]: r for r in results},
                    "evidence": {k: {"id": ev.id} for k, ev in sorted(row.evidence.items())},
                    "source_id": row.source.id,
                }
            )
        counts = {
            "total": len(report.rows),
            "ranked": sum(1 for r in report.rows if r.priority and not r.priority.excluded),
            "excluded": sum(1 for r in report.rows if r.priority and r.priority.excluded),
            "tiers": dict(sorted(tiers.items())),
        }
        html = template.render(
            header=report.header(),
            rows=rows,
            criteria=report.criteria,
            criteria_descriptions=report.criteria_descriptions,
            counts=counts,
            lang=self.params.lang,
            truncated=max(0, len(report.rows) - self.params.max_rows),
        )
        path = output_dir / self.params.filename
        path.write_text(html, encoding="utf-8")
        return [path]
