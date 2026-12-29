"""Polite asynchronous HTTP client.

Every request made by Source Discovery goes through :class:`Fetcher`, which

* identifies itself with a configurable user agent;
* obeys robots.txt (RFC 9309) for verification fetches, including ``Crawl-delay``;
* rate-limits requests per host and bounds global concurrency;
* refuses non-HTTP(S) URLs and, by default, hosts that resolve to private networks;
* follows redirects manually so that every hop is checked;
* caps response sizes, retries transient failures and honours ``Retry-After``.
"""

from __future__ import annotations

import asyncio
import email.utils
import json
import logging
import os
import re
import socket
import ssl
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpcore
import httpx

from source_discovery.config.schema import HttpConfig
from source_discovery.core.errors import ConfigError
from source_discovery.core.models import utcnow
from source_discovery.core.text import charset_from_content_type, decode_bytes
from source_discovery.core.urls import (
    host_matches,
    ip_is_public,
    is_ip_address,
    normalize_url,
    origin_of,
)
from source_discovery.http.ratelimit import HostRateLimiter
from source_discovery.http.robots import MAX_ROBOTS_BYTES, RobotsFile, parse_robots

__all__ = ["FetchResult", "Fetcher", "Resolver", "RobotsFetch"]

logger = logging.getLogger(__name__)

Resolver = Callable[[str], Awaitable[list[str]]]

_REDIRECTS = {301, 302, 303, 307, 308}
#: Where ``_hide_location`` keeps a redirect's headers (response extensions).
_REDIRECT_HEADERS = "source_discovery.redirect_headers"
_VARYING_HEADERS = frozenset({"accept", "accept-language", "range"})
#: Error kinds that say nothing about the source itself (the network, the server or its
#: robots.txt were temporarily unavailable): such sources are verified again sooner.
TRANSIENT_ERROR_KINDS = frozenset({"timeout", "connect", "protocol", "robots_unavailable", "http"})
#: HTTP statuses that are temporary by definition.
TRANSIENT_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504, 507, 509, 520, 521, 522, 523, 524})
_RETRY_STATUSES = {429, 502, 503, 504}
_DEFAULT_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

QueryParams = Mapping[str, Any] | Sequence[tuple[str, Any]]
_CacheKey = tuple[str, str, tuple[tuple[str, str], ...]]


@dataclass
class FetchResult:
    """Outcome of a request; ``error`` is set instead of raising."""

    url: str
    final_url: str
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    raw_headers: list[tuple[str, str]] = field(default_factory=list)
    content: bytes = b""
    truncated: bool = False
    elapsed: float = 0.0
    redirects: list[str] = field(default_factory=list)
    error: str | None = None
    error_kind: str | None = None
    from_cache: bool = False
    method: str = "GET"
    fetched_at: datetime = field(default_factory=utcnow)

    @property
    def ok(self) -> bool:
        return self.error is None and 200 <= self.status < 300

    @property
    def media_type(self) -> str | None:
        value = self.headers.get("content-type")
        return value.split(";", 1)[0].strip().lower() if value else None

    @property
    def charset(self) -> str | None:
        return charset_from_content_type(self.headers.get("content-type"))

    @property
    def is_html(self) -> bool:
        media = self.media_type
        if media in ("text/html", "application/xhtml+xml"):
            return True
        if media is None:
            head = self.content[:512].lstrip().lower()
            return head.startswith((b"<!doctype html", b"<html"))
        return False

    def header(self, name: str, default: str | None = None) -> str | None:
        return self.headers.get(name.lower(), default)

    def header_values(self, name: str) -> list[str]:
        key = name.lower()
        return [value for header, value in self.raw_headers if header == key]

    def text(self) -> str:
        return decode_bytes(self.content, self.headers.get("content-type"))[0]

    def json(self) -> Any:
        return json.loads(self.content.decode(self.charset or "utf-8", errors="replace"))

    def summary(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "final_url": self.final_url,
            "status": self.status,
            "media_type": self.media_type,
            "bytes": len(self.content),
            "truncated": self.truncated,
            "elapsed_ms": round(self.elapsed * 1000),
            "redirects": list(self.redirects),
            "error": self.error,
            "error_kind": self.error_kind,
        }


@dataclass
class RobotsFetch:
    robots: RobotsFile
    result: FetchResult | None


