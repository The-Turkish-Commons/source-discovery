"""Rendering JavaScript pages: shell detection, the request policy and a real browser."""

from __future__ import annotations

import asyncio
import gc
import http.server
import json
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from source_discovery.config.loader import load_profile
from source_discovery.config.schema import HttpConfig, RenderConfig
from source_discovery.core.text import HtmlDocument
from source_discovery.http import fetcher as fetcher_module
from source_discovery.http.fetcher import Fetcher
from source_discovery.pipeline import Pipeline
from source_discovery.render import RenderedPage, RequestPolicy, looks_like_app_shell, render_note
from source_discovery.render.proxy import GuardProxy, _skips_proxy, _upstream_from_env
from tests.conftest import EXAMPLE_PROFILE
from tests.mockweb import TEXT_TR, MockWeb, html_page, no_sleep, paragraphs, public_resolver, text
from tests.test_pipeline import EXTERNAL_DISCOVERERS
from tests.test_sites import is_excluded, results_for, robots, site_pipeline, source_of, urlset

SHELL = (
    '<!doctype html><html lang="tr"><head><title>Sözlük</title><script src="/static/app.js"></script></head>'
    '<body><noscript>Bu sayfa için JavaScript etkinleştirin.</noscript><div id="root"></div></body></html>'
)


@pytest.mark.parametrize(
    ("html", "shell"),
    [
        (SHELL, True),
        ('<html><body><app-root></app-root><script src="main.js"></script></body></html>', True),
        ('<html><body><div id="app"></div><script src="a.js"></script></body></html>', True),
        ("<html><body><p>Kısa bir sayfa.</p></body></html>", False),  # no scripts: a short page
        (html_page("Haber", paragraphs(TEXT_TR, 6)).replace("</body>", "<script>x()</script></body>"), False),
    ],
)
def test_app_shells(html: str, shell: bool) -> None:
    assert looks_like_app_shell(HtmlDocument(html, base_url="https://x.example/"), html) is shell


def test_render_notes() -> None:
    assert render_note(None) is None
    assert render_note({"rendered": 2, "refused": {}}) == "text rendered with a browser"
    refused = {"api.sozluk.example.org": "robots.txt matched 'Disallow: /gts'", "cdn.example.net": "x"}
    assert render_note({"rendered": 1, "refused": refused}) == (
        "text rendered with a browser; its requests to api.sozluk.example.org and 1 other host(s) "
        "were refused: robots.txt matched 'Disallow: /gts'"
    )
    unavailable = {"rendered": 0, "error": "rendering unavailable: no browser"}
    assert render_note(unavailable) == "the page's text is written by JavaScript; rendering unavailable: no browser"


async def _policy_reasons(web: MockWeb, requests: list[tuple[str, str]], **render: Any) -> list[str | None]:
    async def resolver(host: str) -> list[str]:
        return ["10.0.0.5"] if host == "intranet.example.org" else ["93.184.216.34"]

    fetcher = Fetcher(HttpConfig(per_host_delay=0, retries=0), transport=web.transport(), resolver=resolver)
    async with fetcher:
        policy = RequestPolicy(fetcher, "https://sozluk.example.org/", RenderConfig(**render))
        return [await policy.refuse(url, kind) for url, kind in requests]


