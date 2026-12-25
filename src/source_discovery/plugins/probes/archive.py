"""Archive probe: Internet Archive Wayback Machine availability and first capture (free API)."""

from __future__ import annotations

import datetime as dt
from typing import Any, ClassVar
from urllib.parse import quote

from source_discovery.core.models import EvidenceDraft, isoformat, utcnow
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Probe, ProbeContext


def _parse_timestamp(value: str | None) -> dt.datetime | None:
    if not value or not value.isdigit() or len(value) < 8:
        return None
    try:
        return dt.datetime.strptime(value[:14].ljust(14, "0"), "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


class ArchiveParams(Params):
    availability_endpoint: str = "https://archive.org/wayback/available"
    cdx_endpoint: str = "https://web.archive.org/cdx/search/cdx"
    first_capture: bool = True


class ArchiveProbe(Probe):
    """Looks up the source in the Wayback Machine (closest and first capture)."""

    name: ClassVar[str] = "archive"
    provides: ClassVar[str] = "archive"
    version: ClassVar[str] = "1.0.0"
    Params = ArchiveParams
    params: ArchiveParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        artifacts = []
        data: dict[str, Any] = {"available": False}
        result, ref = await ctx.fetch(
            f"{self.params.availability_endpoint}?url={quote(ctx.source.uri, safe='')}",
            purpose="api",
            max_bytes=500_000,
        )
        if result.ok:
            artifacts.append(ref)
            try:
                closest = (result.json().get("archived_snapshots") or {}).get("closest") or {}
            except (ValueError, AttributeError):
                closest = {}
            if closest.get("available"):
                captured = _parse_timestamp(closest.get("timestamp"))
                data.update(
                    {
                        "available": True,
                        "closest_url": closest.get("url"),
                        "last_capture": isoformat(captured, "seconds"),
                    }
                )
        else:
            data["error"] = result.error or f"HTTP {result.status}"
        if self.params.first_capture:
            query = (
                f"{self.params.cdx_endpoint}?url={quote(ctx.source.host, safe='')}"
                "&limit=1&output=json&fl=timestamp,statuscode"
            )
            first, first_ref = await ctx.fetch(query, purpose="api", max_bytes=100_000)
            if first.ok:
                artifacts.append(first_ref)
                try:
                    rows = first.json()
                except ValueError:
                    rows = []
                if isinstance(rows, list) and len(rows) > 1 and rows[1]:
                    captured = _parse_timestamp(str(rows[1][0]))
                    if captured:
                        data["first_capture"] = isoformat(captured, "seconds")
                        data["age_days"] = (utcnow() - captured).days
        return self.draft(ctx, data, artifacts=artifacts, confidence=0.9 if data["available"] else 0.6)
