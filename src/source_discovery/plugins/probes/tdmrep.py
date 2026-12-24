"""TDMRep probe (W3C TDM Reservation Protocol): well-known file, HTTP headers, HTML meta."""

from __future__ import annotations

import json
from typing import Any, ClassVar

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import EmptyParams
from source_discovery.core.urls import origin_of, path_and_query
from source_discovery.http.robots import _matches, _normalize_path
from source_discovery.http.signals import parse_tdm_reservation
from source_discovery.verification.base import Probe, ProbeContext


def match_tdmrep_rules(rules: list[Any], path: str) -> dict[str, Any] | None:
    """Return the first rule whose ``location`` pattern matches *path*."""
    normalized = _normalize_path(path)
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        location = rule.get("location")
        if not isinstance(location, str) or not location:
            continue
        pattern = location if location.startswith("/") else "/" + location
        if _matches(normalized, _normalize_path(pattern)):
            return rule
    return None


class TdmRepProbe(Probe):
    """Reads TDM reservations from /.well-known/tdmrep.json, headers and meta tags."""

    name: ClassVar[str] = "tdmrep"
    provides: ClassVar[str] = "tdmrep"
    version: ClassVar[str] = "1.0.0"
    Params = EmptyParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        page = await ctx.require("page")
        meta = await ctx.require("html_meta")
        url = origin_of(ctx.source.uri) + "/.well-known/tdmrep.json"
        result, ref = await ctx.fetch(url, max_bytes=1_000_000, headers={"Accept": "application/json"})
        well_known: dict[str, Any] = {
            "url": url,
            "status": result.status,
            "found": False,
            "valid": False,
            "error": result.error,
        }
        matched = None
        if result.ok and result.content:
            try:
                rules = json.loads(result.content.decode("utf-8", errors="replace"))
            except ValueError:
                rules = None
            if isinstance(rules, list):
                well_known.update({"found": True, "valid": True, "rules": len(rules)})
                matched = match_tdmrep_rules(rules, path_and_query(ctx.source.uri))
            else:
                well_known.update({"found": True, "valid": False})

        statements: list[tuple[str, int | None, str | None]] = []
        if matched is not None:
            statements.append(
                ("well_known", parse_tdm_reservation(matched.get("tdm-reservation")), matched.get("tdm-policy"))
            )
        header_reservation = header_policy = None
        if page is not None and not page.is_error:
            headers = page.data.get("headers", {})
            header_reservation = parse_tdm_reservation(headers.get("tdm-reservation"))
            header_policy = headers.get("tdm-policy")
            if header_reservation is not None:
                statements.append(("header", header_reservation, header_policy))
        meta_reservation = meta_policy = None
        if meta is not None and not meta.is_error:
            meta_reservation = parse_tdm_reservation(meta.data.get("tdm_reservation"))
            meta_policy = meta.data.get("tdm_policy")
            if meta_reservation is not None:
                statements.append(("meta", meta_reservation, meta_policy))
        values = [s[1] for s in statements if s[1] is not None]
        reservation = (1 if 1 in values else 0) if values else None
        policy = next((s[2] for s in statements if s[2]), None)
        data: dict[str, Any] = {
            "well_known": well_known,
            "matched_rule": matched,
            "header": {"reservation": header_reservation, "policy": header_policy},
            "meta": {"reservation": meta_reservation, "policy": meta_policy},
            "reservation": reservation,
            "policy": policy,
            "sources": [s[0] for s in statements],
        }
        derived = [e.id for e in (page, meta) if e is not None]
        return self.draft(ctx, data, subject=url, artifacts=[ref], derived_from=derived)