async def _system_resolver(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    # In the system's order of preference (RFC 6724: no IPv6 first where it has no route).
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class _Refused(httpcore.ConnectError):
    """A connection the private-network guard refused; the message says why."""


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Opens the HTTP client's direct connections to addresses checked by the guard.

    The guard checks a name before a request (``check_host``), and the client would look
    the name up again to connect: a second DNS answer could point inside (DNS rebinding,
    to the cloud metadata service at 169.254.169.254 say). Here the connection goes to an
    address checked for it. TLS still verifies the certificate for the name.
    """

    def __init__(self, fetcher: Fetcher, inner: httpcore.AsyncNetworkBackend) -> None:
        self._fetcher = fetcher
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        fetcher = self._fetcher
        problem = await fetcher.check_host(host)
        if problem:
            raise _Refused(problem)
        lowered = host.lower().strip("[]")
        if is_ip_address(lowered):
            addresses = [lowered]
        else:
            try:
                addresses = await asyncio.wait_for(fetcher._resolver(lowered), timeout)
            except asyncio.TimeoutError as exc:
                raise httpcore.ConnectTimeout(f"looking up {host} took longer than {timeout:g} s") from exc
            except (OSError, UnicodeError) as exc:
                raise httpcore.ConnectError(f"cannot resolve {host}: {exc}") from exc
            if not addresses:
                raise httpcore.ConnectError(f"cannot resolve {host}")
            if not fetcher.private_host_allowed(host):
                private = [a for a in addresses if not ip_is_public(a)]
                if private:
                    raise _Refused(f"host {host} resolves to non-public address {private[0]}")
        error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc  # the next address
        assert error is not None
        raise error

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise _Refused("connections to Unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _proxy_configured() -> bool:
    return any(
        os.environ.get(name)
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )


def _bypasses_proxy(host: str) -> bool:
    """Whether ``NO_PROXY`` may send requests to *host* past the proxy, straight to its address.

    As httpx reads it (``corp.example`` and ``.corp.example`` cover ``a.corp.example``), or
    more: both variables, and a leading dot also covers ``corp.example`` itself.
    """
    for name in ("no_proxy", "NO_PROXY"):
        for entry in os.environ.get(name, "").split(","):
            entry = entry.strip().lower()
            if entry == "*":
                return True
            entry = entry.split("://", 1)[-1].split("/", 1)[0].lstrip("*").lstrip(".")
            if entry.count(":") == 1:
                entry = entry.partition(":")[0]  # a name and a port: any port, to be safe
            if entry and ":" not in entry and (host == entry or host.endswith("." + entry)):
                return True  # names only: addresses are checked whatever the proxy
    return False


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    return max(0.0, parsed.timestamp() - time.time())


_RATELIMIT_RESET = re.compile(r"(?:^|[;,\s])t=(\d+(?:\.\d+)?)")


def advertised_wait(result: FetchResult) -> float | None:
    """Seconds an answer asks to wait before the next request.

    ``Retry-After`` (seconds or a date), else the reset of a ``RateLimit`` header
    (``"api";r=0;t=55``: the quota comes back in 55 seconds), else None.
    """
    wait = _retry_after(result.header("retry-after"))
    if wait is None:
        found = _RATELIMIT_RESET.search(result.header("ratelimit") or "")
        wait = float(found.group(1)) if found else None
    return wait


async def _hide_location(response: httpx.Response) -> None:
    """Take a redirect's Location out of httpx's sight; ``Fetcher._exchange`` puts it back.

    The fetcher follows redirects itself (each hop is checked against robots.txt and the network
    guard), but httpx reads Location anyway: even when it does not follow a redirect it prepares the
    request that would, and a malformed Location (``https:TR/x``) makes that raise InvalidURL, which
    is no httpx.HTTPError: the fetch failed instead of following the redirect as a browser does.
    """
    if response.has_redirect_location:
        response.extensions = {**response.extensions, _REDIRECT_HEADERS: response.headers.multi_items()}
        del response.headers["location"]


class Fetcher:
    """Shared HTTP client of a pipeline run (use as an async context manager)."""

    def __init__(
        self,
        config: HttpConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config or HttpConfig()
        self._transport = transport
        self._custom_resolver = resolver is not None
        self._resolver = resolver or _system_resolver
        self._sleep = sleep
        self._client: httpx.AsyncClient | None = None
        self.limiter = HostRateLimiter(
            default_delay=self.config.per_host_delay,
            per_host_concurrency=self.config.per_host_concurrency,
            global_concurrency=self.config.max_concurrency,
            sleep=sleep,
        )
        for host, delay in self.config.host_delays.items():
            self.limiter.set_delay(host.strip().lower(), delay)
        self._robots: dict[str, RobotsFetch] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self._host_checks: dict[str, str | None] = {}
        # Responses shared within the run, least recently used first, within ``cache_mb``.
        self._cache: OrderedDict[_CacheKey, tuple[FetchResult, int, int]] = OrderedDict()
        self._cache_bytes = 0
        self.stats: dict[str, int] = {"requests": 0, "errors": 0, "cache_hits": 0, "robots_blocked": 0}

    async def pause(self, seconds: float) -> None:
        """Wait *seconds* by the run's clock (the one the rate limiter waits by: none in tests)."""
        await self._sleep(seconds)

    # -- lifecycle ------------------------------------------------------------
    async def __aenter__(self) -> Fetcher:
        self._ensure_client()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            timeout = httpx.Timeout(self.config.timeout, connect=self.config.connect_timeout)
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=timeout,
                follow_redirects=False,
                verify=self.config.verify_tls,
                trust_env=self.config.trust_env,
                headers={"User-Agent": self.config.full_user_agent},
                # Cookies live for one fetch (its redirect chain) only: a language or session
                # cookie set by one page must not change what later pages return.
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
                event_hooks={"response": [_hide_location]},
            )
            if self._transport is None and self.config.block_private_networks:
                self._guard_connections(self._client)
        return self._client

    def _guard_connections(self, client: httpx.AsyncClient) -> None:
        """Send the client's direct connections through the guard (``_GuardedBackend``).

        Requests through a proxy are left to it: it looks names up itself.
        """
        pool = getattr(getattr(client, "_transport", None), "_pool", None)
        inner = getattr(pool, "_network_backend", None)
        if not isinstance(pool, httpcore.AsyncConnectionPool) or not isinstance(inner, httpcore.AsyncNetworkBackend):
            raise ConfigError(
                f"httpx {httpx.__version__} with httpcore {httpcore.__version__}: their connections cannot be "
                "checked for private addresses; install the versions the project requires"
            )
        pool._network_backend = _GuardedBackend(self, inner)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- safety checks --------------------------------------------------------
    async def check_host(self, host: str) -> str | None:
        """Return an error message if requests to *host* are not allowed."""
        if not self.config.block_private_networks:
            return None
        if host in self._host_checks:
            return self._host_checks[host]
        if any(host_matches(host.lower().strip("[]"), p) for p in self.config.allow_private_hosts):
            self._host_checks[host] = None
            return None
        error: str | None = None
        lowered = host.lower().strip("[]")
        if lowered == "localhost" or lowered.endswith((".localhost", ".local", ".internal", ".home.arpa")):
            error = f"host {host} is a local name"
        elif is_ip_address(lowered):
            if not ip_is_public(lowered):
                error = f"address {host} is not public"
        elif (
            self._custom_resolver
            or not (self.config.trust_env and _proxy_configured())
            # NO_PROXY sends some hosts straight to the address a name resolves to here.
            or _bypasses_proxy(lowered)
        ):
            try:
                addresses = await self._resolver(lowered)
            except (OSError, UnicodeError) as exc:
                error = f"cannot resolve {host}: {exc}"
            else:
                private = [a for a in addresses if not ip_is_public(a)]
                if not addresses:
                    error = f"cannot resolve {host}"
                elif private:
                    error = f"host {host} resolves to non-public address {private[0]}"
        self._host_checks[host] = error
        return error

    def private_host_allowed(self, host: str) -> bool:
        """Whether *host* is exempt from the private-network guard (``allow_private_hosts``)."""
        lowered = host.lower().strip("[]")
        return any(host_matches(lowered, p) for p in self.config.allow_private_hosts)

    async def public_addresses(self, host: str) -> tuple[list[str], str | None]:
        """The addresses to connect to for *host*, resolved and checked, or why not.

        For connections made outside the HTTP client (the browser's proxy): connecting to
        an address checked here leaves no room for a second, different DNS answer.
        """
        problem = await self.check_host(host)
        if problem:
            return [], problem
        lowered = host.lower().strip("[]")
        if is_ip_address(lowered):
            return [lowered], None
        try:
            addresses = await self._resolver(lowered)
        except (OSError, UnicodeError) as exc:
            return [], f"cannot resolve {host}: {exc}"
        if not addresses:
            return [], f"cannot resolve {host}"
        if self.config.block_private_networks and not self.private_host_allowed(host):
            private = [a for a in addresses if not ip_is_public(a)]
            if private:
                return [], f"host {host} resolves to non-public address {private[0]}"
        return addresses, None

    # -- robots.txt -----------------------------------------------------------
    async def robots(self, url: str) -> RobotsFetch:
        """Fetch (once per run) and parse the robots.txt governing *url*."""
        origin = origin_of(url)
        lock = self._robots_locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if origin in self._robots:
                return self._robots[origin]
            robots_url = f"{origin}/robots.txt"
            result = await self._fetch(
                robots_url,
                method="GET",
                max_bytes=MAX_ROBOTS_BYTES,
                check_robots=False,
                headers={"Accept": "text/plain,*/*;q=0.5"},
                use_cache=False,
            )
            if result.error is not None:
                robots = RobotsFile.disallow_all(
                    None, f"robots.txt unreachable ({result.error_kind}: {result.error})", robots_url
                )
            elif 200 <= result.status < 300:
                robots = parse_robots(result.content, url=robots_url, status=result.status)
                if result.truncated:
                    robots.warnings.append("robots.txt truncated at 512 KiB")
            elif result.status == 429 or result.status >= 500:
                robots = RobotsFile.disallow_all(result.status, f"robots.txt returned HTTP {result.status}", robots_url)
            elif 400 <= result.status < 500:
                robots = RobotsFile.allow_all(result.status, f"robots.txt returned HTTP {result.status}", robots_url)
            else:
                robots = RobotsFile.disallow_all(
                    result.status, f"unexpected robots.txt status {result.status}", robots_url
                )
            fetched = RobotsFetch(robots=robots, result=result)
            self._robots[origin] = fetched
            if self.config.respect_crawl_delay and robots.mode == "parsed":
                delay = robots.crawl_delay(self.config.robots_agent)
                if delay:
                    self.limiter.set_delay(_host(robots_url), min(delay, self.config.max_crawl_delay))
            return fetched

    async def allowed_by_robots(self, url: str) -> tuple[bool, str]:
        fetched = await self.robots(url)
        decision = fetched.robots.decide(self.config.robots_agent, url)
        return decision.allowed, decision.reason

    # -- requests -------------------------------------------------------------
    def _respect_robots(self, purpose: str) -> bool:
        if purpose == "robots":
            return False
        if purpose == "api":
            return self.config.respect_robots_for_apis
        return self.config.respect_robots

    def _headers_for(self, host: str, extra: Mapping[str, str] | None) -> dict[str, str]:
        headers = {"Accept": _DEFAULT_ACCEPT}
        headers.update(self.config.headers)
        for pattern, values in self.config.headers_by_host.items():
            if host_matches(host, pattern):
                headers.update(values)
        if extra:
            headers.update(extra)
        return headers

    async def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        max_bytes: int | None = None,
        purpose: str = "verify",
        use_cache: bool = True,
        timeout: float | None = None,
    ) -> FetchResult:
        """Fetch *url*. *purpose* is ``verify`` (robots.txt obeyed) or ``api``.

        *timeout*: seconds to wait for this answer, in place of ``http.timeout`` (an API known
        to be slow); connecting still takes at most ``http.connect_timeout``.
        """
        try:
            target = str(httpx.URL(url, params=params)) if params else url
            target = normalize_url(target, strip_tracking=False)
        except (ValueError, httpx.InvalidURL) as exc:
            return FetchResult(url=url, final_url=url, error=str(exc), error_kind="invalid_url", method=method)
        if purpose == "api" and not any(key.lower() == "user-agent" for key in headers or {}):
            headers = {**(headers or {}), "User-Agent": self.config.full_api_user_agent}
        return await self._fetch(
            target,
            method=method.upper(),
            max_bytes=max_bytes or self.config.max_bytes,
            check_robots=self._respect_robots(purpose),
            headers=headers,
            use_cache=use_cache and self.config.cache,
            timeout=timeout,
        )

    async def fetch_json(
        self,
        url: str,
        *,
        params: QueryParams | None = None,
        headers: Mapping[str, str] | None = None,
        purpose: str = "api",
        max_bytes: int | None = None,
    ) -> tuple[Any, FetchResult]:
        """Fetch and decode JSON; returns ``(None, result)`` on failure."""
        merged = {"Accept": "application/json"}
        merged.update(headers or {})
        result = await self.fetch(url, params=params, headers=merged, purpose=purpose, max_bytes=max_bytes)
        if not result.ok:
            return None, result
        try:
            return result.json(), result
        except (ValueError, UnicodeDecodeError) as exc:
            result.error, result.error_kind = f"invalid JSON: {exc}", "decode"
            return None, result

    async def _fetch(
        self,
        url: str,
        *,
        method: str,
        max_bytes: int,
        check_robots: bool,
        headers: Mapping[str, str] | None = None,
        use_cache: bool = True,
        timeout: float | None = None,
    ) -> FetchResult:
        # Headers that change the response are part of the key; a range is never cached.
        varying = tuple(sorted((k.lower(), v) for k, v in (headers or {}).items() if k.lower() in _VARYING_HEADERS))
        if any(name == "range" for name, _ in varying):
            use_cache = False
        cache_key = (method, url, varying)
        if use_cache and cache_key in self._cache:
            cached, cached_limit, _size = self._cache[cache_key]
            if not cached.truncated or cached_limit >= max_bytes:
                self._cache.move_to_end(cache_key)
                self.stats["cache_hits"] += 1
                return FetchResult(**{**cached.__dict__, "from_cache": True})

        # The response time: the HTTP exchanges of the redirect chain, without the waits
        # for robots.txt, the host's turn (rate limit) or a retry.
        network = 0.0
        redirects: list[str] = []
        current = url
        current_method = method
        result: FetchResult | None = None
        cookies = httpx.Cookies()
        for _ in range(self.config.max_redirects + 1):
            host = _host(current)
            problem = await self.check_host(host)
            if problem:
                result = FetchResult(
                    url=url, final_url=current, error=problem, error_kind="blocked_network", method=method
                )
                break
            if check_robots and not current.endswith("/robots.txt"):
                allowed, reason = await self.allowed_by_robots(current)
                if not allowed:
                    self.stats["robots_blocked"] += 1
                    robots = (await self.robots(current)).robots
                    if robots.mode == "disallow_all":
                        # RFC 9309 §2.3.1.4: an unreachable robots.txt means "complete
                        # disallow" for now. That is not a refusal by the site: say so.
                        why = robots.warnings[0] if robots.warnings else "robots.txt unavailable"
                        result = FetchResult(
                            url=url,
                            final_url=current,
                            error=f"not fetched: {why}",
                            error_kind="robots_unavailable",
                            method=method,
                        )
                    else:
                        result = FetchResult(
                            url=url,
                            final_url=current,
                            error=f"robots.txt: {reason}",
                            error_kind="blocked_robots",
                            method=method,
                        )
                    break
            result = await self._request_with_retries(current, current_method, max_bytes, headers, cookies, timeout)
            network += result.elapsed
            result.url = url
            if result.error is None and result.status in _REDIRECTS:
                location = result.header("location")
                if not location:
                    break
                try:
                    next_url = normalize_url(str(httpx.URL(current).join(location)), strip_tracking=False)
                except (ValueError, httpx.InvalidURL) as exc:
                    result.error, result.error_kind = f"invalid redirect: {exc}", "invalid_url"
                    break
                redirects.append(next_url)
                if result.status == 303 and current_method != "HEAD":
                    current_method = "GET"
                current = next_url
                continue
            break
        else:
            result = FetchResult(
                url=url, final_url=current, error="too many redirects", error_kind="too_many_redirects", method=method
            )
        assert result is not None
        result.redirects = redirects
        result.final_url = current
        result.elapsed = network
        if result.error:
            self.stats["errors"] += 1
        # A passing refusal (429, 408 …) is not kept: the next request for the URL is a new try.
        if use_cache and result.error is None and result.status < 500 and result.status not in TRANSIENT_STATUSES:
            self._remember(cache_key, result, max_bytes)
        return result

    def _remember(self, key: _CacheKey, result: FetchResult, max_bytes: int) -> None:
        """Keep a response for the rest of the run, within ``cache_mb`` (least recently used out first)."""
        budget = int(self.config.cache_mb * 1_000_000)
        size = len(result.content) + 2_000  # headers and bookkeeping, roughly
        previous = self._cache.pop(key, None)
        if previous is not None:
            self._cache_bytes -= previous[2]
        if size > budget // 4:
            return
        self._cache[key] = (result, max_bytes, size)
        self._cache_bytes += size
        while self._cache_bytes > budget:
            _key, (_result, _limit, dropped) = self._cache.popitem(last=False)
            self._cache_bytes -= dropped

    async def _request_with_retries(
        self,
        url: str,
        method: str,
        max_bytes: int,
        headers: Mapping[str, str] | None,
        cookies: httpx.Cookies | None = None,
        timeout: float | None = None,
    ) -> FetchResult:
        host = _host(url)
        attempt = 0
        while True:
            async with self.limiter.slot(host):
                result = await self._request_once(url, method, max_bytes, headers, cookies, timeout)
            retryable = result.error_kind in ("timeout", "connect", "protocol") or (
                result.error is None and result.status in _RETRY_STATUSES
            )
            if not retryable or attempt >= self.config.retries:
                return result
            delay = self.config.backoff * (2**attempt)
            if result.error is None:
                advertised = _retry_after(result.header("retry-after"))
                if advertised is not None:
                    if advertised > self.config.max_retry_after:
                        return result
                    delay = max(delay, advertised)
            self.limiter.penalize(host, delay)
            logger.debug("retrying %s in %.1fs (%s)", url, delay, result.error or result.status)
            attempt += 1

    async def _request_once(
        self,
        url: str,
        method: str,
        max_bytes: int,
        headers: Mapping[str, str] | None,
        cookies: httpx.Cookies | None = None,
        timeout: float | None = None,
    ) -> FetchResult:
        started = time.monotonic()
        result = await self._exchange(url, method, max_bytes, headers, cookies, timeout)
        result.elapsed = time.monotonic() - started
        return result

    async def _exchange(
        self,
        url: str,
        method: str,
        max_bytes: int,
        headers: Mapping[str, str] | None,
        cookies: httpx.Cookies | None,
        timeout: float | None = None,
    ) -> FetchResult:
        client = self._ensure_client()
        self.stats["requests"] += 1
        request_headers = self._headers_for(_host(url), headers)
        try:
            if cookies is not None and "cookie" not in {key.lower() for key in request_headers}:
                probe = httpx.Request(method, url)
                cookies.set_cookie_header(probe)
                if probe.headers.get("cookie"):
                    request_headers["Cookie"] = probe.headers["cookie"]
            wait = (
                httpx.Timeout(timeout, connect=self.config.connect_timeout)
                if timeout is not None
                else httpx.USE_CLIENT_DEFAULT
            )
            async with client.stream(method, url, headers=request_headers, timeout=wait) as response:
                if cookies is not None:
                    cookies.extract_cookies(response)
                chunks: list[bytes] = []
                total = 0
                truncated = False
                if method != "HEAD" and response.status_code not in _REDIRECTS:
                    async for chunk in response.aiter_bytes():
                        if total + len(chunk) > max_bytes:
                            chunks.append(chunk[: max_bytes - total])
                            total = max_bytes
                            truncated = True
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                items = response.extensions.get(_REDIRECT_HEADERS) or response.headers.multi_items()
                raw = [(k.lower(), v) for k, v in items]
                merged: dict[str, str] = {}
                for key, value in raw:
                    merged[key] = f"{merged[key]}, {value}" if key in merged else value
                return FetchResult(
                    url=url,
                    final_url=url,
                    status=response.status_code,
                    headers=merged,
                    raw_headers=raw,
                    content=b"".join(chunks),
                    truncated=truncated,
                    method=method,
                )
        except httpx.TimeoutException as exc:
            return FetchResult(url=url, final_url=url, error=f"timeout: {exc!s}", error_kind="timeout", method=method)
        except httpx.ConnectError as exc:
            if isinstance(exc.__cause__, _Refused):
                error = str(exc.__cause__)
                return FetchResult(url=url, final_url=url, error=error, error_kind="blocked_network", method=method)
            return FetchResult(
                url=url, final_url=url, error=f"connection failed: {exc}", error_kind="connect", method=method
            )
        except ssl.SSLError as exc:  # httpcore before 1.0.6 lets it through, later ones say ConnectError
            return FetchResult(
                url=url, final_url=url, error=f"connection failed: {exc}", error_kind="connect", method=method
            )
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError) as exc:
            return FetchResult(
                url=url, final_url=url, error=f"protocol error: {exc}", error_kind="protocol", method=method
            )
        except httpx.HTTPError as exc:
            return FetchResult(url=url, final_url=url, error=f"http error: {exc}", error_kind="http", method=method)
        except httpx.InvalidURL as exc:  # no HTTPError: a URL httpx will not send (longer than 64 KiB …)
            return FetchResult(
                url=url, final_url=url, error=f"invalid URL: {exc}", error_kind="invalid_url", method=method
            )


def _host(url: str) -> str:
    try:
        return httpx.URL(url).host
    except httpx.InvalidURL:
        return ""
