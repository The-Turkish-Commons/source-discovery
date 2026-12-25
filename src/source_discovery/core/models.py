"""Data models shared by all layers.

These models are the *only* contract between the independent layers of the engine:
discovery produces :class:`Candidate` objects, verification produces
:class:`Evidence` and :class:`CriterionResult` objects, classification produces
:class:`Label` objects, prioritisation produces :class:`PriorityResult` objects and
reporting consumes all of them.
"""

from __future__ import annotations

import datetime as dt
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utcnow() -> dt.datetime:
    """Return the current UTC time (timezone aware, millisecond precision)."""
    now = dt.datetime.now(dt.timezone.utc)
    return now.replace(microsecond=(now.microsecond // 1000) * 1000)


def isoformat(value: dt.datetime | None, timespec: str = "microseconds") -> str | None:
    """Serialise a datetime as an ISO-8601 string in UTC with a ``Z`` suffix.

    Always with six decimals (or as *timespec* says): the databases compare and sort these
    strings as text, where ``12:00:00Z`` (Python leaves out a fraction of zero) came after
    ``12:00:00.500000Z``.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).isoformat(timespec=timespec).replace("+00:00", "Z")


def parse_datetime(value: str | dt.datetime | None) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp produced by :func:`isoformat`."""
    if value is None or isinstance(value, dt.datetime):
        return value
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


class Status(str, Enum):
    """Outcome of a criterion evaluation."""

    PASS = "pass"
    FAIL = "fail"
    WARN = "warn"
    UNKNOWN = "unknown"
    ERROR = "error"
    SKIPPED = "skipped"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


class SourceKind:
    """Well-known source kinds. Plugins may introduce additional kinds freely."""

    WEBSITE = "website"
    DATASET = "dataset"
    REPOSITORY = "repository"
    COLLECTION = "collection"
    DOCUMENT = "document"
    API = "api"
    FEED = "feed"
    FILE = "file"
    OTHER = "other"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Provenance(_Model):
    """Where and how a candidate was discovered."""

    discoverer: str = Field(description="Instance id of the discoverer in the profile.")
    plugin: str = Field(description="Registered plugin name of the discoverer.")
    query: str | None = None
    api_url: str | None = None
    artifact: str | None = Field(
        default=None, description="SHA-256 of the raw API response kept in the evidence store."
    )
    rank: int | None = Field(default=None, description="Position of the item in the result list.")
    retrieved_at: dt.datetime = Field(default_factory=utcnow)
    run_id: str | None = None


class Candidate(_Model):
    """A potential source emitted by a discoverer."""

    uri: str
    kind: str = SourceKind.WEBSITE
    title: str | None = None
    description: str | None = None
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Claims made by the discovery back-end (licence, languages, size …). "
            "Use the normalised keys documented in docs/plugins.md where possible."
        ),
    )
    provenance: Provenance | None = None
    priority_hint: float = 0.0

    @field_validator("uri")
    @classmethod
    def _strip_uri(cls, value: str) -> str:
        return value.strip()


class Source(_Model):
    """A candidate that has been accepted into the catalog."""

    id: str
    uri: str
    kind: str = SourceKind.WEBSITE
    host: str
    title: str | None = None
    description: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    status: str = "new"
    priority_hint: float = 0.0
    first_seen: dt.datetime = Field(default_factory=utcnow)
    last_seen: dt.datetime = Field(default_factory=utcnow)
    last_verified: dt.datetime | None = None
    last_error: str | None = None

    def claims(self) -> dict[str, dict[str, Any]]:
        """Return discovery claims keyed by discoverer id."""
        claims = self.metadata.get("claims")
        return claims if isinstance(claims, dict) else {}


class ArtifactRef(_Model):
    """Reference to raw bytes kept in the evidence store (content addressed)."""

    sha256: str
    size: int
    media_type: str | None = None
    url: str | None = None


class EvidenceDraft(_Model):
    """Evidence produced by a probe before it is persisted."""

    kind: str
    subject: str = Field(description="URL or identifier the observation is about.")
    data: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    method: str = Field(
        default="observation",
        description="observation | derived | claim | heuristic | error",
    )
    derived_from: list[str] = Field(default_factory=list)


class Evidence(EvidenceDraft):
    """Persisted, digest-protected evidence record."""

    id: str
    source_id: str
    probe: str
    probe_version: str
    run_id: str | None = None
    retrieved_at: dt.datetime
    digest: str

    @property
    def is_error(self) -> bool:
        return self.method == "error"


class CriterionResult(_Model):
    """The judgement of a criterion about one source."""

    criterion: str
    plugin: str
    status: Status
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    message: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    evidence: list[str] = Field(default_factory=list, description="Ids of cited evidence.")
    evaluated_at: dt.datetime = Field(default_factory=utcnow)


class Label(_Model):
    """A classification label attached to a source."""

    name: str
    value: Any = True
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    reason: str = ""
    classifier: str = ""


class Contribution(_Model):
    """Contribution of one criterion to a priority score."""

    criterion: str
    weight: float
    status: Status
    raw_score: float | None
    confidence: float
    effective_score: float | None
    weighted: float
    counted: bool = True


class PriorityResult(_Model):
    """Score, rank and tier of a source."""

    source_id: str
    score: float = Field(ge=0.0, le=100.0)
    rank: int | None = None
    tier: str | None = None
    excluded: bool = False
    reasons: list[str] = Field(default_factory=list)
    contributions: list[Contribution] = Field(default_factory=list)
    adjustments: list[str] = Field(default_factory=list)
    computed_at: dt.datetime = Field(default_factory=utcnow)


class RunInfo(_Model):
    """Metadata of a pipeline run, used for reproducibility."""

    id: str
    started_at: dt.datetime
    finished_at: dt.datetime | None = None
    stages: list[str] = Field(default_factory=list)
    profile: str = ""
    profile_digest: str = ""
    version: str = ""
    status: str = "running"
    stats: dict[str, Any] = Field(default_factory=dict)
    evidence_root: str | None = None
