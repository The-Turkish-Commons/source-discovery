"""Verification layer interfaces: probes collect evidence, criteria judge it.

Probes are the only components that touch the network during verification. Each
probe provides one *evidence kind* and may depend on other kinds through
:meth:`ProbeContext.require`. Criteria are pure functions of evidence (and of other
criteria results) and never perform I/O, which makes every judgement reproducible
from stored evidence.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import unquote, urlsplit

from source_discovery.config.schema import HttpConfig, VerificationConfig
from source_discovery.core.errors import SourceDiscoveryError
from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.languages import (
    known_language,
    normalize_languages,
    path_language,
    sibling_languages,
    tag_language,
)
from source_discovery.core.models import (
    ArtifactRef,
    CriterionResult,
    Evidence,
    EvidenceDraft,
    Source,
    Status,
)
from source_discovery.core.plugin import Plugin, PluginKind
from source_discovery.core.sitemaps import SITEMAP_MAX_BYTES, read_sitemap
from source_discovery.core.text import HtmlDocument, strip_shared_lines
from source_discovery.core.urls import host_matches, host_of, origin_of
from source_discovery.evidence.base import EvidenceStore
from source_discovery.http.fetcher import Fetcher, FetchResult
from source_discovery.render import Renderer, RenderUnavailable, looks_like_app_shell
from source_discovery.rules.context import build_context

if TYPE_CHECKING:
    from source_discovery.extract.documents import Extracted

__all__ = [
    "Criterion",
    "CriterionContext",
    "Probe",
    "ProbeContext",
    "ProbeCycleError",
    "Sample",
    "record_segments",
    "select_sample_links",
]

logger = logging.getLogger(__name__)
_OCR_WARNED: set[str] = set()  # reasons OCR was unavailable that were logged already

_current_probe: contextvars.ContextVar[str | None] = contextvars.ContextVar("probe", default=None)

_SKIP_EXTENSIONS = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|ico|bmp|tiff?|mp[34]|m4a|wav|ogg|webm|avi|mov|zip|gz|tgz|"
    r"bz2|xz|7z|rar|exe|dmg|apk|iso|css|js|woff2?|ttf|eot|pdf|docx?|xlsx?|pptx?|odt|ods)$",
    re.IGNORECASE,
)
_SKIP_PATHS = re.compile(
    r"/(?:login|logout|signin|sign-in|signup|register|giris|uye-ol|kayit|cart|basket|sepet|"
    r"checkout|search|arama|wp-admin|wp-login|admin|account|hesabim|feed|rss|atom|print|"
    r"share|tag|etiket|calendar|takvim)(?:/|$|\?|\.)",
    re.IGNORECASE,
)
# Links that switch the interface language (often through a cookie) or act on a page.
_SKIP_SWITCH = re.compile(
    r"/(?:lang|language|languages|culture|locale|setlang|set-?language|change-?language|"
    r"switch-?language|dil-?degistir)(?:/|$|\?|\.)",
    re.IGNORECASE,
)
_SKIP_QUERY = re.compile(
    r"(?:^|&)(?:lang|language|culture|locale|hl|setlang|ln|dil|action|veaction|oldid|diff|"
    r"printable|redlink|returnto|search|uselang|useskin|mobileaction|replytocom)=",
    re.IGNORECASE,
)
# MediaWiki pages outside the main namespace (Special:, Özel:, Talk:, Category: …).
_WIKI_PATH = re.compile(r"/(?:wiki|index\.php)/", re.IGNORECASE)
_WIKI_NAMESPACE = re.compile(r"^[^\W\d_]+(?:_[^\W\d_]+)?:.", re.UNICODE)


def _skip_link(url: str) -> bool:
    """Whether a link leads to something other than content (assets, accounts, switches)."""
    parts = urlsplit(url)
    path = parts.path
    if _SKIP_EXTENSIONS.search(path) or _SKIP_PATHS.search(path) or _SKIP_SWITCH.search(path):
        return True
    if parts.query and _SKIP_QUERY.search(parts.query):
        return True
    wiki = _WIKI_PATH.search(path)
    if wiki or "title=" in parts.query:
        # The page title follows /wiki/ and may contain slashes (subpages: Özel:ÖnekDizini/B).
        title = unquote(path[wiki.end() :]) if wiki else ""
        if "title=" in parts.query:
            title = unquote(parts.query.split("title=", 1)[1].split("&", 1)[0])
        if _WIKI_NAMESPACE.match(title):
            return True
    return False


_DOCUMENT_PATH = re.compile(r"\.(?:pdf|docx|odt|epub|rtf)$", re.IGNORECASE)


def language_alternates(document: HtmlDocument) -> dict[str, str]:
    """The page's versions in other languages: ``{language: URL}`` from ``hreflang`` links."""
    found: dict[str, str] = {}
    for link in document.links_with_rel("alternate"):
        tag = (link.get("hreflang") or "").strip()
        url = document.absolute(link.get("href"))
        code = tag_language(tag) if tag and tag.lower() != "x-default" else None
        if code and url and code not in found:
            found[code] = url
    return found


