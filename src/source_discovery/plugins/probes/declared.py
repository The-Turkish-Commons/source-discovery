"""Declared metadata probe: normalises the claims made by discovery back-ends.

Claims (licence, languages, size …) come from APIs such as Hugging Face, Zenodo or
CKAN. They are recorded as evidence of method ``claim`` so that criteria can weigh
them against first-hand observations.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.languages import normalize_languages
from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.plugins.discoverers.huggingface import item_claims
from source_discovery.plugins.discoverers.internet_archive import metadata_claims
from source_discovery.plugins.discoverers.zenodo import record_claims
from source_discovery.verification.base import Probe, ProbeContext

# Records whose platform describes them through an API: (URI, API URL template, claims of the answer).
_RECORD_APIS: list[tuple[re.Pattern[str], str, Callable[[dict[str, Any]], dict[str, Any]]]] = [
    (
        re.compile(r"^https?://(?:www\.)?zenodo\.org/records?/(\d+)/?$"),
        "https://zenodo.org/api/records/{}",
        record_claims,
    ),
    (
        re.compile(r"^https?://huggingface\.co/datasets/([^/?#]+/[^/?#]+)/?$"),
        "https://huggingface.co/api/datasets/{}",
        item_claims,
    ),
    (re.compile(r"^https?://archive\.org/details/([^/?#]+)/?$"), "https://archive.org/metadata/{}", metadata_claims),
]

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


class DeclaredParams(Params):
    record_apis: bool = Field(
        default=True,
        description=(
            "When no discoverer described a record (it was added by hand or evaluated directly), "
            "read its licence, languages and size from its platform's API: Zenodo, Hugging Face "
            "and the Internet Archive."
        ),
    )


class DeclaredProbe(Probe):
    """Collects licence, language, size and update claims from discovery metadata."""

    name: ClassVar[str] = "declared"
    provides: ClassVar[str] = "declared"
    version: ClassVar[str] = "1.1.0"
    Params = DeclaredParams
    params: DeclaredParams

    async def _record_api(self, ctx: ProbeContext) -> dict[str, dict[str, Any]]:
        """Claims from the record's own API, for a record that no discoverer described."""
        for pattern, template, claims_of in _RECORD_APIS:
            match = pattern.match(ctx.source.uri)
            if match is None:
                continue
            result, _ref = await ctx.fetch(template.format(match.group(1)), purpose="api", max_bytes=20_000_000)
            try:
                answer = result.json() if result.ok else None
            except ValueError:
                answer = None
            return {"record_api": claims_of(answer)} if isinstance(answer, dict) and answer else {}
        return {}

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        claims = {key: claim for key, claim in (ctx.source.claims() or {}).items() if isinstance(claim, dict) and claim}
        described = any(claim.get(key) for claim in claims.values() for key in (*_LICENSE_KEYS, *_LANGUAGE_KEYS))
        if not described and self.params.record_apis:  # added by hand, or found by a crawl of links
            claims.update(await self._record_api(ctx))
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
