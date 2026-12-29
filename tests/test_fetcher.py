from __future__ import annotations

import asyncio
import http.server
import shutil
import ssl
import subprocess
import threading
import time
from collections.abc import Awaitable, Iterator
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest

from source_discovery.config.schema import HttpConfig
from source_discovery.http import fetcher as fetcher_module
from source_discovery.http.fetcher import Fetcher, FetchResult, advertised_wait
from source_discovery.http.ratelimit import HostRateLimiter
from tests.mockweb import MockWeb, public_resolver, text


def make(web: MockWeb, sleeps: list[float] | None = None, resolver: Any = public_resolver, **config: Any) -> Fetcher:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    settings = {"per_host_delay": 0, "retries": 2, "backoff": 1.0, **config}
    return Fetcher(HttpConfig(**settings), transport=web.transport(), resolver=resolver, sleep=sleep)


def run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)  # type: ignore[arg-type]


async def fetch(fetcher: Fetcher, url: str, **kwargs: Any):  # type: ignore[no-untyped-def]
    async with fetcher:
        return await fetcher.fetch(url, **kwargs)


def robots_ok(web: MockWeb, host: str) -> None:
    web.add(host, "/robots.txt", text("User-agent: *\nAllow: /\n", "text/plain"))


def test_retry_after_is_honoured() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "7"})
        return httpx.Response(200, text="ok")

    web.add("a.example", "/", flaky)
    sleeps: list[float] = []
    result = run(fetch(make(web, sleeps), "https://a.example/"))
    assert result.ok
    assert calls["n"] == 2
    assert any(abs(s - 7) < 0.5 for s in sleeps)


def test_retries_give_up() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/", lambda r: httpx.Response(503))
    result = run(fetch(make(web, []), "https://a.example/"))
    assert result.status == 503
    assert not result.ok
    assert web.paths_requested("a.example").count("/") == 3  # first try + 2 retries


def test_a_request_can_wait_longer_than_the_others() -> None:
    web = MockWeb()
    web.add("api.example", "/slow", text("{}", "application/json"))
    fetcher = make(web, timeout=20, connect_timeout=5)

    async def both() -> None:
        async with fetcher:
            await fetcher.fetch("https://api.example/slow", purpose="api", timeout=90)
            await fetcher.fetch("https://api.example/slow?again=1", purpose="api")

    run(both())
    slow, usual = (r.extensions["timeout"] for r in web.requests)
    assert (slow["read"], slow["connect"]) == (90, 5)
    assert (usual["read"], usual["connect"]) == (20, 5)


def test_client_errors_are_not_retried() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/", lambda r: httpx.Response(404))
    run(fetch(make(web, []), "https://a.example/"))
    assert web.paths_requested("a.example").count("/") == 1


def test_redirects_are_followed_and_checked() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    robots_ok(web, "b.example")
    web.add("a.example", "/old", lambda r: httpx.Response(301, headers={"location": "https://b.example/new"}))
    web.add("b.example", "/new", text("moved"))
    result = run(fetch(make(web), "https://a.example/old"))
    assert result.ok
    assert result.final_url == "https://b.example/new"
    assert result.redirects == ["https://b.example/new"]
    assert web.paths_requested("b.example")[0] == "/robots.txt"  # robots of the new host first


def test_a_malformed_redirect_is_followed_as_a_browser_follows_it() -> None:
    # "https:TR/x" has no "//": httpx raised InvalidURL preparing a redirect it was not asked to
    # follow, and the fetch failed. A browser takes it as a path on the same site.
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/", lambda r: httpx.Response(302, headers={"location": "https:TR/default.aspx"}))
    web.add("a.example", "/TR/default.aspx", text("burada"))
    result = run(fetch(make(web), "https://a.example/"))
    assert result.ok
    assert result.final_url == "https://a.example/TR/default.aspx"
    assert result.redirects == ["https://a.example/TR/default.aspx"]


