"""The Common Crawl discoverer reading the index files (cluster.idx and cdx blocks) of a simulated data server."""

from __future__ import annotations

import gzip
import json
import logging
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from source_discovery.pipeline import Pipeline
from source_discovery.plugins.discoverers import commoncrawl
from source_discovery.plugins.discoverers.commoncrawl import surt_range
from tests.mockweb import MockWeb
from tests.test_discoverers import by_uri, cc_collection, discover

DATA = "data.commoncrawl.org"
BASE = "/cc-index/collections/CC-MAIN-2026-40/indexes"


def surt(url: str) -> str:
    host, _, path = url.split("://", 1)[1].partition("/")
    host = host.removeprefix("www.")
    return ",".join(reversed(host.split("."))) + ")/" + path


def capture(url: str, status: str = "200", mime: str = "text/html", languages: str = "tur") -> str:
    record = {"url": url, "status": status, "mime": mime, "languages": languages, "timestamp": "20261001000000"}
    return f"{surt(url)} 20261001000000 {json.dumps(record)}"


class DataServer:
    """cdx-00000.gz made of blocks of *per_block* captures (each its own gzip member), and its cluster.idx."""

    def __init__(self, urls: list[str], per_block: int = 3, *, filler: int = 0) -> None:
        lines = sorted(capture(url) for url in urls)
        self.cdx = b""
        self.offsets: list[int] = []
        index_lines: list[str] = []
        for number, start in enumerate(range(0, len(lines), per_block), start=1):
            block = lines[start : start + per_block]
            member = gzip.compress(("\n".join(block) + "\n").encode())
            self.offsets.append(len(self.cdx))
            index_lines.append(f"{block[0].rsplit(' {', 1)[0]}\tcdx-00000.gz\t{len(self.cdx)}\t{len(member)}\t{number}")
            self.cdx += member
        # Lines of other hosts before and after ours, so that cluster.idx is searched, not read whole.
        # (They point at the first block, whose captures are of none of the patterns asked about.)
        first = f"cdx-00000.gz\t0\t{self.offsets[1] if len(self.offsets) > 1 else len(self.cdx)}"
        before = [f"aa,example{i:06d})/ 20261001000000\t{first}\t0" for i in range(filler)]
        after = [f"zz,example{i:06d})/ 20261001000000\t{first}\t0" for i in range(filler)]
        self.cluster = ("\n".join([*before, *index_lines, *after]) + "\n").encode()
        self.asked: list[tuple[str, str]] = []
        self.failing: set[int] = set()  # offsets of blocks answered 503

    def handler(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        wanted = request.headers.get("range", "")
        self.asked.append((name, wanted))
        body = {"cluster.idx": self.cluster, "cdx-00000.gz": self.cdx}.get(name)
        if body is None:
            return httpx.Response(404)
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", wanted)
        if not match:
            return httpx.Response(200, content=body)
        start, end = int(match[1]), min(int(match[2]), len(body) - 1)
        if name == "cdx-00000.gz" and start in self.failing:
            return httpx.Response(503, text="slow down")
        return httpx.Response(
            206, content=body[start : end + 1], headers={"content-range": f"bytes {start}-{end}/{len(body)}"}
        )

    def blocks_read(self) -> int:
        return sum(1 for name, _ in self.asked if name == "cdx-00000.gz")


def serve(web: MockWeb, server: DataServer) -> None:
    cc_collection(web)
    for name in ("cluster.idx", "cdx-00000.gz"):
        web.add(DATA, f"{BASE}/{name}", server.handler)


def cc(make_pipeline: Callable[..., Pipeline], **params: Any) -> tuple[Pipeline, dict[str, Any]]:
    defaults: dict[str, Any] = {"patterns": ["*.gov.tr"], "language": "tr", "min_pages_per_host": 1}
    return discover(make_pipeline, "commoncrawl", {**defaults, **params})


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("*.gov.tr", ("tr,gov)", "tr,gov-")),
        ("*.GOV.TR", ("tr,gov)", "tr,gov-")),
        ("example.org", ("org,example)/", "org,example)0")),
        ("www.example.org/*", ("org,example)/", "org,example)0")),
        ("https://example.org/", ("org,example)/", "org,example)0")),
        ("example.org/path/*", None),
        ("*.gov.tr/x", None),
        ("", None),
    ],
)
def test_surt_range(pattern: str, expected: tuple[str, str] | None) -> None:
    assert surt_range(pattern) == expected