def select_document_links(document: HtmlDocument, count: int, within: list[str] | None = None) -> list[tuple[str, str]]:
    """``(url, file name)`` of documents (PDF, Word, OpenDocument, EPUB, RTF) a page offers.

    First the documents declared in the page's metadata (``citation_pdf_url`` of scholarly
    pages, ``<link rel="alternate" type="application/pdf">``), then links whose path ends
    with a document extension, on the page's site. *within* keeps a record's links only.
    """
    if count <= 0 or not document.base_url:
        return []
    site = host_of(document.base_url).removeprefix("www.")
    found: dict[str, str] = {}
    declared = document.meta_values("citation_pdf_url") + [
        link.get("href", "") for link in document.links_with_rel("alternate") if "pdf" in link.get("type", "").lower()
    ]
    for href in declared:
        url = document.absolute(href)
        if url and url not in found:
            name = urlsplit(url).path.rsplit("/", 1)[-1] or "document"
            found[url] = name if _DOCUMENT_PATH.search(name) else f"{name}.pdf"
    for anchor in document.anchors:
        url = anchor.url
        if not url or url in found:
            continue
        try:
            host = host_of(url).removeprefix("www.")
        except ValueError:
            continue
        path = urlsplit(url).path
        if not _DOCUMENT_PATH.search(path) or not (host == site or host.endswith("." + site)):
            continue
        if within is not None and not _within(path, within):
            continue
        found[url] = unquote(path.rsplit("/", 1)[-1])
    return list(found.items())[:count]


class ProbeCycleError(SourceDiscoveryError):
    """Raised when probes require each other in a cycle."""


@dataclass
class Sample:
    """A sampled page of a source, or a sample of a record's content (``kind='content'``)."""

    url: str
    result: FetchResult | None
    document: HtmlDocument | None
    text: str
    artifact: ArtifactRef | None
    kind: str = "page"
    ocr: bool = False  # the text was read from scanned pages


def _segments(path: str) -> list[str]:
    return [part.lower() for part in path.split("/") if part]


_HOME_SEGMENT = re.compile(
    r"(?:index|default|home|main|anasayfa|start|portal)(?:\.[a-z0-9]{2,5})?|[a-z]{2,3}(?:[-_][a-z]{2,4})?",
    re.IGNORECASE,
)


def _is_home_segment(segment: str) -> bool:
    """``/tr``, ``/en-us``, ``/index.php``, ``/anasayfa``: the site's home page, not a record."""
    if not _HOME_SEGMENT.fullmatch(segment):
        return False
    if "." in segment or not segment[:3].isalpha() or len(segment) > 3:
        return True  # index.php, tr-tr, en_US …
    return known_language(segment) is not None


def record_segments(uri: str) -> list[str] | None:
    """Path segments that identify a record below a site, or ``None`` for a site.

    A site is a URL without a path or whose only segment is a home page or a
    language (``/tr``, ``/en/``, ``/index.html``). The first segment of a longer path is
    usually a section (``/datasets/``, ``/details/``, ``/tr/``), so it is dropped:
    ``/datasets/org/name`` → ``[org, name]``, which also matches the record's other views
    such as ``/download/name/…``.
    """
    segments = _segments(urlsplit(uri).path)
    if not segments or (len(segments) == 1 and _is_home_segment(segments[0])):
        return None
    return segments[1:] if len(segments) > 1 else segments