def test_request_policy(web: MockWeb) -> None:
    web.add("sozluk.example.org", "/robots.txt", text("User-agent: *\nDisallow: /private/\n", "text/plain"))
    web.add("api.sozluk.example.org", "/robots.txt", text("User-agent: *\nDisallow: /gts\n", "text/plain"))
    web.add("cdn.example.net", "/robots.txt", text("User-agent: *\nDisallow: /\n", "text/plain"))
    reasons = asyncio.run(
        _policy_reasons(
            web,
            [
                ("https://sozluk.example.org/", "document"),
                ("https://sozluk.example.org/private/x.json", "fetch"),
                ("https://api.sozluk.example.org/gts?ara=kitap", "xhr"),  # the site's API, by robots.txt
                ("https://cdn.example.net/react.js", "script"),  # code from a CDN: not content
                ("https://cdn.example.net/data.json", "fetch"),  # content from the CDN: robots.txt applies
                ("https://sozluk.example.org/logo.png", "image"),
                ("http://169.254.169.254/latest/meta-data/", "fetch"),
                ("https://intranet.example.org/", "xhr"),
                ("data:text/plain,hello", "fetch"),
            ],
        )
    )
    assert reasons[0] is None
    assert str(reasons[1]).startswith("robots.txt")
    assert str(reasons[2]).startswith("robots.txt")
    assert reasons[3] is None
    assert str(reasons[4]).startswith("robots.txt")
    assert reasons[5] == "image not loaded"
    assert reasons[6] == "address 169.254.169.254 is not public"
    assert reasons[7] == "host intranet.example.org resolves to non-public address 10.0.0.5"
    assert reasons[8] is None
    budget = asyncio.run(_policy_reasons(web, [("https://sozluk.example.org/a", "fetch")] * 3, max_requests=2))
    assert budget == [None, None, "request budget exhausted"]


# -- in the pipeline ------------------------------------------------------------------------
class FakeRenderer:
    """Renders from a table of URLs: what a browser would show after the scripts ran."""

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.calls: list[str] = []
        self.closed = False

    async def render(self, url: str) -> RenderedPage:
        self.calls.append(url)
        html = self.pages.get(url)
        if html is None:
            return RenderedPage(url, url, 404, "", error="HTTP 404")
        return RenderedPage(url, url, 200, html, requests=5)

    async def close(self) -> None:
        self.closed = True


def spa_site(web: MockWeb, host: str) -> dict[str, str]:
    robots(web, host)
    web.add(host, "/", text(SHELL))
    web.add(host, "/madde/kitap", text(SHELL))
    rendered = html_page(
        "Sözlük", paragraphs(TEXT_TR, 5, label="Madde") + '<p><a href="/madde/kitap">kitap</a></p>', lang="tr"
    )
    article = html_page("kitap", paragraphs(TEXT_TR, 4, label="Kitap"), lang="tr")
    return {f"https://{host}/": rendered, f"https://{host}/madde/kitap": article}