def test_a_redirect_that_is_not_followed_keeps_its_location() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/", lambda r: httpx.Response(302, headers={"location": "http:", "x-trace": "1"}))
    result = run(fetch(make(web), "https://a.example/"))
    assert result.status == 302
    assert result.error == "invalid redirect: empty host"
    assert result.header("location") == "http:"
    assert [name for name, _ in result.raw_headers][:2] == ["location", "x-trace"]  # in the order sent


def test_a_url_httpx_will_not_send_is_an_error_not_an_exception() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    result = run(fetch(make(web), "https://a.example/" + "a" * 70_000))  # httpx sends at most 64 KiB
    assert result.error_kind == "invalid_url"
    assert result.error == "invalid URL: URL too long"


def test_redirect_to_private_address_is_blocked() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/", lambda r: httpx.Response(302, headers={"location": "http://169.254.169.254/latest"}))
    result = run(fetch(make(web), "https://a.example/"))
    assert result.error_kind == "blocked_network"
    assert "169.254.169.254" not in {r.url.host for r in web.requests}


def test_hostnames_resolving_to_private_addresses_are_blocked() -> None:
    web = MockWeb()
    robots_ok(web, "internal.example")

    async def resolver(host: str) -> list[str]:
        return ["10.1.2.3"]

    result = run(fetch(make(web, resolver=resolver), "https://internal.example/"))
    assert result.error_kind == "blocked_network"
    assert not web.requests


def test_private_hosts_can_be_allowed_explicitly() -> None:
    web = MockWeb()
    web.add("127.0.0.1", "/search", text("{}", "application/json"))
    result = run(fetch(make(web, allow_private_hosts=["127.0.0.1"]), "http://127.0.0.1:8888/search", purpose="api"))
    assert result.ok


def test_hosts_past_the_proxy_are_checked_for_private_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    # Behind a proxy the guard leaves names to the proxy, which resolves them. But NO_PROXY
    # sends some hosts straight to the address their name has here: an internal host was
    # fetched (a link to it in any page was enough).
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(
            name,
            "localhost, .corp.example,*.svc.example,partner.example,10.0.0.0/8,intranet.example:8080,"
            "http://legacy.example:8000/,::1,[fd00::1]:80",
        )
    asked: list[str] = []

    async def resolver(host: str) -> list[str]:
        asked.append(host)
        return ["10.0.0.5"]

    monkeypatch.setattr(fetcher_module, "_system_resolver", resolver)
    fetcher = Fetcher(HttpConfig())
    bypassing = ("wiki.corp.example", "corp.example", "db.svc.example", "partner.example", "a.partner.example")
    for host in (*bypassing, "intranet.example", "legacy.example"):
        assert "non-public address 10.0.0.5" in (run(fetcher.check_host(host)) or ""), host
    for host in ("example.org", "notpartner.example"):
        assert run(fetcher.check_host(host)) is None, host  # through the proxy, which resolves names
    assert "example.org" not in asked
    assert "notpartner.example" not in asked


