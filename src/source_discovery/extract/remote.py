"""Reading parts of a remote file with HTTP range requests.

A zip archive lists its members at its end; a 3 GB corpus need not be downloaded to see
what it holds or to read one of its files. :class:`RemoteFile` reads byte ranges through
a fetch function (in practice the shared :class:`~source_discovery.http.fetcher.Fetcher`,
so robots.txt, politeness delays, the user agent and the private-network guard apply to
every request), caches whole blocks and stops after a request budget.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol


class RemoteError(Exception):
    """A part of the remote file could not be read."""


class RangeNotSupported(RemoteError):
    """The server answers range requests with the whole file."""


class _Response(Protocol):
    status: int
    content: bytes
    error: str | None
    truncated: bool

    def header(self, name: str) -> str | None: ...


FetchRange = Callable[[str, Mapping[str, str], int], Awaitable[_Response]]
_CONTENT_RANGE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


class RemoteFile:
    """Random access to ``url`` by byte ranges, with a block cache and a request budget."""

    def __init__(
        self,
        fetch: FetchRange,
        url: str,
        size: int | None = None,
        *,
        block: int = 1 << 20,
        max_requests: int = 24,
        whole_file_limit: int = 8_000_000,
    ) -> None:
        self.fetch = fetch
        self.url = url
        self.size = size
        self.block = block
        self.max_requests = max_requests
        self.whole_file_limit = whole_file_limit
        self.requests = 0
        self.bytes_read = 0
        self._blocks: dict[int, bytes] = {}
        self._whole: bytes | None = None

    async def read(self, offset: int, length: int) -> bytes:
        """Bytes ``offset … offset+length`` (fewer at the end of the file)."""
        if length <= 0:
            return b""
        if offset < 0:
            size = await self.ensure_size()
            offset = max(0, size + offset)
        if self._whole is not None:
            return self._whole[offset : offset + length]
        if self.size is not None:
            length = max(0, min(length, self.size - offset))
            if not length:
                return b""
        first, last = offset // self.block, (offset + length - 1) // self.block
        missing = [index for index in range(first, last + 1) if index not in self._blocks]
        while missing:  # contiguous runs of missing blocks in one request each
            run_start = run_end = missing.pop(0)
            while missing and missing[0] == run_end + 1:
                run_end = missing.pop(0)
            data = await self._fetch(run_start * self.block, (run_end + 1) * self.block)
            if self._whole is not None:
                return self._whole[offset : offset + length]
            for index in range(run_start, run_end + 1):
                start = (index - run_start) * self.block
                self._blocks[index] = data[start : start + self.block]
        joined = b"".join(self._blocks.get(index, b"") for index in range(first, last + 1))
        start = offset - first * self.block
        return joined[start : start + length]

    async def ensure_size(self) -> int:
        if self.size is None:
            await self.read(0, 1)
        if self.size is None:
            raise RemoteError("the size of the file is unknown")
        return self.size

    async def _fetch(self, start: int, end: int) -> bytes:
        if self.requests >= self.max_requests:
            raise RemoteError(f"more than {self.max_requests} requests needed")
        if self.size is not None:
            end = min(end, self.size)
        self.requests += 1
        headers = {"Range": f"bytes={start}-{end - 1}", "Accept-Encoding": "identity"}
        response = await self.fetch(self.url, headers, end - start)
        if response.error:
            raise RemoteError(response.error)
        if response.status == 206:
            match = _CONTENT_RANGE.match(response.header("content-range") or "")
            if match and match.group(3) != "*":
                self.size = int(match.group(3))
            self.bytes_read += len(response.content)
            return response.content
        if response.status == 200:
            # The server ignored the range and sends the file from its start.
            self.bytes_read += len(response.content)
            if not response.truncated:
                self._whole = response.content
                self.size = len(response.content)
                return response.content
            length = response.header("content-length")
            if length and length.isdigit():
                self.size = int(length)
            return await self._download_whole()
        if response.status == 416:
            raise RemoteError("requested range not satisfiable")
        raise RemoteError(f"HTTP {response.status}")

    async def _download_whole(self) -> bytes:
        """Without range support, a small file is downloaded once and read from memory."""
        if self.size is not None and self.size > self.whole_file_limit:
            raise RangeNotSupported(
                f"the server does not support range requests and the file has more than {self.whole_file_limit:,} bytes"
            )
        if self.requests >= self.max_requests:
            raise RemoteError(f"more than {self.max_requests} requests needed")
        self.requests += 1
        response = await self.fetch(self.url, {"Accept-Encoding": "identity"}, self.whole_file_limit + 1)
        if response.error or response.status != 200:
            raise RemoteError(response.error or f"HTTP {response.status}")
        self.bytes_read += len(response.content)
        if response.truncated or len(response.content) > self.whole_file_limit:
            raise RangeNotSupported(
                f"the server does not support range requests and the file has more than {self.whole_file_limit:,} bytes"
            )
        self._whole = response.content
        self.size = len(response.content)
        return response.content

    async def download(self, limit: int) -> bytes:
        """The whole file, if it is at most *limit* bytes."""
        size = await self.ensure_size()
        if size > limit:
            raise RemoteError(f"the file has {size:,} bytes, more than the limit of {limit:,}")
        if self._whole is not None:
            return self._whole
        return await self.read(0, size)
