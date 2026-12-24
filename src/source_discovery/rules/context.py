"""Build the data model that rule expressions see.

Names available in every expression:

``source``    the source (``id``, ``uri``, ``kind``, ``host``, ``registrable_domain``,
              ``tld``, ``path``, ``title``, ``metadata``, ``claims``, ``discoverers`` …)
``evidence``  latest evidence data by kind (``evidence.license.primary.family``);
              each entry also has ``meta`` (``id``, ``confidence``, ``method``)
``criteria``  criterion results by id (``status``, ``score``, ``confidence``,
              ``message``, ``details``, ``passed``, ``failed``)
``labels``    classification labels (name → value)
``priority``  priority result (``score``, ``tier``, ``rank``, ``excluded``)
``vars``      the profile's ``vars`` section
``now``       current UTC time (ISO 8601) and ``today`` (YYYY-MM-DD)
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from source_discovery.core.models import (
    CriterionResult,
    Evidence,
    Label,
    PriorityResult,
    Source,
    Status,
    isoformat,
    utcnow,
)
from source_discovery.core.urls import DEFAULT_MULTI_LABEL_SUFFIXES, registrable_domain, tld_of

__all__ = [
    "CLASSIFICATION_NAMES",
    "CONTEXT_NAMES",
    "PRIORITIZATION_NAMES",
    "VERIFICATION_NAMES",
    "build_context",
    "criteria_view",
    "evidence_view",
    "source_view",
]

CONTEXT_NAMES = ("source", "evidence", "criteria", "labels", "priority", "vars", "now", "today")

# Names each layer can offer: verification runs before classification and
# prioritisation, so its rules cannot see labels; the prioritiser sees results and
# labels but not raw evidence.
VERIFICATION_NAMES = ("source", "evidence", "criteria", "vars", "now", "today")
CLASSIFICATION_NAMES = ("source", "evidence", "criteria", "labels", "vars", "now", "today")
PRIORITIZATION_NAMES = ("source", "criteria", "labels", "vars", "now", "today")


def source_view(source: Source, suffixes: frozenset[str] | None = None) -> dict[str, Any]:
    claims = source.claims()
    parts = urlsplit(source.uri)
    return {
        "id": source.id,
        "uri": source.uri,
        "kind": source.kind,
        "host": source.host,
        "registrable_domain": registrable_domain(source.host, suffixes or DEFAULT_MULTI_LABEL_SUFFIXES),
        "tld": tld_of(source.host),
        "scheme": parts.scheme,
        "path": parts.path or "/",
        "is_site_root": (parts.path or "/") == "/" and not parts.query,
        "title": source.title,
        "description": source.description,
        "metadata": source.metadata,
        "claims": claims,
        "discoverers": sorted(claims),
        "status": source.status,
        "priority_hint": source.priority_hint,
        "first_seen": isoformat(source.first_seen),
        "last_verified": isoformat(source.last_verified),
    }


def evidence_view(evidence: Mapping[str, Evidence]) -> dict[str, dict[str, Any]]:
    view: dict[str, dict[str, Any]] = {}
    for kind, record in evidence.items():
        data = dict(record.data)
        data["meta"] = {
            "id": record.id,
            "confidence": record.confidence,
            "method": record.method,
            "retrieved_at": isoformat(record.retrieved_at),
            "subject": record.subject,
            "error": record.is_error,
        }
        view[kind] = data
    return view


def criteria_view(results: Mapping[str, CriterionResult]) -> dict[str, dict[str, Any]]:
    return {
        key: {
            "status": result.status.value,
            "score": result.score,
            "confidence": result.confidence,
            "message": result.message,
            "details": result.details,
            "passed": result.status is Status.PASS,
            "failed": result.status is Status.FAIL,
        }
        for key, result in results.items()
    }


def labels_view(labels: Mapping[str, Label] | Mapping[str, Any]) -> dict[str, Any]:
    return {k: (v.value if isinstance(v, Label) else v) for k, v in labels.items()}


def priority_view(priority: PriorityResult | None) -> dict[str, Any]:
    if priority is None:
        return {}
    return {
        "score": priority.score,
        "tier": priority.tier,
        "rank": priority.rank,
        "excluded": priority.excluded,
    }


def build_context(
    source: Source,
    *,
    evidence: Mapping[str, Evidence] | None = None,
    results: Mapping[str, CriterionResult] | None = None,
    labels: Mapping[str, Label] | Mapping[str, Any] | None = None,
    priority: PriorityResult | None = None,
    variables: Mapping[str, Any] | None = None,
    suffixes: frozenset[str] | None = None,
) -> dict[str, Any]:
    now = utcnow()
    return {
        "source": source_view(source, suffixes),
        "evidence": evidence_view(evidence or {}),
        "criteria": criteria_view(results or {}),
        "labels": labels_view(labels or {}),
        "priority": priority_view(priority),
        "vars": dict(variables or {}),
        "now": isoformat(now),
        "today": now.date().isoformat(),
    }