def test_surt_range_holds_the_host_and_its_subdomains_only() -> None:
    start, end = surt_range("*.gov.tr") or ("", "")
    for url, inside in [
        ("https://gov.tr/", True),
        ("https://www.112.gov.tr/a", True),
        ("https://a.b.gov.tr/", True),
        ("https://gov.tr.example.com/", False),
        ("https://govx.tr/", False),
        ("https://gov-tr.tr/", False),
        ("https://edu.tr/", False),
    ]:
        assert (start <= surt(url) < end) is inside, url


def test_commoncrawl_reads_the_index_files(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commoncrawl, "CLUSTER_WINDOW", 512)  # cluster.idx is searched by ranges
    urls = [f"https://k{i:02d}.gov.tr/p{j}" for i in range(12) for j in range(3)]
    urls += ["https://www.edu.tr/x", "https://a.edu.tr/y", "https://zz.gov.tr.example.com/"]
    server = DataServer(urls, filler=200)
    serve(web, server)
    pipeline, stats = cc(make_pipeline, max_pages=50)
    assert not stats["errors"]
    hosts = {uri.split("/")[2] for uri in by_uri(pipeline)}
    assert hosts == {f"k{i:02d}.gov.tr" for i in range(12)}  # neither edu.tr nor gov.tr.example.com
    idx_reads = [r for name, r in server.asked if name == "cluster.idx"]
    assert all(r.startswith("bytes=") for r in idx_reads)
    assert len(idx_reads) < len(server.cluster) // 512  # searched, not read whole
    assert all(r.startswith("bytes=") for name, r in server.asked if name == "cdx-00000.gz")
    # No request to the index server beyond the collection's name.
    assert not [r for r in web.requests if r.url.host == "index.commoncrawl.org" and "index" in r.url.path[1:]]


def test_commoncrawl_reads_index_files_spread_and_up_to_max_pages(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    urls = [f"https://k{i:03d}.gov.tr/p{j}" for i in range(40) for j in range(3)]
    server = DataServer(urls)  # 40 blocks of one host each
    serve(web, server)
    with caplog.at_level(logging.INFO):
        pipeline, stats = cc(make_pipeline, max_pages=4)
    assert not stats["errors"]
    assert server.blocks_read() == 4
    assert "*.gov.tr: 4 of 4 index pages read (spread over 40), 12 captures, 12 kept" in caplog.text
    hosts = {uri.split("/")[2] for uri in by_uri(pipeline)}
    assert hosts == {"k000.gov.tr", "k010.gov.tr", "k020.gov.tr", "k030.gov.tr"}  # spread over the blocks


def test_commoncrawl_asks_again_a_block_that_failed(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    urls = [f"https://k{i}.gov.tr/p{j}" for i in range(3) for j in range(3)]
    server = DataServer(urls)
    serve(web, server)
    server.failing = {server.offsets[1]}  # the middle block, read first
    original = server.handler

    def once(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if response.status_code == 503:
            server.failing.clear()  # answers the second time
        return response

    web.add(DATA, f"{BASE}/cdx-00000.gz", once)
    with caplog.at_level(logging.INFO):
        pipeline, stats = cc(make_pipeline)
    assert not stats["errors"]
    assert "asked again later" in caplog.text
    assert len(by_uri(pipeline)) == 3


def test_commoncrawl_a_pattern_without_captures_in_the_files_is_no_error(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    serve(web, DataServer([f"https://k{i}.edu.tr/" for i in range(6)], filler=20))
    pipeline, stats = cc(make_pipeline, patterns=["*.av.tr"])
    assert not stats["errors"]
    assert not by_uri(pipeline)


def test_commoncrawl_cluster_index_not_read_is_an_error(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    cc_collection(web)
    web.add(DATA, f"{BASE}/cluster.idx", lambda request: httpx.Response(403, text="denied"))
    _pipeline, stats = cc(make_pipeline)
    assert len(stats["errors"]) == 1
    assert "cluster.idx: HTTP 403" in stats["errors"][0]


def test_commoncrawl_refuses_a_pattern_the_files_cannot_answer(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    serve(web, DataServer(["https://k.gov.tr/"]))
    _pipeline, stats = cc(make_pipeline, patterns=["example.org/path/*"])
    assert len(stats["errors"]) == 1
    assert "pattern not understood" in stats["errors"][0]
