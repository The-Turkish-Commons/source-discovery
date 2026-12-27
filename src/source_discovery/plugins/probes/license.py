"""Licence probe: gathers licence statements from metadata, markup, text and claims.

It also records statements that the licence covers a compilation and not the works in it
(``contents_not_covered``): a web corpus licensed under CC0 or ODC-By whose card says that its
makers do not own the texts, or that their use is also subject to Common Crawl's terms of use.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.errors import PluginError
from source_discovery.core.licenses import LicenseDef
from source_discovery.core.models import ArtifactRef, EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.core.text import HtmlDocument
from source_discovery.core.urls import host_matches, host_of
from source_discovery.verification.base import Probe, ProbeContext

DEFAULT_LINK_PATTERN = (
    r"licen[cs]|lisans|telif|copyright|creative\s*commons|açık\s+veri|open\s+data|"
    r"nutzungsrecht|lizenz|droits?\s+d.auteur|derechos"
)

METHOD_CONFIDENCE = {
    "rel_license": 0.95,
    "jsonld": 0.9,
    "declared": 0.85,
    "meta": 0.8,
    "license_page": 0.75,
    "footer": 0.7,
    "main_text": 0.55,
}

ALL_RIGHTS_RESERVED = "LicenseRef-All-Rights-Reserved"

# Statements that the licence covers a compilation (its selection, packaging, metadata or
# annotations) and not the works collected in it, which stay their authors'. Corpora built from
# crawled web pages say so on their cards: OSCAR and HPLT, that they do not own the texts and
# license only the packaging; FineWeb and C4, that use is also subject to Common Crawl's terms.
# They are precise on purpose: "authors retain copyright" beside a CC BY licence is not one.
DEFAULT_CONTENTS_NOT_COVERED = [
    r"\b(?:we|i)\s+(?:do\s+not|don['’]t)\s+(?:own|hold)\s+(?:the\s+)?(?:copyrights?\s+(?:in|of|to|on|for)\s+)?"
    r"(?:any\s+(?:of\s+)?)?(?:the\s+)?(?:texts?|contents?|documents?|materials?|articles?|works?)\b",
    r"\blicen[cs]e\s+(?:only\s+)?the\s+(?:actual\s+)?packaging\b",
    r"\bcommon\s*crawl(?:\s+foundation)?(?:['’]s)?\s+terms\s+of\s+use\b",
    r"\b(?:does|do)\s+not\s+(?:apply|extend)\s+to\s+the\s+(?:underlying|original|source|individual|crawled|scraped)\s+"
    r"(?:texts?|contents?|documents?|works?|web\s*pages?|articles?)\b",
    r"\b(?:copyright|rights?)\s+(?:of|in|to|on|over)\s+the\s+(?:underlying|original|source|individual|crawled|"
    r"scraped|collected)\s+(?:texts?|contents?|documents?|works?|web\s*pages?|articles?)\s+"
    r"(?:remains?|belongs?|stays?|rests?|lies|(?:is|are)\s+retained)\b",
    r"\b(?:texts?|contents?|articles?|documents?)\s+(?:remains?|are|is)\s+(?:the\s+)?(?:property|copyright)\s+of\s+"
    r"(?:their|the)\s+(?:original|respective)\s+(?:copyright\s+|rights?\s+)?(?:owners?|holders?|publishers?|sources?)\b",
    r"\b(?:metinlerin|[iİ][çc]eriklerin|verilerin|belgelerin)\s+sahibi\s+de[ğg]il(?:iz|dir)\b",
    r"\bcommon\s*crawl\S{0,4}\s+kullan[ıi]m\s+(?:ko[şs]ullar|[şs]artlar)",
    r"\b(?:metin|[iİ][çc]erik|haber|makale|belge)\w*\s+(?:telif\s+)?haklar[ıi]\s+(?:orijinal|as[ıi]l|ilgili|kaynak)\s+"
    r"(?:\w+\s+)?(?:sahip|yay[ıi]nc[ıi]|kaynak|site|kurum)\w*\s+aittir\b",
]
MAX_CONTENTS_STATEMENTS = 5


class LicenseParams(Params):
    scan_footer: bool = True
    scan_main_text: bool = True
    follow_license_links: bool = True
    max_license_pages: int = 2
    link_pattern: str = DEFAULT_LINK_PATTERN
    method_confidence: dict[str, float] = Field(default_factory=lambda: dict(METHOD_CONFIDENCE))
    contents_not_covered_phrases: list[str] = Field(
        default_factory=lambda: list(DEFAULT_CONTENTS_NOT_COVERED),
        description=(
            "Patterns of statements that the licence covers a compilation and not the works in it "
            "('we do not own any of the text', 'subject to Common Crawl's terms of use'), looked for "
            "in the texts read for licences. Found ones are kept as evidence (contents_not_covered); "
            "the licence criterion's on_contents_not_covered decides what they mean."
        ),
    )
    uploaded_by_users: dict[str, float] = Field(
        default_factory=lambda: {"archive.org": 0.45, "huggingface.co": 0.75},
        description=(
            "Hosts (patterns) where anyone can upload a record and state its licence: the "
            "statement is the uploader's, who is not necessarily the rights holder. The "
            "confidence of licences found for records on these hosts is capped at the value; "
            "below the licence criterion's min_confidence the result is a warning."
        ),
    )


class LicenseProbe(Probe):
    """Finds licences declared for the source and selects the most reliable one."""

    name: ClassVar[str] = "license"
    provides: ClassVar[str] = "license"
    version: ClassVar[str] = "1.1.0"
    Params = LicenseParams
    params: LicenseParams

    def setup(self) -> None:
        super().setup()
        phrases = self.params.contents_not_covered_phrases
        try:
            self._contents = re.compile("|".join(f"(?:{p})" for p in phrases), re.IGNORECASE) if phrases else None
        except re.error as exc:
            raise PluginError(f"invalid parameters for probe '{self.id}': contents_not_covered_phrases: {exc}") from exc

    def _candidate(
        self,
        definition: LicenseDef,
        method: str,
        location: str,
        *,
        url: str | None = None,
        excerpt: dict[str, Any] | None = None,
        raw: str | None = None,
    ) -> dict[str, Any]:
        return {
            "id": definition.id,
            "name": definition.name,
            "family": definition.family,
            "attributes": dict(definition.attributes),
            "review": definition.review,
            "spdx": definition.spdx,
            "method": method,
            "location": location,
            "url": url,
            "raw": raw,
            "excerpt": excerpt,
            "confidence": self.params.method_confidence.get(method, 0.5),
        }

    def _scan_text(
        self, ctx: ProbeContext, text: str, method: str, location: str, artifact: ArtifactRef | None, url: str | None
    ) -> list[dict[str, Any]]:
        found = []
        for match in ctx.knowledge.licenses.match_text(text):
            excerpt = ctx.excerpt(artifact, text, match.start, match.end)
            found.append(self._candidate(match.license, method, location, url=url, excerpt=excerpt, raw=match.matched))
        return found

    def _scan_contents(
        self,
        ctx: ProbeContext,
        text: str,
        location: str,
        artifact: ArtifactRef | None,
        url: str | None,
        found: list[dict[str, Any]],
    ) -> None:
        """Statements in *text* that the licence covers a compilation, not the works in it."""
        if self._contents is None:
            return
        for match in self._contents.finditer(text):
            if len(found) >= MAX_CONTENTS_STATEMENTS:
                return
            phrase = re.sub(r"\s+", " ", match.group(0)).strip()
            if any(item["phrase"].casefold() == phrase.casefold() for item in found):
                continue
            found.append(
                {
                    "phrase": phrase,
                    "location": location,
                    "url": url,
                    **ctx.excerpt(artifact, text, match.start(), match.end()),
                }
            )

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        kb = ctx.knowledge.licenses
        declared = await ctx.require("declared")
        meta = await ctx.require("html_meta")
        document = await ctx.document()
        landing = await ctx.landing()
        candidates: list[dict[str, Any]] = []
        statements: list[dict[str, Any]] = []
        derived = [e.id for e in (declared, meta) if e is not None]
        artifacts: list[ArtifactRef | None] = [ctx.landing_artifact]

        if declared is not None and not declared.is_error:
            for item in declared.data.get("licenses", []):
                definition = kb.get(item.get("id")) if item.get("id") else None
                if definition is not None:
                    candidates.append(
                        self._candidate(
                            definition,
                            "declared",
                            f"claim:{item.get('discoverer')}",
                            raw=str(item.get("raw")),
                        )
                    )
        if meta is not None and not meta.is_error and meta.data.get("html"):
            for url in meta.data.get("license_links", []):
                definition = kb.match_url(url)
                if definition is not None:
                    candidates.append(self._candidate(definition, "rel_license", "link[rel=license]", url=url))
            for value in meta.data.get("jsonld_licenses", []):
                definition = kb.resolve(value)
                if definition is not None:
                    candidates.append(self._candidate(definition, "jsonld", "json-ld license", raw=value))
            for value in meta.data.get("rights", []):
                definition = kb.resolve(value)
                if definition is not None:
                    candidates.append(self._candidate(definition, "meta", "meta rights", raw=value))
                else:
                    candidates.extend(self._scan_text(ctx, value, "meta", "meta rights", None, None))
                self._scan_contents(ctx, str(value), "meta rights", None, None, statements)

        license_pages: list[dict[str, Any]] = []
        if document is not None and landing is not None:
            if self.params.scan_footer:
                footer = document.footer_text()
                candidates.extend(
                    self._scan_text(ctx, footer, "footer", "footer", ctx.landing_artifact, landing.final_url)
                )
                self._scan_contents(ctx, footer, "footer", ctx.landing_artifact, landing.final_url, statements)
            if self.params.scan_main_text:
                main = document.main_text()
                candidates.extend(
                    self._scan_text(ctx, main, "main_text", "main text", ctx.landing_artifact, landing.final_url)
                )
                self._scan_contents(ctx, main, "main text", ctx.landing_artifact, landing.final_url, statements)
            if self.params.follow_license_links and self.params.max_license_pages > 0:
                for url in self._license_links(document):
                    result, ref = await ctx.fetch(url)
                    license_pages.append(
                        {
                            "url": url,
                            "status": result.status,
                            "error": result.error,
                            "artifact": ref.sha256 if ref else None,
                        }
                    )
                    if not result.ok:
                        continue
                    artifacts.append(ref)
                    definition = kb.match_url(result.final_url)
                    if definition is not None:
                        candidates.append(
                            self._candidate(definition, "rel_license", "linked licence URL", url=result.final_url)
                        )
                        continue
                    text = (
                        HtmlDocument(result.text(), base_url=result.final_url).main_text()
                        if result.is_html
                        else result.text()
                    )
                    candidates.extend(
                        self._scan_text(ctx, text[:200_000], "license_page", "licence page", ref, result.final_url)
                    )
                    self._scan_contents(ctx, text[:200_000], "licence page", ref, result.final_url, statements)
        return self._summarise(ctx, candidates, license_pages, artifacts, derived, statements)

    @staticmethod
    def _conflicting(ctx: ProbeContext, primary: dict[str, Any] | None, items: list[dict[str, Any]]) -> bool:
        """Whether other statements contradict the primary licence.

        A statement of another family contradicts it when it is about as strong, or when it is
        more restrictive (a "non-commercial" notice beside a CC BY-SA link). Weaker mentions of
        more open licences do not: a copyright policy page usually names several licences
        (public-domain texts, CC0 data …) besides the one the site's pages carry.
        """
        if primary is None:
            return False
        kb = ctx.knowledge.licenses

        def openness(candidate: dict[str, Any]) -> float:
            return kb.openness(kb.get(candidate["id"]))

        mine = openness(primary)
        for candidate in items:
            if candidate["family"] == primary["family"]:
                continue
            if candidate["confidence"] >= primary["confidence"] - 0.1 or openness(candidate) < mine:
                return True
        return False

    def _license_links(self, document: HtmlDocument) -> list[str]:
        pattern = re.compile(self.params.link_pattern, re.IGNORECASE)
        base_host = host_of(document.base_url) if document.base_url else None
        links: list[str] = []
        for anchor in document.anchors:
            url = anchor.url
            if not url or url in links:
                continue
            if "creativecommons.org" in url or "opendatacommons.org" in url:
                continue  # recognised directly from the URL
            if base_host and host_of(url) != base_host:
                continue
            if pattern.search(anchor.text or "") or pattern.search(url):
                links.append(url)
            if len(links) >= self.params.max_license_pages:
                break
        return links

    def _summarise(
        self,
        ctx: ProbeContext,
        candidates: list[dict[str, Any]],
        license_pages: list[dict[str, Any]],
        artifacts: list[ArtifactRef | None],
        derived: list[str],
        statements: list[dict[str, Any]] | None = None,
    ) -> EvidenceDraft:
        # Deduplicate identical (id, method, location) findings.
        unique: dict[tuple[str, str, str], dict[str, Any]] = {}
        for candidate in candidates:
            unique.setdefault((candidate["id"], candidate["method"], candidate["location"]), candidate)
        items = list(unique.values())
        open_items = [c for c in items if c["id"] != ALL_RIGHTS_RESERVED]
        arr_items = [c for c in items if c["id"] == ALL_RIGHTS_RESERVED]

        def rank(candidate: dict[str, Any]) -> tuple[float, int, int]:
            support = sum(1 for c in items if c["id"] == candidate["id"])
            specific = 1 if candidate["spdx"] else 0
            return (candidate["confidence"], specific, support)

        cap = None
        if ctx.scope == "record":
            cap = next(
                (v for pattern, v in self.params.uploaded_by_users.items() if host_matches(ctx.source.host, pattern)),
                None,
            )
        if cap is not None:
            for candidate in items:
                if candidate["confidence"] > cap:
                    candidate["confidence"] = cap
                candidate["uploader_declared"] = True
        primary = max(open_items, key=rank) if open_items else (max(arr_items, key=rank) if arr_items else None)
        families = sorted({c["family"] for c in open_items})
        conflict = self._conflicting(ctx, primary, open_items)
        confidence = 0.0
        notes: list[str] = []
        if primary is not None:
            confidence = float(primary["confidence"])
            if conflict:
                confidence *= 0.7
                notes.append("licence statements of different families were found")
            if arr_items and primary["id"] != ALL_RIGHTS_RESERVED:
                confidence *= 0.85
                notes.append("an 'all rights reserved' notice is also present (often site chrome)")
            if primary.get("review"):
                notes.append("licence requires manual review")
            if primary.get("uploader_declared"):
                notes.append(f"stated by the uploader on {ctx.source.host}, not necessarily the rights holder")
        if statements:
            notes.append("the source says its licence covers the compilation, not the works in it")
        data: dict[str, Any] = {
            "primary": primary,
            "candidates": items[:50],
            "ids": sorted({c["id"] for c in items}),
            "families": families,
            "conflict": conflict,
            "all_rights_reserved": bool(arr_items),
            "found": bool(items),
            "license_pages": license_pages,
            "contents_not_covered": list(statements or []),
            "notes": notes,
        }
        return self.draft(
            ctx,
            data,
            artifacts=artifacts,
            derived_from=derived,
            confidence=confidence if items else 0.5,
            method="observation",
        )
