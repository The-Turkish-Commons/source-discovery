"""Rendering JavaScript pages in a headless browser.

A page whose HTML is an application shell (an empty ``<div id="root">`` filled in by
scripts) holds no text until its scripts run. :class:`Renderer` implementations run them
and return the resulting HTML; :class:`RequestPolicy` makes every request the browser
sends obey the crawler's rules: robots.txt, the private-network guard, a request budget
and the resource types worth loading.

The browser itself (:mod:`source_discovery.render.browser`, Playwright and Chromium) is
optional: ``pip install 'source-discovery[render]'`` and ``playwright install chromium``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from source_discovery.config.schema import RenderConfig
    from source_discovery.core.text import HtmlDocument
    from source_discovery.http.fetcher import Fetcher

__all__ = [
    "RenderUnavailable",
    "RenderedPage",
    "Renderer",
    "RequestPolicy",
    "looks_like_app_shell",
    "render_note",
]


class RenderUnavailable(RuntimeError):
    """The browser cannot be started (not installed, or no browser binary)."""


@dataclass
class RenderedPage:
    url: str
    final_url: str
    status: int | None
    html: str
    error: str | None = None
    error_kind: str | None = None  # "timeout", "browser" (an error of the browser or its connection)
    requests: int = 0  # requests the page made, apart from skipped resource types
    skipped: int = 0  # requests for resource types not loaded (images, fonts …)
    blocked: list[dict[str, str]] = field(default_factory=list)  # {"url", "type", "reason"}, the first ones
    blocked_count: int = 0
    elapsed: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.html) and (self.status is None or 200 <= self.status < 400)

    @property
    def transient(self) -> bool:
        """Failed for a reason that may pass: a timeout, a browser error, HTTP 5xx or 429."""
        from source_discovery.http.fetcher import TRANSIENT_STATUSES

        if self.error is not None:
            return self.error_kind in ("timeout", "browser")
        return self.status in TRANSIENT_STATUSES

    def summary(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "final_url": self.final_url,
            "status": self.status,
            "error": self.error,
            "transient": self.transient,
            "requests": self.requests,
            "skipped": self.skipped,
            "blocked": self.blocked_count,
            "blocked_examples": self.blocked[:5],
            "elapsed_ms": round(self.elapsed * 1000),
        }


class Renderer(Protocol):
    """Renders a page: loads it, runs its scripts and returns the resulting HTML."""

    async def render(self, url: str) -> RenderedPage: ...

    async def close(self) -> None: ...


def render_note(state: Mapping[str, Any] | None) -> str | None:
    """A note for a verdict on text that needed a browser: rendered, or why not."""
    if not state:
        return None
    if state.get("rendered"):
        refused: dict[str, str] = state.get("refused") or {}
        if refused:
            # The page's data may be what was refused (an API that robots.txt keeps out).
            host, reason = next(iter(refused.items()))
            more = f" and {len(refused) - 1} other host(s)" if len(refused) > 1 else ""
            return f"text rendered with a browser; its requests to {host}{more} were refused: {reason}"
        return "text rendered with a browser"
    error = state.get("error")
    return f"the page's text is written by JavaScript; {error}" if error else None


# Markers of single-page applications and of pages that ask for JavaScript.
_SHELL_MARKERS = re.compile(
    r"""<div[^>]+id=["'](?:root|app|__next|__nuxt|q-app|main-app|application)["'][^>]*>\s*</div>"""
    r"""|<(?:app-root|ng-app)\b|\bng-version=|data-reactroot|window\.__(?:NUXT|INITIAL_STATE|APOLLO_STATE)__"""
    r"""|enable\s+javascript|javascript\s+(?:is\s+)?(?:required|disabled)|requires?\s+javascript"""
    r"""|javascript['’]?[iı]?\s+(?:etkinle[şs]tir|aç[ıi]n|gerek)""",
    re.IGNORECASE,
)


def looks_like_app_shell(document: HtmlDocument, html: str, *, min_chars: int = 300) -> bool:
    """Whether a page's text is written by scripts: little text, scripts, and an empty root.

    A page with ``min_chars`` of visible text or more is never a shell; nor is one without
    scripts. Otherwise a framework's empty mount point or a "please enable JavaScript"
    notice decides, or many scripts.
    """
    if len(document.visible_text()) >= min_chars:
        return False
    scripts = len(re.findall(r"<script\b", html, re.IGNORECASE))
    if not scripts:
        return False
    return bool(_SHELL_MARKERS.search(html)) or scripts >= 4


# Requests that fetch content (the page, its data) are checked against robots.txt; so are
# all requests to the page's own site. Code and styles from other hosts (CDNs) are not
# content: their robots.txt is not consulted, but the private-network guard still applies.
_CONTENT_TYPES = frozenset({"document", "xhr", "fetch", "eventsource", "websocket", "manifest", "texttrack", "other"})


class RequestPolicy:
    """Which of a rendered page's requests the browser may send."""

    def __init__(self, fetcher: Fetcher, page_url: str, config: RenderConfig) -> None:
        self.fetcher = fetcher
        self.config = config
        host = (urlsplit(page_url).hostname or "").lower()
        self.site = host.removeprefix("www.")
        self.count = 0
        self.skipped = 0
        self.blocked: list[dict[str, str]] = []
        self.blocked_count = 0

    def same_site(self, host: str) -> bool:
        host = host.lower()
        return host == self.site or host.endswith("." + self.site)

    async def refuse(self, url: str, resource_type: str) -> str | None:
        """The reason to refuse the request, or ``None`` to send it."""
        parts = urlsplit(url)
        if parts.scheme in ("data", "blob", "about"):
            return None
        if resource_type in self.config.block_resources:
            self.skipped += 1
            return f"{resource_type} not loaded"
        reason = await self._reason(parts.scheme, parts.hostname or "", url, resource_type)
        if reason is not None:
            self.blocked_count += 1
            if len(self.blocked) < 20:
                self.blocked.append({"url": url[:300], "type": resource_type, "reason": reason})
        return reason

    async def _reason(self, scheme: str, host: str, url: str, resource_type: str) -> str | None:
        if scheme not in ("http", "https"):
            return f"scheme {scheme} not allowed"
        self.count += 1
        if self.count > self.config.max_requests:
            return "request budget exhausted"
        problem = await self.fetcher.check_host(host)
        if problem:
            return problem
        if self.fetcher.config.respect_robots and (resource_type in _CONTENT_TYPES or self.same_site(host)):
            allowed, why = await self.fetcher.allowed_by_robots(url)
            if not allowed:
                return why if why.startswith("robots.txt") else f"robots.txt {why}"
        return None
