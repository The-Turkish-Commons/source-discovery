"""Declared metadata probe: normalises the claims made by discovery back-ends.

Claims (licence, languages, size …) come from APIs such as Hugging Face, Zenodo or
CKAN. They are recorded as evidence of method ``claim`` so that criteria can weigh
them against first-hand observations.
"""

from __future__ import annotations

from typing import Any, ClassVar

from source_discovery.core.languages import normalize_languages
from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import EmptyParams
from source_discovery.verification.base import Probe, ProbeContext

_LICENSE_KEYS = ("license", "license_id", "license_url", "license_title", "licenses", "rights")
_LANGUAGE_KEYS = ("languages", "language")
_SIZE_KEYS = ("size_bytes", "bytes", "num_bytes", "dataset_size")
_RECORD_KEYS = ("records", "num_rows", "record_count", "num_records")
_FILE_KEYS = ("files", "num_files", "num_resources")
_UPDATED_KEYS = ("updated", "modified", "last_modified", "metadata_modified", "lastModified")


def _first_number(claim: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        value = claim.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value.replace(".", "", 1).isdigit():
            return float(value)
    return None


class DeclaredProbe(Probe):
    """Collects licence, language, size and update claims from discovery metadata."""

    name: ClassVar[str] = "declared"
    provides: ClassVar[str] = "declared"
    version: ClassVar[str] = "1.0.0"
    Params = EmptyParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        claims = ctx.source.claims() or {}
        if not claims and ctx.source.metadata:
            claims = {"metadata": {k: v for k, v in ctx.source.metadata.items() if k != "claims"}}
        kb = ctx.knowledge.licenses
        licenses: list[dict[str, Any]] = []
        languages: list[str] = []
        sizes: list[float] = []
        records: list[float] = []
        files: list[float] = []
        updated: list[str] = []
        formats: list[str] = []
        publishers: list[str] = []
        for discoverer, claim in sorted(claims.items()):
            if not isinstance(claim, dict):
                continue
            for key in _LICENSE_KEYS:
                values = claim.get(key)
                for raw in values if isinstance(values, list) else [values]:
                    if raw in (None, "", {}):
                        continue
                    definition = kb.resolve(raw)
                    licenses.append(
                        {
                            "discoverer": discoverer,
                            "field": key,
                            "raw": raw if isinstance(raw, (str, int, float)) else str(raw),
                            "id": definition.id if definition else None,
                            "family": definition.family if definition else None,
                        }
                    )
            for key in _LANGUAGE_KEYS:
                for code in normalize_languages(claim.get(key)):
                    if code not in languages:
                        languages.append(code)
            for bucket, keys in ((sizes, _SIZE_KEYS), (records, _RECORD_KEYS), (files, _FILE_KEYS)):
                number = _first_number(claim, keys)
                if number is not None:
                    bucket.append(number)
            for key in _UPDATED_KEYS:
                if isinstance(claim.get(key), str):
                    updated.append(claim[key])
            for fmt in claim.get("formats") or []:
                if isinstance(fmt, str) and fmt.lower() not in formats:
                    formats.append(fmt.lower())
            if isinstance(claim.get("publisher"), str):
                publishers.append(claim["publisher"])
        data: dict[str, Any] = {
            "claims_from": sorted(claims),
            "licenses": licenses,
            "license_ids": sorted({item["id"] for item in licenses if item["id"]}),
            "languages": languages,
            "size_bytes": max(sizes) if sizes else None,
            "records": max(records) if records else None,
            "files": max(files) if files else None,
            "updated": max(updated) if updated else None,
            "formats": formats[:20],
            "publishers": sorted(set(publishers))[:5],
            "gated": any(bool(c.get("gated")) for c in claims.values() if isinstance(c, dict)),
        }
        return self.draft(ctx, data, method="claim", confidence=0.8 if claims else 0.0)
