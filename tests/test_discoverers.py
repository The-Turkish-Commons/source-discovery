"""Discoverers against mocked versions of the public APIs they use."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from source_discovery.pipeline import Pipeline
from source_discovery.plugins.discoverers import huggingface
from source_discovery.plugins.discoverers._util import as_count
from source_discovery.plugins.discoverers.huggingface import card_sizes, item_claims
from tests.mockweb import MockWeb, text


def discover(
    make_pipeline: Callable[..., Pipeline], plugin: str, params: dict[str, Any], extra: list[str] | None = None
) -> tuple[Pipeline, dict[str, Any]]:
    overrides = [
        "discovery.discoverers.seeds.enabled=false",
        f"discovery.discoverers.under_test.plugin={plugin}",
        f"discovery.discoverers.under_test.params={json.dumps(params)}",
        *(extra or []),
    ]
    pipeline = make_pipeline("default", overrides, seeds=False)
    outcome = asyncio.run(pipeline.run(stages=["discover"]))
    return pipeline, outcome.stats["discover"]


def by_uri(pipeline: Pipeline) -> dict[str, Any]:
    return {s.uri: s for s in pipeline.catalog.sources(limit=1000)}


def json_response(data: Any, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=data, headers=headers)

    return handler


def test_seed_files(make_pipeline: Callable[..., Pipeline], tmp_path: Path) -> None:
    seeds = tmp_path / "seeds.txt"
    seeds.write_text("# comment\nhttps://a.example/ | dataset | Dataset A\n\nhttps://b.example/  # trailing\n")
    pipeline, _stats = discover(make_pipeline, "seeds", {"files": [str(seeds)], "urls": ["https://c.example/"]})
    sources = by_uri(pipeline)
    assert set(sources) == {"https://a.example/", "https://b.example/", "https://c.example/"}
    assert sources["https://a.example/"].kind == "dataset"
    assert sources["https://a.example/"].title == "Dataset A"


def test_missing_seed_file_is_reported(make_pipeline: Callable[..., Pipeline]) -> None:
    _, stats = discover(make_pipeline, "seeds", {"files": ["/nonexistent/seeds.txt"]})
    assert stats["errors"]


def cc_collection(web: MockWeb) -> None:
    web.add("index.commoncrawl.org", "/collinfo.json", json_response([{"id": "CC-MAIN-2026-40"}]))


def cc_lines(host: str, count: int, language: str = "tur") -> str:
    record = {"status": "200", "mime": "text/html", "languages": language, "timestamp": "20261001000000"}
    return "\n".join(json.dumps({**record, "url": f"https://{host}/p{i}"}) for i in range(count))


def cc_pages(count: int) -> httpx.Response:
    return httpx.Response(200, json={"pages": count, "pageSize": 1, "blocks": count})


def cc_gateway_timeout() -> httpx.Response:
    return httpx.Response(504, text="<title>504 Gateway Time-out</title>", headers={"content-type": "text/html"})


def test_commoncrawl(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    cc_collection(web)
    captured: list[httpx.Request] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.params.get("showNumPages") == "true":
            return cc_pages(1)
        not_found = {"url": "https://c.example.tr/gone", "status": "404", "mime": "text/html", "languages": "tur"}
        image = {"url": "https://c.example.tr/logo.png", "status": "200", "mime": "image/png"}
        lines = [cc_lines("a.example.tr", 5), cc_lines("b.example.tr", 4, "eng"), cc_lines("c.example.tr", 2)]
        lines += [json.dumps(not_found), json.dumps(image)]
        return httpx.Response(200, text="\n".join(lines) + "\nnot json\n")

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    pipeline, _stats = discover(
        make_pipeline, "commoncrawl", {"source": "index", "patterns": ["*.example.tr"], "language": "tr"}
    )
    # c.example.tr: 2 HTML pages only, the 404 and the image do not pass the filters (min_pages_per_host 3)
    assert list(by_uri(pipeline)) == ["https://a.example.tr/"]
    source = by_uri(pipeline)["https://a.example.tr/"]
    claims = source.metadata["claims"]["under_test"]
    assert claims["cc_pages"] == 5
    assert claims["cc_language_share"] == 1.0
    count, page = captured
    assert count.url.params["url"] == "*.example.tr"
    # The page is asked for as the index documents it: the filters are applied to what it answers.
    assert sorted(page.url.params.keys()) == ["output", "page", "url"]
    assert (page.url.params["url"], page.url.params["page"]) == ("*.example.tr", "0")
    assert page.extensions["timeout"]["read"] == 60.0  # not http.timeout: the index server is slow
    provenance = pipeline.catalog.discoveries(source.id)[0]
    assert provenance.artifact  # the raw API response was archived


def test_commoncrawl_finds_hosts_where_the_index_rejects_filtered_pages(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    # As index.commoncrawl.org answered on 2026-12-28 (CC-MAIN-2026-51, *.gov.tr, page 3): asked
    # for with filter=status:200 and ~mime:html, "No Captures found" (404); the same page without
    # them, 3,000 captures, 2,217 of them HTML answered 200. (limit and fl are not sent either.)
    cc_collection(web)

    def cdx(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("showNumPages") == "true":
            return cc_pages(105)
        if {"filter", "limit", "fl"} & set(params.keys()):
            return httpx.Response(404, json={"message": "No Captures found for: *.gov.tr"})
        page = params["page"]
        return httpx.Response(200, text=cc_lines(f"kurum{page}.gov.tr", 4))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    params = {"patterns": ["*.gov.tr"], "language": "tr", "max_pages": 15, "min_pages_per_host": 3}
    with caplog.at_level(logging.INFO):
        pipeline, stats = discover(make_pipeline, "commoncrawl", {"source": "index", **params})
    assert len(by_uri(pipeline)) == 15
    assert not stats["errors"]
    assert "*.gov.tr: 15 of 15 index pages read (spread over 105), 60 captures, 60 kept" in caplog.text


def test_commoncrawl_says_when_no_capture_passes_the_filters(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    cc_collection(web)

    def cdx(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("showNumPages") == "true":
            return cc_pages(1)
        record = {"url": "https://a.x.tr/", "status": "301", "mime": "unk", "languages": "tur"}
        return httpx.Response(200, text=json.dumps(record))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    with caplog.at_level(logging.INFO):
        pipeline, _stats = discover(
            make_pipeline, "commoncrawl", {"source": "index", "patterns": ["*.x.tr"], "language": "tr"}
        )
    assert not by_uri(pipeline)
    assert "*.x.tr: none of the 1 captures read passes the filters (=status:200, ~mime:html)" in caplog.text


@pytest.mark.parametrize(
    ("text", "record", "expected"),
    [
        ("=status:200", {"status": "200"}, True),
        ("=status:200", {"status": "2000"}, False),
        ("!=status:200", {"status": "404"}, True),
        ("~mime:html", {"mime": "text/html"}, True),
        ("~mime:html", {"mime": "unk", "mime-detected": "application/xhtml+xml"}, True),
        ("~mime:html", {"mime": "image/png"}, False),
        ("~mime:html", {}, False),
        ("!~mime:html", {}, True),
        ("languages:^tur", {"languages": "tur,eng"}, True),
        ("languages:^tur", {"languages": "eng,tur"}, False),
    ],
)
def test_commoncrawl_capture_filter(text: str, record: dict[str, str], expected: bool) -> None:
    from source_discovery.plugins.discoverers.commoncrawl import CaptureFilter

    assert CaptureFilter(text)(record) is expected


@pytest.mark.parametrize("text", ["status", "=:200", "languages:(tur"])
def test_commoncrawl_refuses_a_filter_it_cannot_apply(text: str) -> None:
    from pydantic import ValidationError

    from source_discovery.plugins.discoverers.commoncrawl import CommonCrawlParams

    with pytest.raises(ValidationError):
        CommonCrawlParams(patterns=["*.x.tr"], filters=[text])


def test_commoncrawl_reads_pages_spread_over_the_whole_index(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    # The index is in the order of host names: its first pages hold only the hosts named a…, b…
    cc_collection(web)
    pages: list[str] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("showNumPages") == "true":
            return cc_pages(100)
        page = request.url.params["page"]
        pages.append(page)
        return httpx.Response(200, text=cc_lines(f"h{page}.example.tr", 3))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    params = {"patterns": ["*.example.tr"], "language": "tr", "max_pages": 4}
    pipeline, _stats = discover(make_pipeline, "commoncrawl", {"source": "index", **params})
    assert pages == ["50", "25", "75", "0"]  # the middle first: any first part of the reading is spread too
    sources = by_uri(pipeline)
    assert set(sources) == {f"https://h{page}.example.tr/" for page in pages}
    provenance = pipeline.catalog.discoveries(sources["https://h25.example.tr/"].id)[0]
    assert "page=25" in (provenance.api_url or "")  # the index page the host was seen on


def test_commoncrawl_an_empty_page_does_not_end_the_reading(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    cc_collection(web)
    pages: list[str] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("showNumPages") == "true":
            return cc_pages(3)
        page = request.url.params["page"]
        pages.append(page)
        if page == "1":  # twice: the page is taken for empty
            return httpx.Response(404, json={"message": "No Captures found for: example.tr"})
        return httpx.Response(200, text=cc_lines(f"h{page}.example.tr", 3))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    pipeline, stats = discover(
        make_pipeline, "commoncrawl", {"source": "index", "patterns": ["*.example.tr"], "language": "tr"}
    )
    assert pages == ["1", "0", "2", "1"]
    assert set(by_uri(pipeline)) == {"https://h0.example.tr/", "https://h2.example.tr/"}
    assert not stats["errors"]


def test_commoncrawl_reads_a_pattern_up_to_its_record_budget(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    cc_collection(web)
    asked: list[str] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("showNumPages") == "true":
            return cc_pages(10)
        page = request.url.params["page"]
        asked.append(page)
        return httpx.Response(200, text=cc_lines(f"h{page}.example.tr", 5))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    params = {"patterns": ["*.example.tr"], "language": "tr", "records_per_pattern": 8}
    pipeline, _stats = discover(make_pipeline, "commoncrawl", {"source": "index", **params})
    assert asked == ["5", "2"]  # 5 captures kept on the first page, 3 of the second reach the budget
    sources = by_uri(pipeline)
    assert set(sources) == {"https://h5.example.tr/", "https://h2.example.tr/"}
    assert sources["https://h2.example.tr/"].metadata["claims"]["under_test"]["cc_pages"] == 3


def test_commoncrawl_goes_on_when_a_pattern_fails(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    cc_collection(web)
    asked: list[str] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("showNumPages") == "true":
            pattern = request.url.params["url"]
            asked.append(pattern)
            return cc_pages(1) if pattern == "*.ok.tr" else cc_gateway_timeout()  # the index server is overloaded
        return httpx.Response(200, text=cc_lines("a.ok.tr", 5))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    params = {"patterns": ["*.down.tr", "*.ok.tr", "*.x.tr", "*.y.tr", "*.z.tr"], "language": "tr"}
    pipeline, stats = discover(make_pipeline, "commoncrawl", {"source": "index", **params})
    assert list(by_uri(pipeline)) == ["https://a.ok.tr/"]  # found although the first pattern failed
    assert asked == ["*.down.tr", "*.ok.tr", "*.x.tr", "*.y.tr"]  # two failures in a row: the rest is not asked
    assert stats["errors"] == [
        "under_test: *.down.tr: number of index pages: HTTP 504",
        "under_test: *.x.tr: number of index pages: HTTP 504",
        "under_test: *.y.tr: number of index pages: HTTP 504",
        "under_test: not queried after two failures in a row: *.z.tr",
    ]


@pytest.mark.parametrize(
    ("failing", "errors"),
    [
        # Spread over 5 pages, they are read in the order 2, 1, 4, 0, 3.
        ({"1"}, []),  # one page not read: a warning, the discovery is done
        ({"2", "4", "3"}, ["under_test: *.x.tr: 3 of 5 index pages not read (HTTP 504)"]),  # more than half
    ],
)
def test_commoncrawl_skips_a_page_that_fails_twice(
    make_pipeline: Callable[..., Pipeline],
    web: MockWeb,
    caplog: pytest.LogCaptureFixture,
    failing: set[str],
    errors: list[str],
) -> None:
    cc_collection(web)
    asked: list[str] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("showNumPages") == "true":
            return cc_pages(5)
        page = request.url.params["page"]
        asked.append(page)
        return cc_gateway_timeout() if page in failing else httpx.Response(200, text=cc_lines(f"h{page}.x.tr", 3))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    with caplog.at_level(logging.INFO):
        pipeline, stats = discover(
            make_pipeline, "commoncrawl", {"source": "index", "patterns": ["*.x.tr"], "language": "tr"}
        )
    first = ["2", "1", "4", "0", "3"]
    assert asked == first + [page for page in first if page in failing]  # each failed page asked again once
    assert set(by_uri(pipeline)) == {f"https://h{page}.x.tr/" for page in set(first) - failing}
    assert stats["errors"] == errors
    for page in failing:  # each named in a warning, pages counted from 1
        assert f"under_test: *.x.tr: page {int(page) + 1} of 5: HTTP 504, asked again later" in caplog.text
    read = 5 - len(failing)
    assert f"*.x.tr: {read} of 5 index pages read, {3 * read} captures, {3 * read} kept" in caplog.text
    if not errors:
        assert "*.x.tr: 1 of 5 index pages not read (HTTP 504), skipped" in caplog.text


@pytest.mark.parametrize(
    "first_answer",
    [
        cc_gateway_timeout,
        # The index giving up after some 30 s
        lambda: httpx.Response(404, json={"message": "No Captures found for: x.tr"}),
        # The index server's own storage failing, as it answered late in 2026
        lambda: httpx.Response(
            400,
            text="Error: ('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))",
        ),
    ],
)
def test_commoncrawl_reads_a_page_that_fails_once_when_asked_again(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, first_answer: Callable[[], httpx.Response]
) -> None:
    cc_collection(web)
    asked: list[str] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("showNumPages") == "true":
            return cc_pages(3)
        page = request.url.params["page"]
        asked.append(page)
        if page == "1" and asked.count("1") == 1:
            return first_answer()
        return httpx.Response(200, text=cc_lines(f"h{page}.x.tr", 3))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    pipeline, stats = discover(
        make_pipeline, "commoncrawl", {"source": "index", "patterns": ["*.x.tr"], "language": "tr"}
    )
    assert asked == ["1", "0", "2", "1"]
    assert set(by_uri(pipeline)) == {f"https://h{page}.x.tr/" for page in "012"}
    assert not stats["errors"]


def test_commoncrawl_a_pattern_whose_pages_keep_failing_does_not_stop_the_next(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    cc_collection(web)
    asked: list[tuple[str, str]] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("showNumPages") == "true":
            return cc_pages(4)
        asked.append((params["url"], params["page"]))
        if params["url"] == "*.a.tr":
            if params["page"] == "2":
                raise httpx.ReadTimeout("no answer", request=request)
            return cc_gateway_timeout()
        return httpx.Response(200, text=cc_lines(f"h{params['page']}.b.tr", 3))

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    with caplog.at_level(logging.WARNING):
        pipeline, stats = discover(
            make_pipeline, "commoncrawl", {"source": "index", "patterns": ["*.a.tr", "*.b.tr"], "language": "tr"}
        )
    # *.a.tr: three pages failed in a row, its reading stops; *.b.tr is read all the same.
    assert asked[:3] == [("*.a.tr", "2"), ("*.a.tr", "1"), ("*.a.tr", "3")]
    assert [page for pattern, page in asked if pattern == "*.b.tr"] == ["2", "1", "3", "0"]
    assert "*.a.tr: page 3 of 4: no answer in 60 s" in caplog.text
    assert stats["errors"] == ["under_test: *.a.tr: 4 of 4 index pages not read (HTTP 504)"]
    assert set(by_uri(pipeline)) == {f"https://h{page}.b.tr/" for page in "0123"}


def test_commoncrawl_two_patterns_down_in_a_row_end_the_discovery(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    cc_collection(web)
    asked: list[str] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("showNumPages") == "true":
            asked.append(params["url"])
            return cc_pages(4)
        return cc_gateway_timeout()

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    params = {"patterns": ["*.a.tr", "*.b.tr", "*.c.tr"], "language": "tr"}
    pipeline, stats = discover(make_pipeline, "commoncrawl", {"source": "index", **params})
    assert asked == ["*.a.tr", "*.b.tr"]
    assert stats["errors"] == [
        "under_test: *.a.tr: 4 of 4 index pages not read (HTTP 504)",
        "under_test: *.b.tr: 4 of 4 index pages not read (HTTP 504)",
        "under_test: not queried after two failures in a row: *.c.tr",
    ]
    assert not by_uri(pipeline)


@pytest.mark.parametrize("answer", [cc_pages(0), httpx.Response(404, json={"message": "No Captures found for: x.tr"})])
def test_commoncrawl_a_pattern_without_captures_is_no_error(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, answer: httpx.Response
) -> None:
    cc_collection(web)
    asked: list[str] = []

    def cdx(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url.params))
        return answer

    web.add("index.commoncrawl.org", "/CC-MAIN-2026-40-index", cdx)
    pipeline, stats = discover(
        make_pipeline, "commoncrawl", {"source": "index", "patterns": ["*.x.tr"], "language": "tr"}
    )
    assert len(asked) == 1  # no page is asked
    assert not stats["errors"]
    assert not by_uri(pipeline)


def test_wikidata(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    queries: list[str] = []

    def sparql(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["query"])
        return httpx.Response(
            200,
            json={
                "results": {
                    "bindings": [
                        {
                            "item": {"value": "http://www.wikidata.org/entity/Q1"},
                            "itemLabel": {"value": "Bakanlık"},
                            "website": {"value": "https://www.bakanlik.example.tr/hakkimizda"},
                        },
                        {"item": {"value": "http://www.wikidata.org/entity/Q2"}, "website": {"value": "not a url"}},
                    ]
                }
            },
        )

    web.add("query.wikidata.org", "/sparql", sparql)
    pipeline, _ = discover(
        make_pipeline,
        "wikidata",
        {"instance_of": ["Q327333"], "country": "Q43", "label_languages": "tr,en"},
        ["discovery.discoverers.under_test.unit=site"],
    )
    assert "wd:Q327333" in queries[0]
    assert "wd:Q43" in queries[0]
    sources = by_uri(pipeline)
    assert list(sources) == ["https://www.bakanlik.example.tr/"]
    assert sources["https://www.bakanlik.example.tr/"].title == "Bakanlık"


def test_wikidata_rejects_injection(make_pipeline: Callable[..., Pipeline]) -> None:
    pipeline = make_pipeline(
        "default",
        [
            "discovery.discoverers.w.plugin=wikidata",
            'discovery.discoverers.w.params={"instance_of": ["Q1 } DROP"]}',
        ],
        seeds=False,
    )
    assert any("invalid QID" in problem for problem in pipeline.validate())


def test_ckan_pagination(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    packages = [
        {
            "name": f"ds-{i}",
            "title": f"Dataset {i}",
            "license_id": "cc-by",
            "num_resources": 2,
            "resources": [{"format": "CSV", "size": 1000}, {"format": "JSON", "size": 500}],
            "organization": {"title": "Belediye"},
            "metadata_modified": "2026-10-01T00:00:00",
        }
        for i in range(3)
    ]

    def search(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"])
        rows = int(request.url.params["rows"])
        return httpx.Response(
            200, json={"success": True, "result": {"count": 3, "results": packages[start : start + rows]}}
        )

    web.add("data.example.org", "/api/3/action/package_search", search)
    pipeline, _ = discover(make_pipeline, "ckan", {"base_url": "https://data.example.org", "rows": 2})
    sources = by_uri(pipeline)
    assert len(sources) == 3
    claims = sources["https://data.example.org/dataset/ds-0"].metadata["claims"]["under_test"]
    assert claims["formats"] == ["csv", "json"]
    assert claims["size_bytes"] == 1500
    assert claims["license_id"] == "cc-by"


def test_zenodo(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    page_one = {
        "hits": {
            "hits": [
                {
                    "id": 123,
                    "links": {"self_html": "https://zenodo.org/records/123"},
                    "metadata": {
                        "title": "Türkçe derlem",
                        "license": {"id": "cc-by-4.0"},
                        "languages": [{"id": "tur"}],
                        "resource_type": {"type": "dataset"},
                        "access_right": "open",
                    },
                    "files": [{"key": "corpus.jsonl.gz", "size": 10_000_000}],
                    "stats": {"unique_downloads": 50},
                }
            ]
        }
    }
    pages = {"1": page_one, "2": {"hits": {"hits": []}}}
    seen: list[httpx.Request] = []

    def records(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=pages[request.url.params["page"]])

    web.add("zenodo.org", "/api/records", records)
    pipeline, _ = discover(make_pipeline, "zenodo", {"query": "language:tur", "size": 100})
    assert seen[0].url.params["size"] == "25"  # the anonymous maximum
    assert "authorization" not in seen[0].headers
    assert "Bot" not in seen[0].headers["user-agent"]  # an API client, not a crawler
    source = by_uri(pipeline)["https://zenodo.org/records/123"]
    assert source.kind == "dataset"
    claims = source.metadata["claims"]["under_test"]
    assert claims["size_bytes"] == 10_000_000
    assert claims["formats"] == ["gz"]


def test_zenodo_token_and_api_errors(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = {"status": 400, "message": "A validation error occurred.", "errors": [{"field": "q", "messages": ["bad"]}]}
    seen: list[httpx.Request] = []

    def records(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(400, json=error)

    web.add("zenodo.org", "/api/records", records)
    monkeypatch.setenv("ZENODO_TOKEN", "secret-token")
    _, stats = discover(make_pipeline, "zenodo", {"query": "language:tur", "size": 100})
    assert seen[0].headers["authorization"] == "Bearer secret-token"
    assert seen[0].url.params["size"] == "100"
    assert "HTTP 400 (A validation error occurred.: ['bad'])" in stats["errors"][0]
    assert "secret-token" not in stats["errors"][0]


def test_huggingface_link_pagination(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    def datasets(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("cursor") == "2":
            return httpx.Response(200, json=[{"id": "org/second", "tags": ["language:tr", "license:mit"]}])
        return httpx.Response(
            200,
            json=[
                {
                    "id": "org/first",
                    "tags": ["language:tr", "license:cc-by-4.0", "size_categories:10K<n<100K"],
                    "downloads": 1000,
                    "gated": False,
                },
                {"id": "org/private", "private": True},
            ],
            headers={"link": '<https://huggingface.co/api/datasets?cursor=2>; rel="next"'},
        )

    web.add("huggingface.co", "/api/datasets", datasets)
    pipeline, _ = discover(make_pipeline, "huggingface", {"filters": ["language:tr"]})
    sources = by_uri(pipeline)
    assert set(sources) == {"https://huggingface.co/datasets/org/first", "https://huggingface.co/datasets/org/second"}
    claims = sources["https://huggingface.co/datasets/org/first"].metadata["claims"]["under_test"]
    assert claims["license"] == "cc-by-4.0"
    assert claims["languages"] == ["tr"]


def test_huggingface_cards_written_by_hand(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    # A card is YAML written by people. "1000+" rows once ended the whole listing at that
    # dataset: the datasets after it were never discovered.
    plus = {"splits": [{"name": "train", "num_bytes": "2,500", "num_examples": "1000+"}, {"num_examples": 20}]}
    items = [
        {"id": "org/plus", "tags": ["language:tr"], "cardData": {"dataset_info": plus}},
        {"id": "org/odd", "tags": "language:tr", "downloads": "many", "cardData": {"pretty_name": ["a", "list"]}},
        {"id": "org/text-card", "tags": ["language:tr"], "cardData": "not a mapping"},
        {"id": "org/number-tags", "tags": 5},
        {"id": "org/after", "tags": ["language:tr", "license:mit"]},
    ]
    web.add("huggingface.co", "/api/datasets", json_response(items))
    pipeline, stats = discover(make_pipeline, "huggingface", {"filters": ["language:tr"]})
    assert stats["errors"] == []
    sources = by_uri(pipeline)
    names = ("plus", "odd", "text-card", "number-tags", "after")
    assert set(sources) == {f"https://huggingface.co/datasets/org/{name}" for name in names}
    claims = sources["https://huggingface.co/datasets/org/plus"].metadata["claims"]["under_test"]
    assert claims["records"] == 1020
    assert claims["size_bytes"] == 2500
    assert claims["config_sizes"] == {"default": [2500, 1020]}
    assert sources["https://huggingface.co/datasets/org/odd"].metadata["claims"]["under_test"]["languages"] == ["tr"]
    assert sources["https://huggingface.co/datasets/org/after"].metadata["claims"]["under_test"]["license"] == "mit"


def test_dataset_cards_in_odd_shapes_are_read_as_far_as_they_go() -> None:
    card = {
        "dataset_info": [
            {"config_name": "tr", "splits": [{"num_bytes": "2,500", "num_examples": "1000+"}, {"num_examples": 20}]},
            {"config_name": "en", "splits": 5, "dataset_size": float("inf")},
            {"config_name": "de", "splits": {"num_examples": 7}, "dataset_size": "3,000 bytes"},
            "junk",
        ]
    }
    assert card_sizes(card, 10) == {"tr": [2500, 1020], "en": [0, 0], "de": [3000, 7]}
    assert item_claims({"id": "a/b", "tags": "language:tr", "cardData": "not a mapping"})["languages"] == ["tr"]
    assert item_claims({"id": "a/b", "cardData": ["a", "list"]})["config_sizes"] is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1000, 1000),
        (1000.9, 1000),
        (1.0e6, 1_000_000),
        ("1000", 1000),
        ("1000+", 1000),
        ("1,000,000+", 1_000_000),
        ("1,234,567", 1_234_567),
        (" 42 rows\n", 42),
        ("0", 0),
        # Not a count: 0 rather than a guess (once "10K" was read as 10).
        ("10K", 0),
        ("1.5M", 0),
        ("1e6", 0),
        ("12.000", 0),
        ("1 000", 0),
        ("1,00", 0),
        ("50%", 0),
        ("1000-2000", 0),
        ("2020-01-01", 0),
        ("~1000", 0),
        ("-5", 0),
        ("many", 0),
        (-5, 0),
        (float("inf"), 0),
        (float("nan"), 0),
        (True, 0),
        (None, 0),
        ([1, 2], 0),
        ({"n": 1}, 0),
        pytest.param(10**19, 0, id="huge-int"),
        pytest.param(1e300, 0, id="huge-float"),
        pytest.param("9" * 20, 0, id="20-digits"),
        pytest.param("9" * 5000, 0, id="5000-digits"),  # int() refuses that many: never asked
    ],
)
def test_counts_written_by_hand(value: Any, expected: int) -> None:
    assert as_count(value) == expected


def test_a_record_that_cannot_be_read_costs_only_that_record(
    make_pipeline: Callable[..., Pipeline],
    web: MockWeb,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = huggingface.item_claims

    def claims(item: dict[str, Any], max_configs: int = 500) -> dict[str, Any]:
        if item["id"] == "org/broken":
            raise ValueError("unreadable card")
        return original(item, max_configs)

    monkeypatch.setattr(huggingface, "item_claims", claims)
    items = [{"id": "org/broken", "tags": ["language:tr"]}, {"id": "org/fine", "tags": ["language:tr"]}]
    web.add("huggingface.co", "/api/datasets", json_response(items))
    with caplog.at_level(logging.WARNING):
        pipeline, stats = discover(make_pipeline, "huggingface", {"filters": ["language:tr"]})
    assert set(by_uri(pipeline)) == {"https://huggingface.co/datasets/org/fine"}
    assert stats["errors"] == []  # not a failed discovery: nothing to try again
    assert "skipped org/broken: ValueError: unreadable card" in caplog.text


def test_doaj(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    data = {
        "total": 1,
        "results": [
            {
                "id": "abc",
                "bibjson": {
                    "title": "Dergi",
                    "ref": {"journal": "https://dergi.example.tr/"},
                    "language": ["TR"],
                    "license": [{"type": "CC BY"}],
                    "publisher": {"name": "Üniversite", "country": "TR"},
                },
            }
        ],
    }
    web.add("doaj.org", "/api/search/journals/bibjson.language:TR", json_response(data))  # decoded path
    pipeline, _ = discover(make_pipeline, "doaj", {"query": "bibjson.language:TR"})
    source = by_uri(pipeline)["https://dergi.example.tr/"]
    assert source.metadata["claims"]["under_test"]["licenses"] == ["CC BY"]


def test_internet_archive(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    data = {
        "response": {
            "numFound": 1,
            "docs": [
                {
                    "identifier": "turkce-kitap",
                    "title": "Kitap",
                    "mediatype": "texts",
                    "language": "tur",
                    "licenseurl": "https://creativecommons.org/publicdomain/mark/1.0/",
                    "downloads": 10,
                }
            ],
        }
    }
    web.add("archive.org", "/advancedsearch.php", json_response(data))
    pipeline, _ = discover(make_pipeline, "internet_archive", {"query": "language:tur"})
    source = by_uri(pipeline)["https://archive.org/details/turkce-kitap"]
    assert source.kind == "document"


OAI_PAGE_1 = """<?xml version="1.0"?>
<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><ListRecords>
<record><header><identifier>oai:x:1</identifier><datestamp>2026-01-01</datestamp></header>
<metadata><oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
 xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Makale 1</dc:title>
