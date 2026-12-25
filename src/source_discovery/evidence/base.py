"""Evidence store interface."""

from __future__ import annotations

import abc
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, ClassVar

from source_discovery.core.hashing import digest_json
from source_discovery.core.models import ArtifactRef, Evidence, EvidenceDraft, utcnow
from source_discovery.core.plugin import Plugin, PluginKind

__all__ = ["EvidenceStore", "IntegrityReport", "evidence_digest", "make_evidence"]


def evidence_digest(evidence: Evidence | dict[str, Any]) -> str:
    """Digest of an evidence record: SHA-256 of its canonical JSON without id/digest."""
    payload = evidence.model_dump(mode="json") if isinstance(evidence, Evidence) else dict(evidence)
    payload.pop("id", None)
    payload.pop("digest", None)
    return digest_json(payload)


def make_evidence(
    draft: EvidenceDraft,
    *,
    source_id: str,
    probe: str,
    probe_version: str,
    run_id: str | None,
) -> Evidence:
    """Turn a probe draft into a digest-protected evidence record."""
    base = Evidence(
        **draft.model_dump(),
        id="pending",
        source_id=source_id,
        probe=probe,
        probe_version=probe_version,
        run_id=run_id,
        retrieved_at=utcnow(),
        digest="pending",
    )
    digest = evidence_digest(base)
    return base.model_copy(update={"id": digest[:32], "digest": digest})


@dataclass
class IntegrityReport:
    evidence_checked: int = 0
    artifacts_checked: int = 0
    runs_checked: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "evidence_checked": self.evidence_checked,
            "artifacts_checked": self.artifacts_checked,
            "runs_checked": self.runs_checked,
            "problems": list(self.problems),
        }


class EvidenceStore(Plugin, abc.ABC):
    """Append-only store of evidence records and content-addressed artifacts."""

    kind: ClassVar[PluginKind] = PluginKind.EVIDENCE_STORE

    # artifacts
    @abc.abstractmethod
    def put_artifact(self, content: bytes, *, media_type: str | None = None, url: str | None = None) -> ArtifactRef: ...

    @abc.abstractmethod
    def get_artifact(self, sha256: str) -> bytes: ...

    @abc.abstractmethod
    def has_artifact(self, sha256: str) -> bool: ...

    # evidence
    @abc.abstractmethod
    def add(self, evidence: Evidence) -> None: ...

    @abc.abstractmethod
    def get(self, evidence_id: str) -> Evidence | None: ...

    @abc.abstractmethod
    def latest(self, source_id: str, kinds: Iterable[str] | None = None) -> dict[str, Evidence]: ...

    def latest_without_data(self, source_id: str) -> dict[str, Evidence]:
        """The records of ``latest()`` without their data, for what only lists or cites them.

        The data is most of a record. A store may override this to leave it unread.
        """
        return {kind: ev.model_copy(update={"data": {}}) for kind, ev in self.latest(source_id).items()}

    @abc.abstractmethod
    def history(self, source_id: str, kind: str | None = None, limit: int = 50) -> list[Evidence]: ...

    @abc.abstractmethod
    def iter_evidence(self, run_id: str | None = None) -> Iterator[Evidence]: ...

    # runs and integrity
    @abc.abstractmethod
    def seal_run(self, run_id: str) -> str: ...

    @abc.abstractmethod
    def verify(self, run_id: str | None = None) -> IntegrityReport: ...

    def open(self) -> None:
        """Prepare the store for use."""

    def close(self) -> None:
        """Release resources."""
