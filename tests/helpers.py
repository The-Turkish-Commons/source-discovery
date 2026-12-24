"""Builders for sources, evidence and contexts used by unit tests."""

from __future__ import annotations

from typing import Any

from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.models import Candidate, CriterionResult, EvidenceDraft, Label, Status
from source_discovery.core.plugin import Plugin, PluginEnv, PluginKind, PluginRegistry
from source_discovery.discovery.engine import candidate_to_source
from source_discovery.evidence.base import make_evidence
from source_discovery.verification.base import CriterionContext

KB = KnowledgeBase.builtin()
REGISTRY = PluginRegistry()


def source(uri: str = "https://example.org/", kind: str = "website", **metadata: Any):  # type: ignore[no-untyped-def]
    return candidate_to_source(Candidate(uri=uri, kind=kind, metadata=metadata))


def evidence(
    kind: str, data: dict[str, Any], *, method: str = "observation", source_id: str = "s", confidence: float = 1.0
):  # type: ignore[no-untyped-def]
    draft = EvidenceDraft(kind=kind, subject="https://example.org/", data=data, method=method, confidence=confidence)
    return make_evidence(draft, source_id=source_id, probe=kind, probe_version="1", run_id=None)


def plugin(
    kind: PluginKind,
    name: str,
    params: dict[str, Any] | None = None,
    *,
    instance_id: str | None = None,
    variables: dict[str, Any] | None = None,
) -> Plugin:
    env = PluginEnv(knowledge=KB, vars=variables or {}, profile_name="test", workspace=None)  # type: ignore[arg-type]
    return REGISTRY.create(kind, name, params or {}, instance_id=instance_id, env=env)


def criterion_ctx(
    src: Any = None,
    *,
    results: dict[str, CriterionResult] | None = None,
    variables: dict[str, Any] | None = None,
    **data: dict[str, Any],
) -> CriterionContext:
    src = src or source()
    items = {}
    for kind, payload in data.items():
        if isinstance(payload, tuple):  # (data, method)
            items[kind] = evidence(kind, payload[0], method=payload[1], source_id=src.id)
        else:
            items[kind] = evidence(kind, payload, source_id=src.id)
    return CriterionContext(source=src, evidence=items, results=results or {}, knowledge=KB, variables=variables or {})


def evaluate(
    name: str, params: dict[str, Any] | None = None, ctx: CriterionContext | None = None, **data: dict[str, Any]
) -> CriterionResult:
    criterion = plugin(PluginKind.CRITERION, name, params)
    return criterion.evaluate(ctx or criterion_ctx(**data))  # type: ignore[attr-defined,no-any-return]


def result(name: str, status: str, score: float | None = None, confidence: float = 1.0) -> CriterionResult:
    return CriterionResult(criterion=name, plugin=name, status=Status(status), score=score, confidence=confidence)


def label(name: str, value: Any) -> Label:
    return Label(name=name, value=value)


def license_entry(
    license_id: str, *, method: str = "rel_license", confidence: float = 0.95, review: bool = False
) -> dict[str, Any]:
    definition = KB.licenses.get(license_id)
    assert definition is not None, license_id
    return {
        "id": license_id,
        "family": definition.family,
        "method": method,
        "confidence": confidence,
        "location": "https://example.org/",
        "attributes": dict(definition.attributes),
        "review": review,
    }