def serve(
    asked: list[str], tls: ssl.SSLContext | None = None
) -> tuple[http.server.ThreadingHTTPServer, threading.Thread]:
    """A web server on 127.0.0.1 that records the paths it is asked for."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            body = b"<html><title>local</title><p>local page</p></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture
def local_site() -> Iterator[tuple[int, list[str]]]:
    """A web server on 127.0.0.1: its port, and the paths it was asked for."""
    asked: list[str] = []
    server, thread = serve(asked)
    try:
        yield server.server_address[1], asked
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_connections_go_to_the_address_that_was_checked(local_site: tuple[int, list[str]]) -> None:
    # The guard checked a name, and the HTTP client looked it up again to connect: a second
    # answer could point inside (DNS rebinding, to the cloud metadata service say).
    port, asked = local_site
    lookups: dict[str, int] = {}

    async def resolver(host: str) -> list[str]:
        lookups[host] = lookups.get(host, 0) + 1
        if host == "rebind.example":  # public when checked, then loopback
            return ["93.184.216.34"] if lookups[host] == 1 else ["127.0.0.1"]
        return ["127.0.0.1"]

    config = HttpConfig(trust_env=False, allow_private_hosts=["pinned.example"], retries=0)
    fetcher = Fetcher(config, resolver=resolver)
    result = run(fetcher.fetch(f"http://rebind.example:{port}/", purpose="api"))
    assert result.error_kind == "blocked_network"
    assert result.error == "host rebind.example resolves to non-public address 127.0.0.1"
    assert asked == []
    # The connection goes to the address the guard looked up: there is no such name in DNS.
    result = run(fetcher.fetch(f"http://pinned.example:{port}/", purpose="api"))
    assert result.ok, result.error
    assert asked == ["/"]
    run(fetcher.aclose())


def test_a_guarded_connection_checks_the_certificate_for_the_name(tmp_path: Path) -> None:
    # Connected to the address the guard checked, TLS still verifies the name asked for.
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is not installed")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=pinned.example",
         "-addext", "subjectAltName=DNS:pinned.example", "-keyout", str(key), "-out", str(cert)],
        check=True,
        capture_output=True,
    )  # fmt: skip
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    asked: list[str] = []
    server, thread = serve(asked, tls)
    port = server.server_address[1]

    async def resolver(host: str) -> list[str]:
        return ["127.0.0.1"]

    config = HttpConfig(trust_env=False, allow_private_hosts=["pinned.example", "other.example"], retries=0)
    fetcher = Fetcher(config, resolver=resolver)
    guarded = fetcher_module._GuardedBackend(fetcher, httpcore.AnyIOBackend())
    trust = ssl.create_default_context(cafile=str(cert))
    trust.verify_flags &= ~ssl.VERIFY_X509_STRICT  # a self-signed certificate, made for the test

    async def get(host: str) -> int:
        async with httpcore.AsyncConnectionPool(ssl_context=trust, network_backend=guarded) as pool:
            return (await pool.request("GET", f"https://{host}:{port}/")).status

    try:
        assert run(get("pinned.example")) == 200
        # httpcore before 1.0.6 lets the SSL error through, later versions raise ConnectError.
        with pytest.raises((httpcore.ConnectError, ssl.SSLError), match=r"not valid for 'other\.example'"):
            run(get("other.example"))
        # The fetcher does not trust this certificate: a failed fetch, not an exception.
        result = run(fetcher.fetch(f"https://pinned.example:{port}/", purpose="api"))
        assert result.error_kind == "connect"
        assert "CERTIFICATE_VERIFY_FAILED" in (result.error or "")
        run(fetcher.aclose())
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert asked == ["/"]


def test_too_many_redirects() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/loop", lambda r: httpx.Response(302, headers={"location": "/loop"}))
    result = run(fetch(make(web, max_redirects=3), "https://a.example/loop"))
    assert result.error_kind == "too_many_redirects"


def test_body_limit() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/big", text("x" * 50_000))
    result = run(fetch(make(web), "https://a.example/big", max_bytes=1000))
    assert result.truncated
    assert len(result.content) == 1000


def test_cache_and_single_robots_fetch() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/", text("hello"))

    async def twice() -> tuple[Any, Any]:
        async with make(web) as fetcher:
            return await fetcher.fetch("https://a.example/"), await fetcher.fetch("https://a.example/")

    first, second = run(twice())
    assert first.ok
    assert second.from_cache
    assert web.paths_requested("a.example") == ["/robots.txt", "/"]


def test_a_passing_refusal_is_not_kept_for_the_rest_of_the_run() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    answers = iter([httpx.Response(429, json={"error": "Rate limit reached"}), httpx.Response(200, text="ok")])
    web.add("a.example", "/", lambda request: next(answers))

    async def twice() -> tuple[Any, Any]:
        async with make(web, retries=0) as fetcher:
            return await fetcher.fetch("https://a.example/"), await fetcher.fetch("https://a.example/")

    first, second = run(twice())
    assert first.status == 429
    assert second.ok  # asked again: a refusal of the moment is no answer for the rest of the run
    assert not second.from_cache


def test_the_wait_an_answer_asks_for() -> None:
    def answer(**headers: str) -> FetchResult:
        return FetchResult(url="https://a.example/", final_url="https://a.example/", status=429, headers=headers)

    assert advertised_wait(answer(**{"retry-after": "30"})) == 30
    assert advertised_wait(answer(ratelimit='"api";r=0;t=55')) == 55  # the quota comes back in 55 s
    assert advertised_wait(answer(**{"retry-after": "12", "ratelimit": '"api";r=0;t=55'})) == 12
    assert advertised_wait(answer(ratelimit='"api";r=10')) is None
    assert advertised_wait(answer()) is None


def test_cache_keeps_the_most_recent_responses_within_its_budget() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    for name in "abcde":
        web.add("a.example", f"/{name}", text(name * 2_500))  # 4,500 bytes counted each
    web.add("a.example", "/big", text("x" * 4_000))  # more than a quarter of the budget: not kept

    async def scenario() -> list[bool]:
        async with make(web, cache_mb=0.02) as fetcher:  # 20,000 bytes
            for name in "abcde":
                await fetcher.fetch(f"https://a.example/{name}")
            urls = ["/e", "/b", "/a", "/big", "/big"]  # a was dropped (least recently used) when e came in
            return [(await fetcher.fetch(f"https://a.example{path}")).from_cache for path in urls]

    assert run(scenario()) == [True, True, False, False, False]
    assert web.paths_requested("a.example").count("/a") == 2
    assert web.paths_requested("a.example").count("/big") == 2


def test_response_time_leaves_out_our_waits() -> None:
    """The response time is the HTTP exchange: not robots.txt, the host's turn or retries."""
    web = MockWeb()

    def slow_robots(request: httpx.Request) -> httpx.Response:
        time.sleep(0.4)  # a slow robots.txt, fetched before the page
        return httpx.Response(200, text="User-agent: *\nAllow: /\n")

    calls: list[int] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            time.sleep(0.3)  # a slow failed attempt, retried
            return httpx.Response(503, headers={"Retry-After": "1"})
        return httpx.Response(200, text="merhaba")

    web.add("a.example", "/robots.txt", slow_robots)
    web.add("a.example", "/", flaky)
    sleeps: list[float] = []
    started = time.monotonic()
    result = run(fetch(make(web, sleeps), "https://a.example/"))
    assert result.ok
    assert time.monotonic() - started >= 0.7
    assert sleeps  # the retry waited its turn
    assert result.elapsed < 0.25