def _within(path: str, segments: list[str]) -> bool:
    parts = _segments(path)
    size = len(segments)
    return any(parts[i : i + size] == segments for i in range(len(parts) - size + 1))


def select_sample_links(
    document: HtmlDocument, count: int, within: list[str] | None = None, languages: Iterable[str] = ()
) -> list[str]:
    """Deterministically choose internal content links for sampling.

    With *within* (see :func:`record_segments`) only links that belong to the record
    are considered: on a data platform, the other links lead to unrelated records. With
    *languages*, links into a section in one of them (``/tr/…``) are preferred and links
    into a section in another language (``/en/…``) avoided: a multilingual site is
    sampled in the wanted language.
    """
    wanted = set(languages)
    if count <= 0 or not document.base_url:
        return []
    base = document.base_url
    host = host_of(base)
    scored: dict[str, tuple[int, str]] = {}
    for anchor in document.anchors:
        url = anchor.url
        if not url or url.rstrip("/") == base.rstrip("/"):
            continue
        try:
            if host_of(url) != host:
                continue
        except ValueError:
            continue
        path = urlsplit(url).path
        if _skip_link(url):
            continue
        if within is not None and not _within(path, within):
            continue
        preference = 0
        if wanted:
            section = path_language(url)
            if section is not None:
                preference += 4 if section in wanted else -4
        if not anchor.in_footer:
            preference += 2
        if len(anchor.text.split()) >= 3:
            preference += 1
        if path.count("/") >= 2:
            preference += 1
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        previous = scored.get(url)
        if previous is None or preference > previous[0]:
            scored[url] = (preference, key)
    ordered = sorted(scored.items(), key=lambda item: (-item[1][0], item[1][1]))
    return [url for url, _ in ordered[:count]]


