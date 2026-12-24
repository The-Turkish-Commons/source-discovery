"""Domain: allow/deny lists and per-domain scores (no network access needed)."""

from __future__ import annotations

import re
from typing import ClassVar, Literal

from pydantic import Field

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_matches
from source_discovery.verification.base import Criterion, CriterionContext


class DomainParams(Params):
    allow: list[str] = Field(default_factory=list, description="Host patterns; '*.gov.tr', 'example.org', 're:…'.")
    deny: list[str] = Field(default_factory=list)
    allow_tlds: list[str] = Field(default_factory=list)
    deny_tlds: list[str] = Field(default_factory=list)
    scores: dict[str, float] = Field(default_factory=dict, description="Host pattern → score.")
    default_score: float = 0.5
    not_allowed: Literal["fail", "warn", "pass"] = "fail"


def _matches(host: str, pattern: str) -> bool:
    if pattern.startswith("re:"):
        return re.search(pattern[3:], host) is not None
    return host_matches(host, pattern)


class DomainCriterion(Criterion):
    """Checks the source host against allow/deny lists and assigns a domain score."""

    name: ClassVar[str] = "domain"
    version: ClassVar[str] = "1.0.0"
    Params = DomainParams
    params: DomainParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        host = ctx.source.host
        tld = host.rsplit(".", 1)[-1] if "." in host else host
        details = {"host": host, "tld": tld}
        denied = next((p for p in self.params.deny if _matches(host, p)), None)
        if denied or tld in {t.lstrip(".") for t in self.params.deny_tlds}:
            return self.result(
                Status.FAIL, score=0.0, details=details, message=f"host {host} is denied ({denied or tld})"
            )
        score = self.params.default_score
        for pattern, value in self.params.scores.items():
            if _matches(host, pattern):
                score = value
                details["score_rule"] = pattern
                break
        restricted = bool(self.params.allow or self.params.allow_tlds)
        allowed = any(_matches(host, p) for p in self.params.allow) or tld in {
            t.lstrip(".") for t in self.params.allow_tlds
        }
        if restricted and not allowed:
            return self.result(
                self.params.not_allowed,
                score=min(score, 0.2),
                details=details,
                message=f"host {host} is not in the allow list",
            )
        return self.result(
            Status.PASS,
            score=score,
            details=details,
            message=f"host {host} accepted" + (" (allow list)" if restricted else ""),
        )