def test_robots_blocks_verification_but_not_apis() -> None:
    web = MockWeb()
    web.add("a.example", "/robots.txt", text("User-agent: *\nDisallow: /api/\n", "text/plain"))
    web.add("a.example", "/api/items", text("[]", "application/json"))
    verify = run(fetch(make(web), "https://a.example/api/items"))
    assert verify.error_kind == "blocked_robots"
    api = run(fetch(make(web), "https://a.example/api/items", purpose="api"))
    assert api.ok
    strict = run(fetch(make(web, respect_robots_for_apis=True), "https://a.example/api/items", purpose="api"))
    assert strict.error_kind == "blocked_robots"


def test_unavailable_robots_txt_is_not_a_refusal() -> None:
    web = MockWeb()
    web.add("down.example", "/robots.txt", lambda r: httpx.Response(503))
    web.add("down.example", "/", text("hello"))
    result = run(fetch(make(web, retries=0), "https://down.example/"))
    assert result.error_kind == "robots_unavailable"
    assert "HTTP 503" in (result.error or "")
    assert web.paths_requested("down.example") == ["/robots.txt"]  # RFC 9309: nothing else is crawled
    gone = run(fetch(make(MockWeb(), retries=0), "https://unreachable.example/"))
    assert gone.error_kind == "robots_unavailable"


