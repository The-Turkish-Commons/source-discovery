"""Terms probe: finds terms-of-use pages and scans them for usage restrictions.

Phrase lists are multilingual and configurable. A restriction is reported when a
restriction phrase occurs near a topic phrase (e.g. "prohibited" near "text and
data mining"). Findings are heuristics with verifiable excerpts, not legal advice.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.models import ArtifactRef, EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.core.text import HtmlDocument
from source_discovery.core.urls import host_of, origin_of
from source_discovery.verification.base import Probe, ProbeContext

DEFAULT_LINK_PATTERN = (
    r"terms|conditions|legal|disclaimer|copyright|imprint|impressum|kullan[ıi]m\s+(?:ko[şs]ullar[ıi]|"
    r"[şs]artlar[ıi])|yasal\s+uyar[ıi]|telif|hukuki|site\s+politikas[ıi]|nutzungsbedingungen|"
    r"conditions\s+d.utilisation|mentions\s+l[ée]gales|t[ée]rminos|aviso\s+legal|condizioni"
)

DEFAULT_PROHIBITION = [
    r"prohibit\w*",
    r"not\s+(?:be\s+)?(?:permitted|allowed)",
    r"may\s+not",
    r"must\s+not",
    r"forbidden",
    r"without\s+(?:the\s+)?(?:prior\s+)?(?:express\s+)?(?:written\s+)?(?:permission|consent)",
    r"reserve\w*\s+(?:the\s+)?right",
    r"opt(?:s|ed)?[\s\-]out",
    r"yasakt[ıi]r",
    r"yasaklanm[ıi][şs]t[ıi]r",
    r"izin\s+verilmez",
    r"izinsiz",
    r"kullan[ıi]lamaz",
    r"izin\s+al[ıi]nmadan",
    r"yaz[ıi]l[ıi]\s+izni?\s+olmadan",
    r"[çc]o[ğg]alt[ıi]lamaz",
    r"kopyalanamaz",
    r"verboten",
    r"untersagt",
    r"interdit\w*",
    r"prohib\w*",
    r"not\s+for\s+(?:bulk|mass|automated|systematic)\b",
    r"do\s+not\s+(?:bulk|mass|systematically|scrape|crawl|harvest|download|use)\b",
    r"kullan[ıi]lmaz",
    r"yap[ıi]lmaz",
    r"indirilmez",
    r"[çc]ekilmez",
]
DEFAULT_TOPICS: dict[str, list[str]] = {
    "ai": [
        r"artificial\s+intelligence",
        r"\bA\.?I\.?\b(?:\s+(?:training|models?|systems?))?",
        r"machine\s+learning",
        r"(?:large\s+)?language\s+models?",
        r"\bLLMs?\b",
        r"text\s+and\s+data\s+mining",
        r"\bTDM\b",
        r"data\s+mining",
        r"train(?:ing)?\s+(?:of\s+)?(?:AI|models?)",
        r"yapay\s+zek[aâ]",
        r"makine\s+[öo][ğg]renme\w*",
        r"veri\s+madencili[ğg]\w*",
        r"metin\s+ve\s+veri\s+madencili[ğg]\w*",
        r"dil\s+modell?\w*",
        r"künstliche\s+intelligenz",
        r"intelligence\s+artificielle",
    ],
    "scraping": [
        r"scrap(?:e|ing|er)",
        r"crawl(?:er|ing)?",
        r"spider",
        r"\brobots?\b",
        r"\bbots?\b",
        r"automated\s+(?:means|access|tools?|systems?)",
        r"otomatik\s+(?:ara[çc]|y[öo]ntem|program|sistem)\w*",
        r"veri\s+kaz[ıi]ma",
        r"kaz[ıi]y[ıi]c[ıi]",
        r"[öo]r[üu]mcek",
        r"harvest(?:ing|er|ed)?\b",
        r"bulk[\s\-]+(?:download\w*|harvest\w*|collect\w*|scrap\w*|retriev\w*)",
        r"toplu\s+(?:veri|indir\w*|[çc]ek\w*|eri[şs]\w*)",
        r"\btarama\b",
        r"ar[şs]ivleme",
    ],
    "reproduction": [
        r"reproduc\w*",
        r"\bcop(?:y|ied|ying)\b",
        r"republish\w*",
        r"redistribut\w*",
        r"[çc]o[ğg]alt\w*",
        r"kopyala\w*",
        r"yeniden\s+yay[ıi]mla\w*",
        r"al[ıi]nt[ıi]\w*",
        r"iktibas",
    ],
    "commercial": [r"commercial", r"ticari", r"kommerziell", r"commercial\w*"],
}
# In robots.txt comments and llms.txt, AI tools are often the addressees ("search guide for AI
# assistants"): only the use of content for training counts as an AI restriction there.
DEFAULT_STATEMENT_AI = [
    r"train(?:ing|ed)?\s+(?:of\s+|on\s+)?(?:an?\s+)?(?:AI|artificial|machine|models?|LLMs?|(?:large\s+)?language\s+models?|neural)\b",
    r"\b(?:AI|model|LLM)\s+training",
    r"machine\s+learning",
    r"text\s+and\s+data\s+mining",
    r"\bTDM\b",
    r"data\s+mining",
    r"yapay\s+zek[aâ]\w*\s+(?:model\w*\s+)?e[ğg]it\w*",
    r"(?:dil\s+)?model\w*\s+e[ğg]it\w*",
    r"makine\s+[öo][ğg]renme\w*",
    r"veri\s+madencili[ğg]\w*",
]

DEFAULT_PERMISSIONS = [
    r"may\s+be\s+(?:freely\s+)?(?:re)?used",
    r"free(?:ly)?\s+to\s+(?:use|share|reuse)",
    r"(?:open|free)\s+licen[cs]e",
    r"creative\s+commons",
    r"public\s+domain",
    r"serbest[çc]e\s+(?:kullan[ıi]labilir|payla[şs][ıi]labilir)",
    r"kaynak\s+g[öo]sterilerek",
    r"kaynak\s+belirtilerek",
    r"izin\s+almaks[ıi]z[ıi]n\s+kullan",
    r"kamu\s+mal[ıi]",
]
DEFAULT_ATTRIBUTION = [
    r"attribut\w*",
    r"credit\s+(?:the|must)",
    r"kaynak\s+g[öo]ster\w*",
    r"at[ıi]f",
    r"kaynak\s+belirt\w*",
    r"namensnennung",
]


class TermsParams(Params):
    link_pattern: str = DEFAULT_LINK_PATTERN
    max_pages: int = 2
    window: int = Field(default=200, description="Characters around a topic phrase searched for restrictions.")
    prohibition_phrases: list[str] = Field(default_factory=lambda: list(DEFAULT_PROHIBITION))
    topics: dict[str, list[str]] = Field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_TOPICS.items()})
    permission_phrases: list[str] = Field(default_factory=lambda: list(DEFAULT_PERMISSIONS))
    attribution_phrases: list[str] = Field(default_factory=lambda: list(DEFAULT_ATTRIBUTION))
    scan_footer: bool = True
    max_matches: int = 20
    scan_robots_comments: bool = Field(
        default=True,
        description=(
            "Scan the comments of the host's robots.txt: some sites state their rules for automated "
            "tools there ('not for bulk harvesting, crawling or archiving')."
        ),
    )
    scan_llms_txt: bool = Field(
        default=True, description="Scan the host's /llms.txt, where sites address AI tools, for restrictions."
    )
    statement_ai_phrases: list[str] = Field(
        default_factory=lambda: list(DEFAULT_STATEMENT_AI),
        description=(
            "The 'ai' topic in robots.txt comments and llms.txt, which address AI tools: only training "
            "and data mining, not every mention of AI."
        ),
    )


def _combine(patterns: list[str]) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)


class TermsProbe(Probe):
    """Locates terms/legal pages and reports restriction and permission statements."""

    name: ClassVar[str] = "terms"
    provides: ClassVar[str] = "terms"
    version: ClassVar[str] = "1.0.0"
    Params = TermsParams
    params: TermsParams

    def setup(self) -> None:
        super().setup()
        self._prohibition = _combine(self.params.prohibition_phrases)
        self._topics = {k: _combine(v) for k, v in self.params.topics.items() if v}
        self._statement_topics = dict(self._topics)
        if self.params.statement_ai_phrases:
            self._statement_topics["ai"] = _combine(self.params.statement_ai_phrases)
        self._permission = _combine(self.params.permission_phrases)
        self._attribution = _combine(self.params.attribution_phrases)
        self._links = re.compile(self.params.link_pattern, re.IGNORECASE)

    def _links_to_follow(self, document: HtmlDocument) -> list[str]:
        base_host = host_of(document.base_url) if document.base_url else None
        found: list[tuple[int, str]] = []
        for anchor in document.anchors:
            url = anchor.url
            if not url or (base_host and host_of(url) != base_host):
                continue
            matched = self._links.search(anchor.text or "") or self._links.search(url.rsplit("/", 1)[-1])
            if matched and url not in [u for _, u in found]:
                found.append((0 if anchor.in_footer else 1, url))
        found.sort(key=lambda item: item[0])
        return [u for _, u in found[: self.params.max_pages]]

    def _scan(
        self,
        ctx: ProbeContext,
        text: str,
        url: str,
        artifact: ArtifactRef | None,
        matches: list[dict[str, Any]],
        flags: dict[str, bool],
        topics: dict[str, re.Pattern[str]] | None = None,
    ) -> None:
        window = self.params.window
        for topic, pattern in (topics or self._topics).items():
            for match in pattern.finditer(text):
                lo, hi = max(0, match.start() - window), min(len(text), match.end() + window)
                if self._prohibition.search(text[lo:hi]):
                    flags[f"prohibits_{topic}"] = True
                    if len(matches) < self.params.max_matches:
                        matches.append(
                            {
                                "category": f"prohibits_{topic}",
                                "url": url,
                                **ctx.excerpt(artifact, text, match.start(), match.end()),
                            }
                        )
                    break
        for name, pattern in (("permits_reuse", self._permission), ("requires_attribution", self._attribution)):
            found = pattern.search(text)
            if found:
                flags[name] = True
                if len(matches) < self.params.max_matches:
                    matches.append(
                        {"category": name, "url": url, **ctx.excerpt(artifact, text, found.start(), found.end())}
                    )

    async def _statements(
        self,
        ctx: ProbeContext,
        matches: list[dict[str, Any]],
        flags: dict[str, bool],
        artifacts: list[ArtifactRef | None],
    ) -> list[dict[str, Any]]:
        """Scan what the host tells automated tools: robots.txt comments and llms.txt."""
        origin = origin_of(ctx.source.uri)
        found: list[dict[str, Any]] = []
        wanted = [("robots.txt comments", "/robots.txt")] if self.params.scan_robots_comments else []
        if self.params.scan_llms_txt:
            wanted.append(("llms.txt", "/llms.txt"))
        for kind, path in wanted:
            if path == "/robots.txt":  # the fetcher's copy, fetched once per run
                found_robots = (await ctx.fetcher.robots(ctx.source.uri)).result
                if found_robots is None or not found_robots.ok or not found_robots.content:
                    continue
                result = found_robots
                ref = ctx.archive(result.content, media_type=result.media_type or "text/plain", url=result.final_url)
            else:
                result, ref = await ctx.fetch(origin + path, max_bytes=500_000)
            if not result.ok or result.is_html:  # some sites answer unknown paths with their home page
                continue
            body = result.text()
            if path == "/robots.txt":
                body = "\n".join(line.split("#", 1)[1].strip() for line in body.splitlines() if "#" in line)
            if not body.strip():
                continue
            artifacts.append(ref)
            local: dict[str, bool] = {}
            self._scan(ctx, body[:300_000], result.final_url, ref, matches, local, self._statement_topics)
            flags.update(local)
            found.append({"url": result.final_url, "kind": kind, "chars": len(body), "flags": sorted(local)})
        return found

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        document = await ctx.document()
        landing = await ctx.landing()
        pages: list[dict[str, Any]] = []
        matches: list[dict[str, Any]] = []
        flags: dict[str, bool] = {}
        artifacts: list[ArtifactRef | None] = []
        if document is not None and landing is not None:
            if self.params.scan_footer:
                self._scan(ctx, document.footer_text(), landing.final_url, ctx.landing_artifact, matches, flags)
            for url in self._links_to_follow(document):
                result, ref = await ctx.fetch(url)
                entry: dict[str, Any] = {
                    "url": url,
                    "status": result.status,
                    "error": result.error,
                    "artifact": ref.sha256 if ref else None,
                }
                pages.append(entry)
                if not result.ok:
                    continue
                artifacts.append(ref)
                if result.is_html:
                    page = HtmlDocument(result.text(), base_url=result.final_url)
                    entry["title"] = page.title
                    text = page.main_text()
                else:
                    text = result.text()
                self._scan(ctx, text[:300_000], result.final_url, ref, matches, flags)
        found = any(p.get("status") == 200 for p in pages)
        # Terms were read (a page, or restrictions in the footer): what they do not restrict is
        # known. robots.txt comments and llms.txt only add restrictions.
        checked = found or bool(flags)
        # Where each finding is stated: the terms (pages, footer), robots.txt comments, llms.txt.
        stated_in: dict[str, list[str]] = {name: ["terms of use"] for name in flags}
        statements = await self._statements(ctx, matches, flags, artifacts)
        for statement in statements:
            for name in statement["flags"]:
                stated_in.setdefault(name, []).append(statement["kind"])

        def flag(name: str) -> bool | None:
            if flags.get(name):
                return True
            return False if checked else None

        data: dict[str, Any] = {
            "found": found,
            "pages": pages,
            "prohibits_ai": flag("prohibits_ai"),
            "prohibits_scraping": flag("prohibits_scraping"),
            "prohibits_reproduction": flag("prohibits_reproduction"),
            "prohibits_commercial": flag("prohibits_commercial"),
            "permits_reuse": flag("permits_reuse"),
            "requires_attribution": flag("requires_attribution"),
            "matches": matches,
            # robots.txt comments and llms.txt: what the site tells automated tools.
            "statements": statements,
            "stated_in": stated_in,
        }
        return self.draft(
            ctx,
            data,
            artifacts=[ctx.landing_artifact, *artifacts],
            method="heuristic",
            confidence=0.6 if found else 0.3,
        )