class ProbeContext:
    """Per-source state shared by the probes that verify it."""

    def __init__(
        self,
        source: Source,
        *,
        fetcher: Fetcher,
        store: EvidenceStore,
        knowledge: KnowledgeBase,
        config: VerificationConfig,
        http: HttpConfig,
        run_id: str,
        probes: Mapping[str, Probe],
        variables: Mapping[str, Any] | None = None,
        previous: Mapping[str, Evidence] | None = None,
        renderer: Renderer | None = None,
    ) -> None:
        self.source = source
        self.renderer = renderer
        self.fetcher = fetcher
        self.store = store
        self.knowledge = knowledge
        self.config = config
        self.http = http
        self.run_id = run_id
        # Keep the mapping itself: the engine's mapping creates unlisted probes on demand.
        self.probes = probes
        self.variables = dict(variables or {})
        self.previous = dict(previous or {})
        self.evidence: dict[str, Evidence] = {}
        self.scratch: dict[str, Any] = {}
        self._futures: dict[str, asyncio.Future[Evidence | None]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._edges: dict[str, set[str]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.log = logging.getLogger(f"source_discovery.verify.{source.id[:8]}")

    # -- evidence ---------------------------------------------------------------
    def _reachable(self, start: str, target: str) -> bool:
        stack, seen = [start], set()
        while stack:
            node = stack.pop()
            if node == target:
                return True
            if node in seen:
                continue
            seen.add(node)
            stack.extend(self._edges.get(node, ()))
        return False

    async def aclose(self) -> None:
        """Cancel the probes still running and wait for them to end.

        Probes run as tasks of their own (``require`` shields them, so that one caller giving
        up does not stop a probe others wait for): when the source runs over its time limit,
        they are cancelled here, else they would go on fetching and extracting unbounded.
        """
        pending = [task for task in self._tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def require(self, kind: str) -> Evidence | None:
        """Return evidence of *kind* for this source, running its probe once."""
        caller = _current_probe.get()
        if caller is not None:
            if caller == kind or self._reachable(kind, caller):
                raise ProbeCycleError(f"probe cycle: {caller} -> {kind}")
            self._edges.setdefault(caller, set()).add(kind)
        if kind in self.evidence:
            return self.evidence[kind]
        future = self._futures.get(kind)
        if future is None:
            probe = self.probes.get(kind)
            if probe is None:
                return None
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            self._futures[kind] = future
            task = asyncio.create_task(self._run_probe(kind, probe, future), name=f"probe-{kind}")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return await asyncio.shield(future)

    async def _run_probe(self, kind: str, probe: Probe, future: asyncio.Future[Evidence | None]) -> None:
        from source_discovery.evidence.base import make_evidence

        token = _current_probe.set(kind)
        try:
            try:
                draft = await probe.collect(self)
            except ProbeCycleError:
                raise
            except Exception as exc:  # a fault in a probe: recorded as error evidence, the others go on
                logger.warning("probe %s failed for %s: %s: %s", kind, self.source.uri, type(exc).__name__, exc)
                logger.debug("probe %s failed for %s", kind, self.source.uri, exc_info=True)
                draft = EvidenceDraft(
                    kind=kind,
                    subject=self.source.uri,
                    method="error",
                    confidence=0.0,
                    data={"error": f"{type(exc).__name__}: {exc}"},
                )
            evidence: Evidence | None = None
            if draft is not None:
                if draft.kind != kind:
                    draft = draft.model_copy(update={"kind": kind})
                evidence = make_evidence(
                    draft, source_id=self.source.id, probe=probe.id, probe_version=probe.version, run_id=self.run_id
                )
                self.store.add(evidence)
                self.evidence[kind] = evidence
            if not future.done():
                future.set_result(evidence)
        except asyncio.CancelledError:
            if not future.done():
                future.cancel()
            raise
        except Exception as exc:
            if not future.done():
                future.set_exception(exc)
        finally:
            _current_probe.reset(token)

    def data(self, kind: str) -> dict[str, Any] | None:
        evidence = self.evidence.get(kind)
        if evidence is None or evidence.is_error:
            return None
        return evidence.data

    # -- network & artifacts ----------------------------------------------------------
    def archive(self, content: bytes, *, media_type: str | None = None, url: str | None = None) -> ArtifactRef | None:
        if not content:
            return None
        if len(content) > self.config.max_artifact_bytes:
            content = content[: self.config.max_artifact_bytes]
        return self.store.put_artifact(content, media_type=media_type, url=url)

    async def fetch(
        self,
        url: str,
        *,
        purpose: str = "verify",
        max_bytes: int | None = None,
        archive: bool = True,
        headers: Mapping[str, str] | None = None,
        method: str = "GET",
        use_cache: bool = True,
    ) -> tuple[FetchResult, ArtifactRef | None]:
        result = await self.fetcher.fetch(
            url, purpose=purpose, max_bytes=max_bytes, headers=headers, method=method, use_cache=use_cache
        )
        ref = None
        if archive and result.content and result.error is None:
            ref = self.archive(result.content, media_type=result.media_type, url=result.final_url)
        return result, ref

    async def landing(self) -> FetchResult | None:
        """The fetched landing page of the source (shared by all probes)."""
        if "landing" not in self.scratch and "page" in self.probes and _current_probe.get() != "page":
            await self.require("page")
        if "landing" not in self.scratch:
            lock = self._locks.setdefault("landing", asyncio.Lock())
            async with lock:
                if "landing" not in self.scratch:
                    result, ref = await self.fetch(self.source.uri, archive=self.config.store_bodies)
                    self.scratch["landing"] = result
                    self.scratch["landing_artifact"] = ref
        cached = self.scratch.get("landing")
        return cached if isinstance(cached, FetchResult) else None

    @property
    def landing_artifact(self) -> ArtifactRef | None:
        ref = self.scratch.get("landing_artifact")
        return ref if isinstance(ref, ArtifactRef) else None

    async def document(self) -> HtmlDocument | None:
        """Parsed landing page, if it is HTML; rendered first when its text is written by scripts."""
        if "document" not in self.scratch:
            # The landing page first, outside the lock: landing() may wait for the page
            # probe, which itself asks for the document.
            result = await self.landing()
            lock = self._locks.setdefault("document", asyncio.Lock())
            async with lock:
                if "document" not in self.scratch:
                    document = None
                    if result is not None and result.ok and result.is_html:
                        document = HtmlDocument(result.text(), base_url=result.final_url)
                        document, ref = await self._maybe_render(result, document, landing=True)
                        if ref is not None:
                            self.scratch["landing_rendered_artifact"] = ref
                    self.scratch["document"] = document
        document = self.scratch.get("document")
        return document if isinstance(document, HtmlDocument) else None

    def render_state(self, *, pages: bool = False) -> dict[str, Any] | None:
        """What rendering did for this source so far: ``None`` when no page needed it."""
        state = self.scratch.get("render")
        if not state:
            return None
        summary = {key: state[key] for key in ("reason", "rendered", "error", "refused")}
        summary["pages"] = list(state["pages"]) if pages else len(state["pages"])
        if "landing" in state:
            summary["landing"] = dict(state["landing"])
        return summary

    def _render_reason(self, result: FetchResult, document: HtmlDocument) -> str | None:
        config = self.config.render
        if not config.enabled or config.mode == "never":
            return None
        host = host_of(result.final_url)
        if any(host_matches(host, pattern) for pattern in config.hosts):
            return "configured host"
        if config.mode == "always":
            return "always"
        if looks_like_app_shell(document, result.text(), min_chars=config.min_text_chars):
            return "application shell"
        return None

    async def _maybe_render(
        self, result: FetchResult, document: HtmlDocument, *, landing: bool = False
    ) -> tuple[HtmlDocument, ArtifactRef | None]:
        """The page as a browser shows it, when its text is written by scripts (``render``).

        For the landing page (*landing*), how it went is kept apart (``landing`` of the render
        state): when the browser could not show it, the verdicts that need its text are not
        made this time (see ``cut_short``).
        """
        reason = self._render_reason(result, document)
        if reason is None:
            return document, None
        state: dict[str, Any] = self.scratch.setdefault(
            "render", {"needed": True, "reason": reason, "rendered": 0, "pages": [], "error": None, "refused": {}}
        )
        if self.renderer is None:
            state["error"] = (
                "rendering unavailable: install the 'render' extra and run 'playwright install --with-deps chromium'"
            )
            if landing:
                state["landing"] = {"rendered": False, "error": state["error"], "unavailable": True}
            return document, None
        if len(state["pages"]) >= self.config.render.max_pages:
            return document, None
        try:
            page = await self.renderer.render(result.final_url)
        except RenderUnavailable as exc:
            state["error"] = f"rendering unavailable: {exc}"
            if landing:
                state["landing"] = {"rendered": False, "error": state["error"], "unavailable": True}
            return document, None
        state["pages"].append(page.summary())
        for item in page.blocked:
            if len(state["refused"]) < 10:
                state["refused"].setdefault(host_of(item["url"]) or item["url"][:60], item["reason"])
        if not page.ok:
            state["error"] = page.error or f"HTTP {page.status}"
            if landing:
                error = page.error or f"the browser got HTTP {page.status}"
                state["landing"] = {"rendered": False, "error": error, "transient": page.transient}
            return document, None
        if landing:
            state["landing"] = {"rendered": True}
        state["rendered"] += 1
        ref = None
        if self.config.store_bodies:
            # Marked as the rendered page: the page as served is archived under its plain URL.
            url = page.final_url.split("#", 1)[0] + "#rendered"
            ref = self.archive(page.html.encode("utf-8"), media_type="text/html; charset=utf-8", url=url)
        return HtmlDocument(page.html, base_url=page.final_url), ref

    @property
    def scope(self) -> str:
        """``site`` (the whole host) or ``record`` (a page or catalogue record below it)."""
        if self.config.scope != "auto":
            return self.config.scope
        return "record" if record_segments(self.source.uri) is not None else "site"

    async def content_samples(self) -> list[Sample]:
        """Samples of a record's actual content, from the ``content`` probe (may be empty)."""
        if self.scope != "record":
            return []
        if "content_samples" not in self.scratch and _current_probe.get() != "content":
            await self.require("content")
        found = self.scratch.get("content_samples")
        return list(found) if isinstance(found, list) else []

    async def samples(self, count: int | None = None) -> list[Sample]:
        """Text samples of the source.

        A site: the landing page plus up to ``sample_pages`` internal pages. A record: the
        record's content when a ``content`` probe can sample it (a dataset's rows, an
        archived book's text), otherwise the landing page plus up to
        ``record_sample_pages`` pages that belong to the record.
        """
        wanted = self.config.sample_pages if count is None else count
        record = self.scope == "record"
        content = await self.content_samples() if record else []
        if content:
            return content[: wanted + 1]
        if record:
            wanted = min(wanted, self.config.record_sample_pages)
        lock = self._locks.setdefault("samples", asyncio.Lock())
        async with lock:
            cached: list[Sample] | None = self.scratch.get("samples")
            if cached is not None and self.scratch.get("samples_count", -1) >= wanted:
                return cached[: wanted + 1]
            samples: list[Sample] = []
            landing = await self.landing()
            document = await self.document()
            if landing is not None and landing.ok:
                text = (
                    document.main_text()
                    if document is not None
                    else (landing.text() if (landing.media_type or "").startswith("text/") else "")
                )
                artifact = self.scratch.get("landing_rendered_artifact") or self.landing_artifact
                samples.append(Sample(landing.final_url, landing, document, text, artifact))
            languages = normalize_languages(self.variables.get("languages") or [])
            links_from = document
            if document is not None and languages and landing is not None:
                alternate = await self._wanted_alternate(document, landing.final_url, languages)
                if alternate is not None:
                    samples.append(alternate)
                    links_from = alternate.document or document
            seen = {sample.url.rstrip("/") for sample in samples}
            pages = 0
            if links_from is not None and wanted > 0:
                within = record_segments(self.source.uri) if record else None
                for url in select_sample_links(links_from, wanted, within=within, languages=languages):
                    sample = await self._sample_page(url, seen)
                    if sample is not None:
                        samples.append(sample)
                        pages += 1
            if not record and landing is not None and landing.ok and pages < wanted:
                # Pages that link to little (an application whose menus are scripts, a
                # front page of images): the sitemap lists the pages instead.
                for url in await self._sitemap_links(wanted - pages, seen, languages):
                    sample = await self._sample_page(url, seen)
                    if sample is not None:
                        samples.append(sample)
                        self.scratch["sitemap_sampled"] = self.scratch.get("sitemap_sampled", 0) + 1
            if len(samples) >= 2:
                # What every page repeats (menus, sidebars, footers) is not content.
                for sample, stripped in zip(samples, strip_shared_lines([s.text for s in samples]), strict=True):
                    sample.text = stripped
            if document is not None:
                within = record_segments(self.source.uri) if record else None
                samples += await self._document_samples([s.document for s in samples if s.document], within)
            self.scratch["samples"] = samples
            self.scratch["samples_count"] = wanted
            return samples

    async def _sample_page(self, url: str, seen: set[str]) -> Sample | None:
        result, ref = await self.fetch(url, archive=self.config.store_bodies)
        if not result.ok or not result.is_html or result.final_url.rstrip("/") in seen:
            return None  # redirected back to a page we already have, e.g. the landing page
        seen.add(result.final_url.rstrip("/"))
        page = HtmlDocument(result.text(), base_url=result.final_url)
        page, rendered_ref = await self._maybe_render(result, page)
        return Sample(result.final_url, result, page, page.main_text(), rendered_ref or ref)

    async def _sitemap_links(self, count: int, seen: set[str], languages: list[str]) -> list[str]:
        """Up to *count* pages of the site's sitemap, spread over it, in a wanted language if listed.

        The sitemap named in robots.txt (else ``/sitemap.xml``); in a sitemap index, the first
        child in a wanted language, else the first child, down to a list of pages.
        """
        robots = await self.fetcher.robots(self.source.uri)
        queue = list(robots.robots.sitemaps[:5]) or [origin_of(self.source.uri) + "/sitemap.xml"]
        site = host_of(self.source.uri).removeprefix("www.")
        for _depth in range(3):
            if not queue:
                break
            result, _ref = await self.fetch(queue[0], max_bytes=SITEMAP_MAX_BYTES, archive=False)
            if not result.ok or not result.content:
                break
            try:  # in a thread: a large sitemap takes seconds to read
                sitemap = await asyncio.to_thread(read_sitemap, result.content, complete=not result.truncated)
            except Exception:  # malformed XML or gzip stream, entities …
                break
            kind, locations, codes = sitemap.kind, sitemap.locations, sitemap.languages
            if kind == "sitemapindex":
                named = sibling_languages(locations)
                wanted = [
                    loc
                    for loc in locations
                    if (path_language(loc) or next(iter(named.get(loc) or []), None)) in languages
                ]
                queue = wanted + [loc for loc in locations if loc not in wanted]
                continue
            pages = [
                (loc, code)
                for loc, code in zip(locations, codes, strict=True)
                if host_of(loc).removeprefix("www.") == site and loc.rstrip("/") not in seen
            ]
            preferred = [loc for loc, code in pages if code in languages]
            candidates = preferred or [loc for loc, _code in pages]
            if not candidates:
                break
            step = len(candidates) / count
            return list(dict.fromkeys(candidates[int(step * i + step / 2)] for i in range(min(count, len(candidates)))))
        return []

    async def _wanted_alternate(self, document: HtmlDocument, url: str, languages: list[str]) -> Sample | None:
        """The landing page's version in a wanted language, when the landing page is in another one."""
        alternates = language_alternates(document)
        self.scratch["alternates"] = alternates
        page_language = known_language(document.lang) if document.lang else None
        if page_language in languages:
            return None
        target = next((alternates[code] for code in languages if code in alternates), None)
        if target is None or target.rstrip("/") == url.rstrip("/"):
            return None
        result, ref = await self.fetch(target, archive=self.config.store_bodies)
        if not result.ok or not result.is_html:
            return None
        self.scratch["alternate_sampled"] = result.final_url
        page = HtmlDocument(result.text(), base_url=result.final_url)
        page, rendered_ref = await self._maybe_render(result, page)
        return Sample(result.final_url, result, page, page.main_text(), rendered_ref or ref)

    async def _document_samples(self, pages: list[HtmlDocument], within: list[str] | None) -> list[Sample]:
        """The text of documents (PDF, Word …) the sampled pages link to: often the content itself."""
        count = self.config.document_samples
        extraction = self.config.extraction
        if count <= 0 or not extraction.enabled:
            return []
        from source_discovery.extract.opener import OpenLimits, open_remote
        from source_discovery.extract.runner import large_file_slots

        links: dict[str, str] = {}
        for page in pages:
            for url, name in select_document_links(page, count, within=within):
                links.setdefault(url, name)
        samples: list[Sample] = []
        if not links:
            return samples

        async def fetch(url: str, headers: Mapping[str, str], max_bytes: int) -> FetchResult:
            result, _ref = await self.fetch(url, headers=headers, max_bytes=max_bytes, archive=False, use_cache=False)
            return result

        extract = await self.extractor()
        limits = OpenLimits(
            max_requests=extraction.max_requests_per_file,
            max_download=extraction.max_download_bytes,
            slots=large_file_slots(extraction.concurrency),
        )
        for url, name in list(links.items())[:count]:
            opened = await open_remote(name, url, None, fetch=fetch, extract=extract, limits=limits)
            self.scratch.setdefault("documents", []).append(opened.summary() | {"url": url})
            for inner in opened.samples[:1]:
                ref = None
                if self.config.store_bodies:
                    ref = self.archive(inner.text.encode("utf-8"), media_type="text/plain; charset=utf-8", url=url)
                samples.append(Sample(url, None, None, inner.text, ref, kind="document", ocr=inner.ocr))
        return samples

    async def extractor(
        self, *, max_chars: int = 40_000, languages: Iterable[str] | None = None
    ) -> Callable[[str, bytes], Awaitable[Extracted]]:
        """Extract the text of documents with the run's limits, scanned pages included when possible.

        Scanned pages are read in *languages* (default: the profile's); what OCR can do in
        this run is recorded in ``scratch['ocr']``.
        """
        from source_discovery.extract.ocr import INSTALL_HINT, ocr_plan
        from source_discovery.extract.runner import extract_isolated

        config = self.config.extraction
        wanted = normalize_languages(self.variables.get("languages") or []) if languages is None else list(languages)
        plan, reason = await asyncio.to_thread(ocr_plan, config.ocr, wanted)
        self.scratch["ocr"] = {"languages": plan.languages} if plan else {"unavailable": reason}

        async def extract(name: str, body: bytes) -> Extracted:
            result = await extract_isolated(
                name,
                body,
                max_chars=max_chars,
                max_pages=config.max_pages,
                timeout=config.timeout,
                memory_mb=config.memory_mb,
                isolate=config.isolate,
                concurrency=config.concurrency,
                ocr=plan,
            )
            if result.needs_ocr and plan is None and reason:
                result.ocr_error = reason
                if config.ocr.enabled and reason not in _OCR_WARNED:
                    _OCR_WARNED.add(reason)
                    logger.warning("Scanned pages are not read: %s; %s", reason, INSTALL_HINT)
            return result

        return extract

    @staticmethod
    def excerpt(ref: ArtifactRef | None, text: str, start: int, end: int, context: int = 120) -> dict[str, Any]:
        """A verifiable excerpt: quoted text plus the artifact it comes from."""
        lo, hi = max(0, start - context), min(len(text), end + context)
        snippet = re.sub(r"\s+", " ", text[lo:hi]).strip()
        return {"artifact": ref.sha256 if ref else None, "excerpt": snippet[: 2 * context + 200]}


class Probe(Plugin):
    """Collects one kind of evidence about a source."""

    kind: ClassVar[PluginKind] = PluginKind.PROBE
    provides: ClassVar[str] = ""

    def setup(self) -> None:
        if not self.provides:
            raise SourceDiscoveryError(f"probe {self.name!r} does not declare 'provides'")

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft | None:  # pragma: no cover
        raise NotImplementedError

    def draft(
        self,
        ctx: ProbeContext,
        data: dict[str, Any],
        *,
        subject: str | None = None,
        artifacts: Iterable[ArtifactRef | None] = (),
        confidence: float = 1.0,
        method: str = "observation",
        derived_from: Iterable[str] = (),
    ) -> EvidenceDraft:
        return EvidenceDraft(
            kind=self.provides,
            subject=subject or ctx.source.uri,
            data=data,
            artifacts=[a for a in artifacts if a is not None],
            confidence=max(0.0, min(1.0, confidence)),
            method=method,
            derived_from=[d for d in derived_from if d],
        )


@dataclass
class CriterionContext:
    source: Source
    evidence: dict[str, Evidence]
    results: dict[str, CriterionResult] = field(default_factory=dict)
    knowledge: KnowledgeBase = field(default_factory=KnowledgeBase.builtin)
    variables: dict[str, Any] = field(default_factory=dict)
    http: HttpConfig = field(default_factory=HttpConfig)

    def data(self, kind: str) -> dict[str, Any] | None:
        evidence = self.evidence.get(kind)
        if evidence is None or evidence.is_error:
            return None
        return evidence.data

    def error(self, kind: str) -> str | None:
        evidence = self.evidence.get(kind)
        if evidence is not None and evidence.is_error:
            return str(evidence.data.get("error", "probe error"))
        return None

    def ids(self, *kinds: str) -> list[str]:
        return [self.evidence[k].id for k in kinds if k in self.evidence]

    def rule_context(self) -> dict[str, Any]:
        return build_context(
            self.source,
            evidence=self.evidence,
            results=self.results,
            variables=self.variables,
            suffixes=self.knowledge.public_suffixes,
        )


class Criterion(Plugin):
    """Judges a source from evidence. Must be deterministic and free of I/O."""

    kind: ClassVar[PluginKind] = PluginKind.CRITERION
    requires: ClassVar[tuple[str, ...]] = ()

    def required_evidence(self) -> set[str]:
        return set(self.requires)

    def depends_on(self) -> set[str]:
        """Ids of other criteria whose results this criterion reads."""
        return set()

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:  # pragma: no cover
        raise NotImplementedError

    def result(
        self,
        status: Status | str,
        *,
        score: float | None = None,
        confidence: float = 1.0,
        message: str = "",
        details: dict[str, Any] | None = None,
        evidence: Iterable[str] = (),
    ) -> CriterionResult:
        if score is not None:
            score = round(max(0.0, min(1.0, float(score))), 4)
        return CriterionResult(
            criterion=self.id,
            plugin=self.name,
            status=Status(status),
            score=score,
            confidence=max(0.0, min(1.0, confidence)),
            message=message,
            details=details or {},
            evidence=list(evidence),
        )

    def missing(self, ctx: CriterionContext, *kinds: str) -> CriterionResult | None:
        """An ``unknown``/``error`` result when required evidence is absent."""
        for kind in kinds:
            error = ctx.error(kind)
            if error:
                return self.result(
                    Status.ERROR, confidence=0.0, message=f"{kind} evidence failed: {error}", evidence=ctx.ids(kind)
                )
            if kind not in ctx.evidence:
                return self.result(Status.UNKNOWN, confidence=0.0, message=f"no {kind} evidence")
        return None