def test_crawl_delay_is_applied() -> None:
    web = MockWeb()
    web.add("a.example", "/robots.txt", text("User-agent: *\nCrawl-delay: 4\n", "text/plain"))
    web.add("a.example", "/1", text("1"))
    web.add("a.example", "/2", text("2"))
    sleeps: list[float] = []

    async def both() -> None:
        async with make(web, sleeps) as fetcher:
            await fetcher.fetch("https://a.example/1")
            await fetcher.fetch("https://a.example/2")

    run(both())
    assert any(s >= 3.9 for s in sleeps)


def test_user_agent_contains_contact() -> None:
    web = MockWeb()
    robots_ok(web, "a.example")
    web.add("a.example", "/", text("ok"))
    run(fetch(make(web, contact="https://ops.example.org/bot"), "https://a.example/"))
    assert all("https://ops.example.org/bot" in r.headers["user-agent"] for r in web.requests)


def test_api_requests_do_not_identify_as_a_crawler() -> None:
    web = MockWeb()
    robots_ok(web, "api.example")
    web.add("api.example", "/records", text("{}", "application/json"))
    web.add("api.example", "/page", text("<p>x</p>"))

    async def go() -> None:
        async with make(web, user_agent="SourceDiscoveryBot/1.0 (+https://example.org/)") as fetcher:
            await fetcher.fetch("https://api.example/records", purpose="api")
            await fetcher.fetch("https://api.example/page")
            await fetcher.fetch("https://api.example/records?x=1", purpose="api", headers={"User-Agent": "own/1"})

    run(go())
    agents = {
        r.url.path + ("?" + r.url.query.decode() if r.url.query else ""): r.headers["user-agent"] for r in web.requests
    }
    assert agents["/records"] == "SourceDiscovery/1.0 (+https://example.org/)"
    assert agents["/page"] == "SourceDiscoveryBot/1.0 (+https://example.org/)"
    assert agents["/robots.txt"] == "SourceDiscoveryBot/1.0 (+https://example.org/)"
    assert agents["/records?x=1"] == "own/1"


def test_connection_errors_become_results() -> None:
    result = run(fetch(make(MockWeb()), "https://unreachable.example/"))
    assert not result.ok
    assert result.error


def test_rate_limiter_spacing() -> None:
    clock = {"now": 0.0}
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock["now"] += seconds

    limiter = HostRateLimiter(default_delay=2.0, clock=lambda: clock["now"], sleep=sleep)

    async def three() -> None:
        for _ in range(3):
            async with limiter.slot("a.example"):
                pass
        async with limiter.slot("b.example"):
            pass

    asyncio.run(three())
    assert slept == [2.0, 2.0]
    limiter.set_delay("a.example", 0.5)
    assert limiter.delay_for("a.example") == 2.0  # never lower than the default


@pytest.mark.parametrize("scheme_url", ["ftp://a.example/", "file:///etc/passwd", "javascript:alert(1)"])
def test_unsupported_schemes(scheme_url: str) -> None:
    result = run(fetch(make(MockWeb()), scheme_url))
    assert not result.ok


def test_host_delays_slow_down_named_hosts_only() -> None:
    fetcher = Fetcher(HttpConfig(per_host_delay=2.0, host_delays={"Zenodo.org": 3.0, "fast.example": 0.5}))
    assert fetcher.limiter.delay_for("zenodo.org") == 3.0
    assert fetcher.limiter.delay_for("fast.example") == 2.0  # never shorter than per_host_delay
    assert fetcher.limiter.delay_for("other.example") == 2.0