<dc:identifier>https://repo.example.tr/1</dc:identifier><dc:language>tur</dc:language>
<dc:rights>CC BY 4.0</dc:rights></oai_dc:dc></metadata></record>
<record><header status="deleted"><identifier>oai:x:2</identifier></header></record>
<resumptionToken>token-2</resumptionToken></ListRecords></OAI-PMH>"""
OAI_PAGE_2 = """<?xml version="1.0"?>
<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><ListRecords>
<record><header><identifier>oai:x:3</identifier></header><metadata>
<dc xmlns="http://purl.org/dc/elements/1.1/"><identifier>https://repo.example.tr/3</identifier></dc>
</metadata></record><resumptionToken/></ListRecords></OAI-PMH>"""


def test_oai_pmh_records(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    def oai(request: httpx.Request) -> httpx.Response:
        page = OAI_PAGE_2 if request.url.params.get("resumptionToken") == "token-2" else OAI_PAGE_1
        return httpx.Response(200, text=page, headers={"content-type": "text/xml"})

    web.add("repo.example.tr", "/oai", oai)
    pipeline, _ = discover(make_pipeline, "oai_pmh", {"endpoints": ["https://repo.example.tr/oai"], "mode": "records"})
    sources = by_uri(pipeline)
    assert set(sources) == {"https://repo.example.tr/1", "https://repo.example.tr/3"}
    assert sources["https://repo.example.tr/1"].metadata["claims"]["under_test"]["rights"] == ["CC BY 4.0"]


def test_oai_pmh_identify(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    identify = (
        '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><Identify>'
        "<repositoryName>Açık Arşiv</repositoryName><baseURL>https://repo.example.tr/oai</baseURL>"
        "</Identify></OAI-PMH>"
    )
    web.add("repo.example.tr", "/oai", text(identify, "text/xml"))
    pipeline, _ = discover(make_pipeline, "oai_pmh", {"endpoints": ["https://repo.example.tr/oai"]})
    assert by_uri(pipeline)["https://repo.example.tr/oai"].title == "Açık Arşiv"


def test_oai_pmh_goes_on_when_an_endpoint_fails(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    identify = (
        '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><Identify>'
        "<repositoryName>Açık Arşiv</repositoryName></Identify></OAI-PMH>"
    )
    web.add("down.example.tr", "/oai", text("<html>maintenance</html>", "text/html"))  # not XML
    web.add("repo.example.tr", "/oai", text(identify, "text/xml"))
    endpoints = ["https://down.example.tr/oai", "https://repo.example.tr/oai"]
    pipeline, stats = discover(make_pipeline, "oai_pmh", {"endpoints": endpoints})
    assert list(by_uri(pipeline)) == ["https://repo.example.tr/oai"]
    assert len(stats["errors"]) == 1
    assert (
        stats["errors"][0] == "under_test: https://down.example.tr/oai: not an OAI-PMH response (root element 'html')"
    )


def test_searxng_needs_private_host_allowance(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    results = {"results": [{"url": "https://site.example.tr/page", "title": "Sonuç"}]}
    web.add(
        "127.0.0.1",
        "/search",
        lambda r: httpx.Response(200, json=results if r.url.params["pageno"] == "1" else {"results": []}),
    )
    params = {"base_url": "http://127.0.0.1:8888", "queries": ["açık veri"]}
    pipeline, stats = discover(make_pipeline, "searxng", params)
    assert stats["errors"]
    assert not by_uri(pipeline)
    pipeline, stats = discover(make_pipeline, "searxng", params, ["http.allow_private_hosts=[127.0.0.1]"])
    assert list(by_uri(pipeline)) == ["https://site.example.tr/"]


def test_json_api_next_field(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    pages = {
        "/items": {"data": [{"slug": "a", "name": "A", "meta": {"lic": "CC0"}}], "next": "https://api.example/items2"},
        "/items2": {"data": [{"slug": "b", "name": "B", "meta": {"lic": "MIT"}}], "next": None},
    }
    for path, body in pages.items():
        web.add("api.example", path, json_response(body))
    params = {
        "url": "https://api.example/items",
        "items_path": "data",
        "url_template": "https://sites.example/{slug}",
        "title_field": "name",
        "metadata_fields": {"license": "meta.lic"},
        "pagination": {"type": "next_field", "next_path": "next"},
    }
    pipeline, _ = discover(make_pipeline, "json_api", params)
    sources = by_uri(pipeline)
    assert set(sources) == {"https://sites.example/a", "https://sites.example/b"}
    assert sources["https://sites.example/b"].metadata["claims"]["under_test"]["license"] == "MIT"


def test_outlinks_follow_good_sources(make_pipeline: Callable[..., Pipeline]) -> None:
    pipeline = make_pipeline(
        "default", ["discovery.discoverers.links.plugin=outlinks", "discovery.discoverers.links.params={min_score: 50}"]
    )
    asyncio.run(pipeline.run())  # first run: seeds are verified and scored
    asyncio.run(pipeline.run(stages=["discover"], discoverers=["links"]))
    sources = by_uri(pipeline)
    assert "https://partner.example.net/" in sources
    assert not any("facebook.com" in uri for uri in sources)


@pytest.mark.parametrize("limit", [1])
def test_discovery_limit(make_pipeline: Callable[..., Pipeline], limit: int) -> None:
    pipeline = make_pipeline("default")
    asyncio.run(pipeline.run(stages=["discover"], limit=limit))
    assert pipeline.catalog.count_sources() == limit


def test_first_discoverers_do_not_use_up_the_budget(make_pipeline: Callable[..., Pipeline]) -> None:
    many = [f"https://a{i}.example.org/" for i in range(30)]
    others = [f"https://b{i}.example.org/" for i in range(30)]
    overrides = [
        "discovery.discoverers.seeds.enabled=false",
        "discovery.discoverers.first.plugin=seeds",
        f"discovery.discoverers.first.params={json.dumps({'urls': many})}",
        "discovery.discoverers.second.plugin=seeds",
        f"discovery.discoverers.second.params={json.dumps({'urls': others})}",
        "discovery.max_candidates=20",
        "discovery.concurrency=1",
    ]
    pipeline = make_pipeline("default", overrides, seeds=False)
    stats = asyncio.run(pipeline.run(stages=["discover"])).stats["discover"]

    by_discoverer = stats["by_discoverer"]
    # 20 × reserve_share 0.5 / 2 discoverers = 5 kept for the second one
    assert by_discoverer["first"]["new"] == 15
    assert by_discoverer["first"]["budget_reached"] == 1
    assert by_discoverer["second"]["new"] == 5
    assert pipeline.catalog.count_sources() == 20


def test_budget_without_reserve(make_pipeline: Callable[..., Pipeline]) -> None:
    urls = [f"https://a{i}.example.org/" for i in range(30)]
    overrides = [
        "discovery.discoverers.seeds.enabled=false",
        "discovery.discoverers.first.plugin=seeds",
        f"discovery.discoverers.first.params={json.dumps({'urls': urls})}",
        "discovery.discoverers.second.plugin=seeds",
        f"discovery.discoverers.second.params={json.dumps({'urls': ['https://b.example.org/']})}",
        "discovery.max_candidates=20",
        "discovery.concurrency=1",
        "discovery.reserve_share=0",
    ]
    pipeline = make_pipeline("default", overrides, seeds=False)
    stats = asyncio.run(pipeline.run(stages=["discover"])).stats["discover"]
    assert stats["by_discoverer"]["first"]["new"] == 20
    assert stats["by_discoverer"]["second"]["new"] == 0


def test_zenodo_skips_tiny_records(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    def record(record_id: int, title: str, sizes: list[int]) -> dict[str, Any]:
        return {
            "id": record_id,
            "links": {"self_html": f"https://zenodo.org/records/{record_id}"},
            "metadata": {"title": title, "resource_type": {"type": "dataset"}, "access_right": "open"},
            "files": [{"key": f"f{i}.csv", "size": size} for i, size in enumerate(sizes)],
        }

    hits = [
        record(1, "Z-Library resmî: tek gerçek alan adı", [39_889]),
        record(2, "Dershane fiyatları", [1_581, 3_444]),
        record(3, "Türkçe haber derlemi", [80_000, 900_000]),
    ]
    pages = {"1": {"hits": {"hits": hits}}, "2": {"hits": {"hits": []}}}
    web.add("zenodo.org", "/api/records", lambda request: httpx.Response(200, json=pages[request.url.params["page"]]))
    pipeline, stats = discover(make_pipeline, "zenodo", {"query": "language:tur", "min_size_bytes": 102_400})
    assert list(by_uri(pipeline)) == ["https://zenodo.org/records/3"]
    assert stats["by_discoverer"]["under_test"]["new"] == 1


def test_zenodo_rdm_format(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    hit = {
        "id": 77,
        "links": {"self_html": "https://zenodo.org/records/77"},
        "metadata": {
            "title": "Multilingual news article similarity dataset",
            "languages": [{"id": "eng"}, {"id": "spa"}, {"id": "tur"}],
            "rights": [{"id": "cc-by-4.0"}, {"id": "gpl-3.0-or-later"}],
            "resource_type": {"id": "publication-article"},
            "creators": [{"name": "A", "affiliations": [{"name": "Ordu University"}]}],
        },
        "access": {"record": "public", "files": "public", "status": "open"},
        "files": {"count": 2, "entries": {"data.csv": {"size": 13_000_000}, "codebook.pdf": {"size": 400_000}}},
        "pids": {"doi": {"identifier": "10.5281/zenodo.77"}},
        "stats": {"all_versions": {"unique_downloads": 900}},
    }
    pages = {"1": {"hits": {"hits": [hit]}}, "2": {"hits": {"hits": []}}}
    seen: list[httpx.Request] = []

    def records(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=pages[request.url.params["page"]])

    web.add("zenodo.org", "/api/records", records)
    pipeline, _ = discover(make_pipeline, "zenodo", {"query": "language:tur"})
    assert seen[0].headers["accept"] == "application/vnd.inveniordm.v1+json"
    source = by_uri(pipeline)["https://zenodo.org/records/77"]
    claims = source.metadata["claims"]["under_test"]
    assert claims["languages"] == ["eng", "spa", "tur"]  # the legacy format gives only "eng"
    assert claims["license"] == "cc-by-4.0"
    assert claims["licenses"] == ["cc-by-4.0", "gpl-3.0-or-later"]
    assert claims["size_bytes"] == 13_400_000
    assert claims["formats"] == ["csv", "pdf"]
    assert claims["doi"] == "10.5281/zenodo.77"
    assert claims["access_right"] == "open"
    assert claims["publisher"] == "Ordu University"
    assert source.kind == "document"
    assert source.priority_hint > 0
