"""A local forward proxy that checks every connection the browser makes.

Request interception in the browser does not see the hops of a redirect, nor every kind
of connection: a page could send the browser to ``http://169.254.169.254/`` (a cloud
metadata service) or to a service on the crawler's own machine. All the browser's
traffic therefore goes through this proxy, which refuses any target the fetcher refuses
(private and local addresses, unless allowed) and connects to the address it checked,
so that a second DNS answer cannot point elsewhere. It answers only clients that know
its credentials, so that other programs on the machine cannot use it (nor the
credentials of the environment's proxy). When the environment has an HTTP
proxy of its own (``HTTPS_PROXY``), connections are passed on to it, except to the hosts
``NO_PROXY`` sends past it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import ipaddress
import re
import urllib.request
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

import httpx

if TYPE_CHECKING:
    from source_discovery.http.fetcher import Fetcher

_HOP_HEADERS = frozenset({"proxy-connection", "proxy-authorization", "connection", "keep-alive"})
_MAX_HEAD = 64 * 1024


class _Refused(Exception):
    pass


def _upstream_from_env(scheme: str) -> tuple[str, int, str | None] | None:
    # Read as httpx reads them (the lower-case name first, then ALL_PROXY), so that the browser
    # goes through the proxy the other requests go through.
    proxies = urllib.request.getproxies()
    for value in (proxies.get(scheme), proxies.get("all"), proxies.get("https") if scheme == "http" else None):
        if not value:
            continue
        parts = urlsplit(value if "://" in value else f"http://{value}")
        if parts.scheme != "http" or not parts.hostname:
            continue  # only plain HTTP proxies can be chained here
        auth = None
        if parts.username:
            token = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()
            auth = "Basic " + base64.b64encode(token).decode()
        return parts.hostname, parts.port or 80, auth
    return None


def _skips_proxy(scheme: str, host: str, port: int) -> bool:
    """Whether ``NO_PROXY`` sends a request to *host* past the proxy, as httpx reads it.

    ``*`` covers every host; ``corp.example`` the name and its subdomains, ``.corp.example``
    only the subdomains; addresses and ``localhost`` exactly; a URL form
    (``http://corp.example:8443``) only its scheme and port.
    """
    try:
        target = httpx.URL(scheme=scheme, host=host, port=port, path="/")
    except (httpx.InvalidURL, ValueError):
        return False
    for entry in (item.strip() for item in urllib.request.getproxies().get("no", "").split(",")):
        if entry == "*":
            return True
        if not entry:
            continue
        if "://" not in entry:
            bare = entry.split("/", 1)[0]
            if _is_address(bare, ipaddress.IPv4Address) or entry.lower() == "localhost":
                entry = f"all://{entry}"
            elif _is_address(bare, ipaddress.IPv6Address):
                entry = f"all://[{entry}]"
            else:
                entry = f"all://*{entry}"
        try:
            pattern = httpx.URL(entry)
        except (httpx.InvalidURL, ValueError):
            continue
        name = "" if pattern.host == "*" else pattern.host
        if not name or pattern.scheme not in ("all", target.scheme):
            continue  # a scheme alone is not a host to skip the proxy for
        if pattern.port is not None and pattern.port != target.port:
            continue
        if name.startswith("*."):
            wanted = rf"^.+\.{re.escape(name[2:])}$"
        elif name.startswith("*"):
            wanted = rf"^(.+\.)?{re.escape(name[1:])}$"
        else:
            wanted = rf"^{re.escape(name)}$"
        if re.match(wanted, target.host):
            return True
    return False


def _is_address(text: str, kind: type[ipaddress.IPv4Address | ipaddress.IPv6Address]) -> bool:
    try:
        kind(text)
    except ValueError:
        return False
    return True


def _close(writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(Exception):
        writer.close()


def _split_target(target: str, default_port: int) -> tuple[str, int]:
    host, _, port = target.rpartition(":") if not target.endswith("]") else (target, "", "")
    if not host or not port.isdigit():
        return target.strip("[]"), default_port
    return host.strip("[]"), int(port)


class GuardProxy:
    """Forward proxy on 127.0.0.1 for one browser; start with :meth:`start`."""

    def __init__(
        self,
        fetcher: Fetcher,
        *,
        connect_timeout: float = 15.0,
        use_env: bool | None = None,
        credentials: tuple[str, str] | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.connect_timeout = connect_timeout
        self.use_env = fetcher.config.trust_env if use_env is None else use_env
        self._auth = (
            "Basic " + base64.b64encode(f"{credentials[0]}:{credentials[1]}".encode()).decode() if credentials else None
        )
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.refused: list[str] = []

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=_MAX_HEAD)
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    # -- connections ----------------------------------------------------------------
    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            await self._handle(reader, writer)
        except (_Refused, ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            pass
        except asyncio.CancelledError:
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()
            if task is not None:
                self._tasks.discard(task)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
        request_line, *header_lines = head.decode("latin-1").split("\r\n")
        method, target, version = ([*request_line.split(" ", 2), "", ""])[:3]
        if self._auth is not None and not self._authorized(header_lines):
            writer.write(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b'Proxy-Authenticate: Basic realm="source-discovery"\r\n'
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            with contextlib.suppress(Exception):
                await writer.drain()
            return
        if method.upper() == "CONNECT":
            host, port = _split_target(target, 443)
            upstream = await self._open(host, port, tunnel=True, writer=writer)
            if upstream is None:
                return
            up_reader, up_writer = upstream
            try:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await self._relay(reader, writer, up_reader, up_writer, either=True)
            finally:
                _close(up_writer)
            return
        parts = urlsplit(target)
        if parts.scheme != "http" or not parts.hostname:
            await self._refuse(writer, f"unsupported request {method} {target[:100]}", status=400)
            return
        host, port = parts.hostname, parts.port or 80
        upstream = await self._open(host, port, tunnel=False, writer=writer)
        if upstream is None:
            return
        up_reader, up_writer = upstream
        try:
            via_proxy, auth = self._upstream_info(host, port)
            headers = [h for h in header_lines if h and h.split(":", 1)[0].strip().lower() not in _HOP_HEADERS]
            headers.append("Connection: close")
            if via_proxy and auth:
                headers.append(f"Proxy-Authorization: {auth}")
            path = target if via_proxy else (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            request = f"{method} {path} {version}\r\n" + "\r\n".join(headers) + "\r\n\r\n"
            up_writer.write(request.encode("latin-1"))
            await up_writer.drain()
            await self._relay(reader, writer, up_reader, up_writer, either=False)
        finally:
            _close(up_writer)  # also when cancelled: the relay's own clean-up awaits

    def _authorized(self, header_lines: list[str]) -> bool:
        for line in header_lines:
            name, _, value = line.partition(":")
            if name.strip().lower() == "proxy-authorization" and self._auth is not None:
                return hmac.compare_digest(value.strip().encode(), self._auth.encode())
        return False

    def _upstream_info(self, host: str, port: int) -> tuple[bool, str | None]:
        if self.fetcher.private_host_allowed(host) or not self.use_env or _skips_proxy("http", host, port):
            return False, None
        found = _upstream_from_env("http")
        return (found is not None, found[2] if found else None)

    async def _open(
        self, host: str, port: int, *, tunnel: bool, writer: asyncio.StreamWriter
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        upstream = None
        scheme = "https" if tunnel else "http"
        if self.use_env and not self.fetcher.private_host_allowed(host) and not _skips_proxy(scheme, host, port):
            upstream = _upstream_from_env(scheme)
        if upstream is not None:
            # Behind the environment's proxy, which resolves names itself: refuse what the
            # fetcher refuses without resolving (local names, private literals).
            problem = await self.fetcher.check_host(host)
            if problem:
                await self._refuse(writer, problem)
                return None
            proxy_host, proxy_port, auth = upstream
            reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(proxy_host, proxy_port, limit=_MAX_HEAD), timeout=self.connect_timeout
            )
            if tunnel:
                try:
                    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
                    if auth:
                        lines.append(f"Proxy-Authorization: {auth}")
                    up_writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
                    await up_writer.drain()
                    answer = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=self.connect_timeout)
                except BaseException:
                    _close(up_writer)
                    raise
                status = answer.split(b" ", 2)[1:2]
                if status != [b"200"]:
                    _close(up_writer)
                    await self._refuse(writer, f"upstream proxy refused {host}:{port}", status=502)
                    return None
            return reader, up_writer
        addresses, problem = await self.fetcher.public_addresses(host)
        if problem or not addresses:
            await self._refuse(writer, problem or f"cannot resolve {host}")
            return None
        last: Exception | None = None
        for address in addresses[:4]:  # the checked addresses: no second resolution
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(address, port, limit=_MAX_HEAD), timeout=self.connect_timeout
                )
            except (OSError, asyncio.TimeoutError) as exc:
                last = exc
        await self._refuse(writer, f"cannot connect to {host}:{port}: {last}", status=502)
        return None

    async def _refuse(self, writer: asyncio.StreamWriter, reason: str, *, status: int = 403) -> None:
        if len(self.refused) < 50:
            self.refused.append(reason)
        body = reason.encode("utf-8", "replace")
        writer.write(
            f"HTTP/1.1 {status} Refused\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + body
        )
        with contextlib.suppress(Exception):
            await writer.drain()

    async def _relay(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
        *,
        either: bool,
    ) -> None:
        async def pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            try:
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            except (ConnectionError, OSError):
                pass

        outbound = asyncio.ensure_future(pipe(reader, up_writer))
        inbound = asyncio.ensure_future(pipe(up_reader, writer))
        try:
            if either:
                await asyncio.wait({outbound, inbound}, return_when=asyncio.FIRST_COMPLETED)
            else:
                await inbound  # one request per connection: done when the answer is
        finally:
            for task in (outbound, inbound):
                task.cancel()
            await asyncio.gather(outbound, inbound, return_exceptions=True)