def test_application_shell_is_rendered(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "sozluk.example.org"
    renderer = FakeRenderer(spa_site(web, host))
    pipeline = site_pipeline(make_pipeline, f"https://{host}/", renderer_factory=lambda fetcher, config: renderer)
    results = results_for(pipeline, f"https://{host}/")
    language = results["language"]
    assert language.status.value == "pass", language.message
    assert "text rendered with a browser" in language.message
    assert language.details["rendered"] == 2  # the landing page and the article it links to
    assert renderer.calls == [f"https://{host}/", f"https://{host}/madde/kitap"]
    assert renderer.closed
    page = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["page"]
    assert page.data["render"]["reason"] == "application shell"
    assert page.data["text_chars"] > 1000  # the rendered text, not the shell's
    assert len(page.artifacts) == 2  # the page as served and as rendered
    rendered = pipeline.store.artifact_info(page.artifacts[1].sha256) or {}
    assert rendered["url"] == f"https://{host}/#rendered"
    assert "Madde" in pipeline.store.get_artifact(page.artifacts[1].sha256).decode()
    access = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["access"].data
    assert access["js_required"]  # still a barrier for harvesting: it takes a browser
    assert access["rendered"]


def test_application_shell_without_a_browser(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "sozluk.example.org"
    spa_site(web, host)
    pipeline = site_pipeline(make_pipeline, f"https://{host}/", renderer_factory=lambda fetcher, config: None)
    results = results_for(pipeline, f"https://{host}/")
    language = results["language"]
    assert language.status.value != "pass"
    assert "the page's text is written by JavaScript; rendering unavailable" in language.message
    assert "playwright install" in language.message


def test_rendering_turned_off(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "sozluk.example.org"
    renderer = FakeRenderer(spa_site(web, host))
    pipeline = site_pipeline(
        make_pipeline,
        f"https://{host}/",
        extra=["verification.render.mode=never"],
        renderer_factory=lambda fetcher, config: renderer,
    )
    results = results_for(pipeline, f"https://{host}/")
    assert renderer.calls == []
    assert "JavaScript" not in results["language"].message


def test_pages_from_the_sitemap_when_the_page_links_to_nothing(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    host = "sozluk.example.org"
    robots(web, host, "/sitemap.xml")
    words = [f"kelime-{i}" for i in range(300)]
    web.add(host, "/sitemap.xml", text(urlset(["/", *[f"/kelime/{w}" for w in words]], host), "application/xml"))
    web.add(host, "/", text(SHELL))
    # The rendered front page is a search box: no links to its 300 entries.
    pages = {f"https://{host}/": html_page("Sözlük", "<p>Güncel Türkçe Sözlük</p>", lang="tr")}
    for word in words:
        web.add(host, f"/kelime/{word}", text(SHELL))
        pages[f"https://{host}/kelime/{word}"] = html_page(word, paragraphs(TEXT_TR, 2, label=word), lang="tr")
    renderer = FakeRenderer(pages)
    pipeline = site_pipeline(make_pipeline, f"https://{host}/", renderer_factory=lambda fetcher, config: renderer)
    results = results_for(pipeline, f"https://{host}/")
    assert results["language"].status.value == "pass", results["language"].message
    # Four pages (the profile's sample_pages), spread over the sitemap; each one rendered.
    assert renderer.calls[1:] == [f"https://{host}/kelime/kelime-{i}" for i in (37, 112, 187, 262)]
    data = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["language"].data
    assert data["sitemap_sampled"] == 4
    assert data["render"]["rendered"] == 5


def test_landing_page_slower_than_the_other_probes(tmp_path: Path, web: MockWeb) -> None:
    """Probes that ask for the page before it has arrived wait for it without a deadlock."""
    host = "sozluk.example.org"
    renderer = FakeRenderer(spa_site(web, host))
    inner = web.transport()

    class SlowLanding(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == host and request.url.path == "/":
                await asyncio.sleep(0.3)
            return await inner.handle_async_request(request)

    overrides = [f"discovery.discoverers.{name}.enabled=false" for name in EXTERNAL_DISCOVERERS]
    overrides += [
        "http.per_host_delay=0",
        "http.retries=0",
        "discovery.discoverers.seeds.params.files=[]",
        f"discovery.discoverers.seeds.params.urls=[https://{host}/]",
        "verification.source_timeout=20",
    ]
    pipeline = Pipeline(
        load_profile(str(EXAMPLE_PROFILE), overrides=overrides),
        workspace=tmp_path / "ws",
        transport=SlowLanding(),
        resolver=public_resolver,
        sleep=no_sleep,
        renderer_factory=lambda fetcher, config: renderer,
    )
    try:
        stages = ["discover", "verify"]
        asyncio.run(asyncio.wait_for(pipeline.run(stages=stages), timeout=60))
        results = pipeline.catalog.results(source_of(pipeline, f"https://{host}/").id)
    finally:
        pipeline.close()
    assert results["language"].status.value == "pass", results["language"].message
    assert renderer.calls[0] == f"https://{host}/"


# -- a real browser ------------------------------------------------------------------------
APP = """<!doctype html><html lang="tr"><head><title>Uygulama</title></head><body><div id="root"></div>
<script>
const show = (id, text) => { const p = document.createElement('p'); p.id = id; p.textContent = text;
  document.getElementById('root').appendChild(p); };
fetch('/api/text.json').then(r => r.json()).then(d => show('api', d.text)).catch(e => show('api', 'ERR'));
fetch('/private/secret.json').then(r => r.text()).then(t => show('secret', t)).catch(e => show('secret', 'BLOCKED'));
fetch('/to-localhost').then(r => r.text()).then(t => show('local', t)).catch(e => show('local', 'BLOCKED'));
</script></body></html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    port = 0

    def do_GET(self) -> None:
        routes: dict[str, tuple[int, str, str]] = {
            "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /private/\n"),
            "/": (200, "text/html; charset=utf-8", APP),
            "/api/text.json": (200, "application/json", json.dumps({"text": TEXT_TR.strip()[:200]})),
            "/private/secret.json": (200, "application/json", '"SECRET"'),
            "/data.txt": (200, "text/plain", "INTERNAL"),
        }
        if self.path == "/to-localhost":
            # A redirect the page cannot see: only the proxy stands between it and localhost.
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.port}/data.txt")
            self.end_headers()
            return
        status, media_type, body = routes.get(self.path, (404, "text/plain", "not found"))
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def local_app() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    _Handler.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{_Handler.port}/"
    server.shutdown()
    server.server_close()


def test_guard_proxy_connects_only_to_checked_addresses(local_app: str) -> None:
    """The browser's proxy resolves names itself, refuses private addresses and connects to what it checked."""
    from source_discovery.render.proxy import GuardProxy

    port = _Handler.port

    async def resolver(host: str) -> list[str]:
        return {"app.example.test": ["127.0.0.1"], "rebind.example.test": ["127.0.0.1"]}.get(host, [])

    async def run() -> list[tuple[int, str]]:
        config = HttpConfig(per_host_delay=0, retries=0, allow_private_hosts=["app.example.test"])
        async with Fetcher(config, resolver=resolver) as fetcher:
            proxy = GuardProxy(fetcher, use_env=False)
            url = await proxy.start()
            try:
                async with httpx.AsyncClient(proxy=url, trust_env=False) as client:
                    answers = []
                    for target in ("app.example.test", "rebind.example.test", "nowhere.example.test"):
                        response = await client.get(f"http://{target}:{port}/robots.txt")
                        answers.append((response.status_code, response.text))
                    return answers
            finally:
                await proxy.close()

    allowed, rebound, unknown = asyncio.run(run())
    assert allowed == (200, "User-agent: *\nDisallow: /private/\n")
    assert rebound == (403, "host rebind.example.test resolves to non-public address 127.0.0.1")
    assert unknown == (403, "cannot resolve nowhere.example.test")


def test_the_browser_proxy_answers_only_its_browser(local_app: str) -> None:
    # Other programs on the machine could send requests through it (and through the
    # credentials of the environment's proxy).
    async def run() -> list[int]:
        config = HttpConfig(per_host_delay=0, retries=0, allow_private_hosts=["127.0.0.1"])
        async with Fetcher(config) as fetcher:
            proxy = GuardProxy(fetcher, use_env=False, credentials=("browser", "s3cret"))
            url = await proxy.start()
            try:
                answers = []
                for userinfo in ("", "browser:wrong@", "browser:s3cret@"):
                    address = url.replace("http://", f"http://{userinfo}")
                    async with httpx.AsyncClient(proxy=address, trust_env=False) as client:
                        answers.append((await client.get(f"http://127.0.0.1:{_Handler.port}/robots.txt")).status_code)
                return answers
            finally:
                await proxy.close()

    assert asyncio.run(run()) == [407, 407, 200]


def _browser_or_skip() -> None:
    pytest.importorskip("playwright.async_api")


def test_real_browser_obeys_robots_and_the_network_guard(local_app: str) -> None:
    _browser_or_skip()
    from source_discovery.render import RenderUnavailable
    from source_discovery.render.browser import BrowserRenderer

    async def render() -> Any:
        config = HttpConfig(per_host_delay=0, retries=0, allow_private_hosts=["127.0.0.1"])
        async with Fetcher(config) as fetcher:
            renderer = BrowserRenderer(fetcher, RenderConfig(timeout=20, idle_timeout=3))
            try:
                return await renderer.render(local_app), renderer
            except RenderUnavailable as exc:
                pytest.skip(f"no browser: {exc}")
            finally:
                await renderer.close()

    page, renderer = asyncio.run(render())
    assert page.ok, page.error
    document = HtmlDocument(page.html, base_url=page.final_url)
    rendered = document.visible_text()
    assert TEXT_TR.strip()[:40] in rendered  # the API's text, written by the script
    assert "SECRET" not in rendered  # robots.txt: /private/
    assert "INTERNAL" not in rendered  # the redirect to localhost was refused by the proxy
    assert any(item["url"].endswith("/private/secret.json") for item in page.blocked)
    assert renderer._proxy is None  # closed


class _FakeBrowser:
    closed = False

    async def close(self) -> None:
        await asyncio.sleep(0.05)
        self.closed = True


def _idle_renderer(close_after: float) -> Any:
    from source_discovery.render import RenderedPage
    from source_discovery.render.browser import BrowserRenderer

    class Renderer(BrowserRenderer):
        """The real bookkeeping, a stand-in browser."""

        async def _ensure_browser(self) -> Any:
            async with self._start_lock:
                if self._browser is None:
                    self._browser = _FakeBrowser()
                    self.stats["starts"] += 1
                return self._browser

        async def _render(self, browser: Any, url: str) -> Any:
            await asyncio.sleep(0.05)
            assert not browser.closed  # never closed under a page being rendered
            return RenderedPage(url, url, 200, "<p>metin</p>")

    return Renderer(None, RenderConfig(close_after=close_after))  # type: ignore[arg-type]


def test_idle_browser_is_closed_and_started_again() -> None:
    async def scenario() -> list[Any]:
        renderer = _idle_renderer(close_after=0.2)
        seen = []
        await asyncio.gather(renderer.render("https://a.example/"), renderer.render("https://b.example/"))
        seen.append(renderer._browser is not None)  # just used: open
        await asyncio.sleep(0.5)
        seen.append(renderer._browser is not None)  # idle for longer than close_after: closed
        await renderer.render("https://c.example/")  # started again
        seen.append(renderer.stats["starts"])
        # A page asked for while the idle browser is being closed waits for a new one.
        await asyncio.sleep(0.21)
        await renderer.render("https://d.example/")
        seen.append(renderer.stats["starts"])
        await renderer.close()
        seen.append(renderer._browser is None and renderer._idle is None)
        return seen

    assert asyncio.run(scenario()) == [True, False, 2, 3, True]


def test_browser_kept_open_with_close_after_zero() -> None:
    async def scenario() -> tuple[bool, int]:
        renderer = _idle_renderer(close_after=0)
        await renderer.render("https://a.example/")
        await asyncio.sleep(0.2)
        still_open = renderer._browser is not None
        await renderer.render("https://b.example/")
        await renderer.close()
        return still_open, renderer.stats["starts"]

    assert asyncio.run(scenario()) == (True, 1)


def test_real_browser_is_closed_when_idle(local_app: str) -> None:
    _browser_or_skip()
    from source_discovery.render import RenderUnavailable
    from source_discovery.render.browser import BrowserRenderer

    async def scenario() -> tuple[list[bool], dict[str, int], list[Any]]:
        config = HttpConfig(per_host_delay=0, retries=0, allow_private_hosts=["127.0.0.1"])
        async with Fetcher(config) as fetcher:
            renderer = BrowserRenderer(fetcher, RenderConfig(timeout=20, idle_timeout=1, close_after=0.5))
            seen: list[bool] = []
            pages = []
            try:
                pages.append(await renderer.render(local_app))
                seen.append(renderer._browser is not None)
                for _ in range(100):  # closed half a second after the page, give it time
                    if renderer._browser is None:
                        break
                    await asyncio.sleep(0.1)
                seen.append(renderer._browser is not None)
                pages.append(await renderer.render(local_app))
                seen.append(renderer._browser is not None)
            except RenderUnavailable as exc:
                pytest.skip(f"no browser: {exc}")
            finally:
                await renderer.close()
            return seen, renderer.stats, pages

    seen, stats, pages = asyncio.run(scenario())
    assert [page.error for page in pages] == [None, None]
    assert seen == [True, False, True]
    assert stats["starts"] == 2


def test_unavailable_browser_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _browser_or_skip()
    from source_discovery.render import RenderUnavailable
    from source_discovery.render.browser import BrowserRenderer

    async def render() -> str:
        async with Fetcher(
            HttpConfig(per_host_delay=0), transport=httpx.MockTransport(lambda r: httpx.Response(404))
        ) as f:
            renderer = BrowserRenderer(f, RenderConfig(executable_path="/nonexistent/chromium"))
            try:
                await renderer.render("https://x.example/")
            except RenderUnavailable as exc:
                return str(exc)
            finally:
                await renderer.close()
            return "rendered"

    message = asyncio.run(render())
    assert message.startswith("the browser could not start")
    assert "playwright install --with-deps chromium" in message


def test_the_browser_goes_through_the_proxy_httpx_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    # With both spellings set, the browser's proxy took HTTPS_PROXY and httpx https_proxy.
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://upper.example:1")
    monkeypatch.setenv("https_proxy", "http://lower.example:2")
    assert _upstream_from_env("https") == ("lower.example", 2, None)
    assert _upstream_from_env("http") == ("lower.example", 2, None)  # plain HTTP: the HTTPS proxy, as before
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name)
    monkeypatch.setenv("ALL_PROXY", "http://user:secret@all.example:3")
    host, port, auth = _upstream_from_env("https") or ("", 0, None)
    assert (host, port, auth) == ("all.example", 3, "Basic dXNlcjpzZWNyZXQ=")


def _clear_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)


@pytest.mark.parametrize(
    "no_proxy",
    ["corp.example", ".corp.example", "*.corp.example", "CORP.Example", "corp.example:8443",
     "http://corp.example", "https://a.corp.example:8443", "10.1.2.3", "::1", "localhost", "*", "",
     "other.example, corp.example"],
)  # fmt: skip
def test_the_browser_skips_the_proxy_where_httpx_does(monkeypatch: pytest.MonkeyPatch, no_proxy: str) -> None:
    # The browser went through the proxy to hosts httpx reaches straight (NO_PROXY).
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("https_proxy", "http://proxy.example:3128")
    monkeypatch.setenv("http_proxy", "http://proxy.example:3128")
    monkeypatch.setenv("no_proxy", no_proxy)
    with httpx.Client() as client:
        for address in ("https://corp.example/", "https://a.corp.example/", "https://acorp.example/",
                        "http://corp.example/", "http://a.corp.example:8080/", "https://corp.example:8443/",
                        "https://a.corp.example:8443/", "https://10.1.2.3/", "https://[::1]/", "http://localhost/",
                        "https://other.example/"):  # fmt: skip
            url = httpx.URL(address)
            direct = client._transport_for_url(url) is client._transport
            port = url.port or (443 if url.scheme == "https" else 80)
            assert _skips_proxy(url.scheme, url.host, port) is direct, (no_proxy, address)


def test_hosts_past_the_proxy_are_reached_straight(monkeypatch: pytest.MonkeyPatch, local_app: str) -> None:
    class Upstream(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "12")
            self.end_headers()
            self.wfile.write(b"via upstream")

        def log_message(self, *args: object) -> None:
            pass

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    _clear_proxies(monkeypatch)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{upstream.server_address[1]}")
    monkeypatch.setenv("no_proxy", "straight.example")
    public = "203.0.113.80"  # stands in for a public address: connections to it reach the local app

    async def resolve(host: str) -> list[str]:
        return {"straight.example": [public]}.get(host, [])

    real_open = asyncio.open_connection

    async def open_connection(host: str, port: int, **kwargs: Any) -> Any:
        return await real_open("127.0.0.1" if host == public else host, port, **kwargs)

    monkeypatch.setattr(fetcher_module, "_system_resolver", resolve)
    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    monkeypatch.setattr(fetcher_module, "ip_is_public", lambda address: address == public)

    async def run() -> list[str]:
        async with Fetcher(HttpConfig(per_host_delay=0, retries=0)) as fetcher:
            proxy = GuardProxy(fetcher, use_env=True)
            url = await proxy.start()
            try:
                async with httpx.AsyncClient(proxy=url, trust_env=False) as client:
                    return [
                        (await client.get(f"http://{host}:{_Handler.port}/robots.txt")).text
                        for host in ("straight.example", "proxied.example")
                    ]
            finally:
                await proxy.close()

    try:
        straight, proxied = asyncio.run(run())
        gc.collect()  # a connection left open warns now (and fails the test), not in a later test
    finally:
        upstream.shutdown()
        upstream.server_close()
    assert straight == "User-agent: *\nDisallow: /private/\n"
    assert proxied == "via upstream"


def test_a_failed_render_is_a_temporary_failure() -> None:
    def page(**kwargs: Any) -> RenderedPage:
        return RenderedPage("https://a.example/", "https://a.example/", kwargs.pop("status", None), "", **kwargs)

    assert page(error="rendering took longer than 30 s", error_kind="timeout").transient
    assert page(error="browser error: net::ERR_CONNECTION_RESET", error_kind="browser").transient
    assert page(status=503).transient
    assert not page(error="disallowed by robots.txt").transient  # refused: the site's choice
    assert not page(status=404).transient
    assert page(status=503).summary()["transient"] is True


class FailingRenderer(FakeRenderer):
    def __init__(self, error: str, kind: str) -> None:
        super().__init__({})
        self.error = error
        self.kind = kind

    async def render(self, url: str) -> RenderedPage:
        self.calls.append(url)
        return RenderedPage(url, url, None, "", error=self.error, error_kind=self.kind)


def test_a_failed_render_does_not_undo_what_was_found(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    # The rendered page said "all rights reserved"; when the browser failed once, the licence
    # was unknown and the source, excluded before, was let in with a lower score.
    host = "sozluk.example.org"
    uri = f"https://{host}/"
    pages = spa_site(web, host)
    footer = "© 2026 Örnek Kurumu. Tüm hakları saklıdır."
    pages[uri] = html_page("Sözlük", paragraphs(TEXT_TR, 5, label="Madde"), lang="tr", footer=footer)
    renderer: dict[str, Any] = {"now": FakeRenderer(pages)}
    pipeline = site_pipeline(make_pipeline, uri, renderer_factory=lambda fetcher, config: renderer["now"])
    found = results_for(pipeline, uri)["license"]
    assert found.status.value == "fail", found.message
    source = source_of(pipeline, uri)

    error = "browser error: Page.goto: net::ERR_CONNECTION_RESET at https://sozluk.example.org/"
    renderer["now"] = FailingRenderer(error, "browser")
    asyncio.run(pipeline.run(stages=["verify", "classify", "prioritize"], reverify=True))
    license_ = pipeline.catalog.results(source.id)["license"]
    assert license_.status.value == "fail"
    assert license_.details["kept"]["reason"] == error
    assert is_excluded(pipeline, source.id)
    assert source_of(pipeline, uri).last_error == f"transient: {error}"  # tried again after a day
    landing = pipeline.store.latest(source.id)["page"].data["render"]["landing"]
    assert landing == {"rendered": False, "error": error, "transient": True}

    # A browser that cannot start: kept too, but that is no reason to verify the source sooner.
    renderer["now"] = None
    asyncio.run(pipeline.run(stages=["verify", "classify", "prioritize"], reverify=True))
    license_ = pipeline.catalog.results(source.id)["license"]
    assert license_.status.value == "fail"
    assert license_.details["kept"]["reason"].startswith("rendering unavailable")
    assert license_.message.count("not checked again") == 1
    assert source_of(pipeline, uri).last_error is None
