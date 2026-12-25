"""Headless Chromium through Playwright (the optional ``render`` extra).

Every request a page makes passes :class:`~source_discovery.render.RequestPolicy`
(robots.txt, private networks, budget, resource types). The browser identifies itself
with the crawler's user agent and ``Accept-Language``; TLS errors are never ignored.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from source_discovery.render import RenderedPage, RenderUnavailable, RequestPolicy
from source_discovery.render.proxy import GuardProxy

if TYPE_CHECKING:
    from source_discovery.config.schema import RenderConfig
    from source_discovery.http.fetcher import Fetcher

# Seconds to close the browser and to stop Playwright, which give no answer once their
# processes are gone (systemd stops every process of the service at once).
_CLOSE_TIMEOUT = 10.0


def _first_line(exc: BaseException, limit: int) -> str:
    lines = str(exc).strip().splitlines()
    return lines[0][:limit] if lines else type(exc).__name__


def playwright_available() -> bool:
    try:
        import playwright.async_api  # noqa: F401
    except ImportError:
        return False
    return True


class BrowserRenderer:
    """Renders pages in one headless Chromium, started on first use.

    The browser is closed after ``close_after`` seconds without a page to render (most
    sources need none, and it holds a few hundred MB) and started again when needed.
    """

    def __init__(self, fetcher: Fetcher, config: RenderConfig) -> None:
        self.fetcher = fetcher
        self.config = config
        self._slots = asyncio.Semaphore(max(1, config.concurrency))
        self._start_lock = asyncio.Lock()
        self._playwright: Any = None
        self._browser: Any = None
        self._proxy: GuardProxy | None = None
        self._failed: str | None = None
        self._active = 0  # pages being rendered or waiting to be
        self._idle: asyncio.TimerHandle | None = None
        self._closing: asyncio.Task[None] | None = None
        self.stats: dict[str, int] = {"pages": 0, "errors": 0, "blocked_requests": 0, "starts": 0}

    async def _ensure_browser(self) -> Any:
        async with self._start_lock:
            if self._failed:
                raise RenderUnavailable(self._failed)
            if self._browser is not None:
                return self._browser
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                self._failed = "Playwright is not installed: pip install 'source-discovery[render]'"
                raise RenderUnavailable(self._failed) from exc
            try:
                # Every connection of the browser, redirects included, goes through the guard,
                # which answers only this browser (credentials made for this start).
                password = secrets.token_urlsafe(24)
                self._proxy = GuardProxy(self.fetcher, credentials=("browser", password))
                server = await self._proxy.start()
                self._playwright = await async_playwright().start()
                options: dict[str, Any] = {
                    "headless": True,
                    "proxy": {"server": server, "bypass": "<-loopback>", "username": "browser", "password": password},
                    "args": [
                        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                        "--disable-quic",
                        "--disable-dev-shm-usage",  # /dev/shm is small in containers
                    ],
                }
                if self.config.executable_path:
                    options["executable_path"] = self.config.executable_path
                self._browser = await self._playwright.chromium.launch(**options)
                self.stats["starts"] += 1
            except Exception as exc:  # no browser binary, missing system libraries …
                self._failed = (
                    f"the browser could not start ({type(exc).__name__}: {_first_line(exc, 200)}); "
                    "run 'playwright install --with-deps chromium'"
                )
                await self._stop_playwright()
                if self._proxy is not None:
                    await self._proxy.close()
                raise RenderUnavailable(self._failed) from exc
            return self._browser

    async def render(self, url: str) -> RenderedPage:
        self._active += 1
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        try:
            browser = await self._ensure_browser()
            async with self._slots:
                return await self._render(browser, url)
        finally:
            self._active -= 1
            if not self._active and self._browser is not None and self.config.close_after > 0:
                self._idle = asyncio.get_running_loop().call_later(self.config.close_after, self._close_if_idle)

    def _close_if_idle(self) -> None:
        self._idle = None
        if not self._active and self._browser is not None and (self._closing is None or self._closing.done()):
            self._closing = asyncio.ensure_future(self._close_idle())

    async def _close_idle(self) -> None:
        async with self._start_lock:
            if not self._active:  # no page started meanwhile
                await self._shutdown()

    async def _render(self, browser: Any, url: str) -> RenderedPage:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import TimeoutError as PlaywrightTimeout

        started = time.monotonic()
        host = urlsplit(url).hostname or ""
        policy = RequestPolicy(self.fetcher, url, self.config)
        # The page itself is refused like any fetch would be (robots.txt, private networks).
        refusal = await policy.refuse(url, "document")
        if refusal is not None:
            return RenderedPage(url, url, None, "", error=refusal, blocked=policy.blocked, blocked_count=1)
        policy.count = 0  # the browser's own request for the page is counted below
        async with self.fetcher.limiter.slot(host):
            pass  # wait for the host's turn, as for any request
        headers = {
            key: value
            for key, value in self.fetcher.config.headers.items()
            if key.lower() in ("accept-language", "from")
        }
        context = await browser.new_context(
            user_agent=self.fetcher.config.full_user_agent,
            extra_http_headers=headers,
            service_workers="block",
            accept_downloads=False,
            java_script_enabled=True,
        )

        async def route(route: Any) -> None:
            request = route.request
            reason = await policy.refuse(request.url, request.resource_type)
            try:
                if reason is None:
                    await route.continue_()
                else:
                    await route.abort("blockedbyclient")
            except PlaywrightError:
                pass  # the page navigated away or closed meanwhile

        page_result = RenderedPage(url, url, None, "")
        try:
            await context.route("**/*", route)
            page = await context.new_page()
            response = await page.goto(url, wait_until="domcontentloaded", timeout=self.config.timeout * 1000)
            # Long polling or analytics may keep the network busy: take what is there by then.
            with contextlib.suppress(PlaywrightTimeout):
                await page.wait_for_load_state("networkidle", timeout=self.config.idle_timeout * 1000)
            page_result.final_url = page.url
            page_result.status = response.status if response is not None else None
            page_result.html = await page.content()
        except PlaywrightTimeout:
            page_result.error = f"rendering took longer than {self.config.timeout:g} s"
            page_result.error_kind = "timeout"
        except PlaywrightError as exc:
            page_result.error = f"browser error: {_first_line(exc, 300)}"
            page_result.error_kind = "browser"
        finally:
            with contextlib.suppress(PlaywrightError):
                await context.close()
        page_result.requests = policy.count
        page_result.skipped = policy.skipped
        page_result.blocked = policy.blocked
        page_result.blocked_count = policy.blocked_count
        page_result.elapsed = time.monotonic() - started
        self.stats["pages"] += 1
        self.stats["blocked_requests"] += policy.blocked_count
        if page_result.error:
            self.stats["errors"] += 1
        return page_result

    async def _stop_playwright(self) -> None:
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._playwright.stop(), timeout=_CLOSE_TIMEOUT)
            self._playwright = None

    async def close(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        if self._closing is not None:
            with contextlib.suppress(Exception):
                await self._closing
            self._closing = None
        async with self._start_lock:
            await self._shutdown()

    async def _shutdown(self) -> None:
        if self._browser is not None:
            # Within a time limit: a browser whose driver is gone, or whose messages nobody
            # reads any more, never answers.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._browser.close(), timeout=_CLOSE_TIMEOUT)
            self._browser = None
        await self._stop_playwright()
        if self._proxy is not None:
            await self._proxy.close()
            self._proxy = None
