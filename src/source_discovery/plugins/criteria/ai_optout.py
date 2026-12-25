"""AI opt-out: does the publisher reserve or refuse use of its content for AI?

Each signal can be switched on or off. Combination follows the IETF aipref rule:
any explicit refusal wins, then any explicit permission, otherwise unknown.
"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import Field

from source_discovery.core.models import CriterionResult, Status
from source_discovery.core.plugin import Params
from source_discovery.core.text import counted
from source_discovery.http.fetcher import TRANSIENT_STATUSES
from source_discovery.http.signals import ALLOW, DISALLOW, parse_aipref
from source_discovery.verification.base import Criterion, CriterionContext

SIGNAL_EVIDENCE = {
    "robots_agents": ("robots",),
    "wildcard_disallow": ("robots",),
    "policy_token": ("robots",),
    "content_usage": ("robots",),
    "content_signal": ("robots",),
    "http_header": ("page",),
    "tdmrep": ("tdmrep",),
    "noai_meta": ("html_meta",),
    "ai_txt": ("ai_txt",),
    "rsl": ("rsl",),
    "terms": ("terms",),
}
DEFAULT_SIGNALS = {name: name != "terms" for name in SIGNAL_EVIDENCE}


class AiOptOutParams(Params):
    signals: dict[str, bool] = Field(default_factory=lambda: dict(DEFAULT_SIGNALS))
    categories: list[str] = Field(
        default_factory=lambda: ["training"], description="Agent categories whose blocking counts as an opt-out."
    )
    agents: list[str] = Field(default_factory=list, description="Agent tokens that always count.")
    min_blocked: int = Field(default=1, ge=1)
    usage_label: str = Field(default="train-ai", description="aipref label to evaluate.")
    content_signal_key: str = "ai-train"
    on_optout: Literal["fail", "warn"] = "fail"
    on_conditional: Literal["fail", "warn", "pass"] = "warn"
    no_signal: Literal["pass", "unknown", "warn"] = "pass"
    no_signal_score: float = 0.8


class AiOptOutCriterion(Criterion):
    """Fails when any enabled signal refuses AI use of the content."""

    name: ClassVar[str] = "ai_optout"
    version: ClassVar[str] = "1.0.0"
    Params = AiOptOutParams
    params: AiOptOutParams

    def enabled(self, signal: str) -> bool:
        return bool(self.params.signals.get(signal, DEFAULT_SIGNALS.get(signal, False)))

    def required_evidence(self) -> set[str]:
        kinds: set[str] = set()
        for signal, evidence in SIGNAL_EVIDENCE.items():
            if self.enabled(signal):
                kinds.update(evidence)
        return kinds

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        found: list[dict[str, Any]] = []
        checked: list[str] = []
        unavailable: list[str] = []
        page = ctx.data("page")
        # The landing page as served: its headers and markup are where page-level opt-outs
        # are. A page not fetched (an error, robots.txt unavailable) or standing in for the
        # site (HTTP 5xx, a maintenance notice) shows none, which says nothing.
        page_read = (
            page is not None
            and not page.get("error")
            and not page.get("blocked_by_robots")
            and page.get("status") not in TRANSIENT_STATUSES
            and page.get("placeholder") != "maintenance"
        )

        def note(signal: str, value: str, detail: str, kind: str) -> None:
            found.append({"signal": signal, "value": value, "detail": detail, "evidence": ctx.ids(kind)})

        robots = ctx.data("robots")
        if robots is not None and robots.get("mode") == "parsed":
            agents = robots.get("ai_agents") or {}
            if self.enabled("robots_agents"):
                checked.append("robots_agents")
                catalog = ctx.knowledge.agents
                wanted = set(catalog.tokens(self.params.categories, include=self.params.agents))
                blocked = [t for t in agents.get("blocked", []) if t in wanted]
                explicit = [t for t in agents.get("explicitly_blocked", []) if t in wanted]
                if len(blocked) >= self.params.min_blocked and (explicit or not robots.get("wildcard_disallows_all")):
                    note(
                        "robots_agents",
                        DISALLOW,
                        f"robots.txt blocks {len(blocked)} AI agents: {', '.join(blocked[:8])}",
                        "robots",
                    )
            if self.enabled("wildcard_disallow") and robots.get("wildcard_disallows_all"):
                checked.append("wildcard_disallow")
                note("wildcard_disallow", DISALLOW, "robots.txt disallows all crawlers (User-agent: *)", "robots")
            if self.enabled("policy_token"):
                checked.append("policy_token")
                for token, info in (robots.get("policy_tokens") or {}).items():
                    if info.get("present") and info.get("allowed") is False:
                        note("policy_token", DISALLOW, f"{token}: {info.get('rule')}", "robots")
                    elif info.get("present") and info.get("allowed"):
                        note("policy_token", ALLOW, f"{token} allowed", "robots")
            if self.enabled("content_usage"):
                checked.append("content_usage")
                value = (robots.get("content_usage") or {}).get("effective", {}).get(self.params.usage_label)
                if value:
                    note("content_usage", value, f"Content-Usage {self.params.usage_label}={value}", "robots")
            if self.enabled("content_signal"):
                checked.append("content_signal")
                value = (robots.get("content_signals") or {}).get("effective", {}).get(self.params.content_signal_key)
                if value:
                    note("content_signal", value, f"Content-Signal {self.params.content_signal_key}={value}", "robots")
        elif robots is not None and robots.get("mode") == "allow_all":
            # No robots.txt (4xx): checked, and it contains no opt-out.
            checked.extend(
                s for s in ("robots_agents", "policy_token", "content_usage", "content_signal") if self.enabled(s)
            )
        elif any(self.enabled(s) for s in ("robots_agents", "policy_token", "content_usage", "content_signal")):
            unavailable.append("robots")

        if self.enabled("http_header"):
            if page is None or not page_read:
                unavailable.append("page")
            else:
                checked.append("http_header")
                header = (page.get("headers") or {}).get("content-usage")
                if isinstance(header, list):
                    header = ", ".join(header)
                value = parse_aipref(header).get(self.params.usage_label) if header else None
                if value:
                    note("http_header", value, f"Content-Usage header: {header}", "page")
        if self.enabled("tdmrep"):
            tdm = ctx.data("tdmrep")
            if tdm is None or (tdm.get("reservation") != 1 and _failed(tdm.get("well_known"))):
                unavailable.append("tdmrep")
            else:
                checked.append("tdmrep")
                if tdm.get("reservation") == 1:
                    note("tdmrep", DISALLOW, f"TDM rights reserved ({', '.join(tdm.get('sources', []))})", "tdmrep")
                elif tdm.get("reservation") == 0:
                    note("tdmrep", ALLOW, "TDM rights not reserved", "tdmrep")
        if self.enabled("noai_meta"):
            meta = ctx.data("html_meta")
            if meta is None or not page_read:
                unavailable.append("html_meta")
            else:
                checked.append("noai_meta")
                if meta.get("noai"):
                    note("noai_meta", DISALLOW, "noai robots directive", "html_meta")
        if self.enabled("ai_txt"):
            ai_txt = ctx.data("ai_txt")
            if ai_txt is None or _failed(ai_txt):
                unavailable.append("ai_txt")
            else:
                checked.append("ai_txt")
                if ai_txt.get("found") and ai_txt.get("text_disallowed"):
                    note("ai_txt", DISALLOW, "ai.txt disallows text", "ai_txt")
        conditional = False
        if self.enabled("rsl"):
            rsl = ctx.data("rsl")
            if rsl is None or (rsl.get("urls") and not rsl.get("found")):  # declared, not read
                unavailable.append("rsl")
            else:
                checked.append("rsl")
                if rsl.get("ai_train") == "prohibited":
                    note("rsl", DISALLOW, "RSL prohibits ai-train", "rsl")
                elif rsl.get("ai_train") == "permitted":
                    if rsl.get("payment_required"):
                        conditional = True
                        note("rsl", "conditional", f"RSL permits ai-train with payment: {rsl.get('payment')}", "rsl")
                    else:
                        note("rsl", ALLOW, "RSL permits ai-train", "rsl")
        if self.enabled("terms"):
            terms = ctx.data("terms")
            if terms is None or not page_read:  # the terms are found through the page's links
                unavailable.append("terms")
            else:
                checked.append("terms")
                if terms.get("prohibits_ai"):
                    note("terms", DISALLOW, "terms of use restrict AI / data mining", "terms")

        details = {"signals": found, "checked": checked, "unavailable": sorted(set(unavailable))}
        cite = sorted({e for item in found for e in item["evidence"]})
        refusals = [f for f in found if f["value"] == DISALLOW]
        permissions = [f for f in found if f["value"] == ALLOW]
        if refusals:
            message = "; ".join(f["detail"] for f in refusals[:3])
            return self.result(
                self.params.on_optout,
                score=0.0,
                confidence=0.9,
                details=details,
                evidence=cite,
                message=f"opt-out: {message}",
            )
        # robots.txt and the landing page are where sites say no: not read, nothing is known.
        # (A verification cut short keeps the earlier verdict instead.)
        channels = (("robots.txt", "robots"), ("the landing page", "page"))
        missed = [name for name, kind in channels if kind in unavailable]
        if missed:
            return self.result(
                Status.UNKNOWN,
                confidence=0.2,
                details=details,
                evidence=cite,
                message=f"no opt-out signal found, but {' and '.join(missed)} could not be read",
            )
        if conditional:
            return self.result(
                self.params.on_conditional,
                score=0.4,
                confidence=0.8,
                details=details,
                evidence=cite,
                message="AI use is subject to conditions (payment)",
            )
        if permissions:
            return self.result(
                Status.PASS,
                score=1.0,
                confidence=0.9,
                details=details,
                evidence=cite,
                message="explicit permission: " + "; ".join(f["detail"] for f in permissions[:3]),
            )
        if not checked:
            return self.result(
                Status.UNKNOWN, confidence=0.0, details=details, message="no opt-out signal could be checked"
            )
        confidence = 0.6 if not unavailable else 0.4
        score = self.params.no_signal_score if self.params.no_signal != "unknown" else None
        return self.result(
            self.params.no_signal,
            score=score,
            confidence=confidence,
            details=details,
            evidence=ctx.ids(*sorted({k for s in checked for k in SIGNAL_EVIDENCE[s]})),
            message=f"no opt-out signal found ({counted(len(checked), 'signal')} checked)",
        )


def _failed(fetch: dict[str, Any] | None) -> bool:
    """Whether the fetch of a well-known file failed: not fetched, or a temporary status (not 4xx: no file)."""
    if not fetch:
        return False
    return bool(fetch.get("error")) or fetch.get("status") in TRANSIENT_STATUSES
