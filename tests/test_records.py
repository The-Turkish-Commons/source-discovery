"""Records on data platforms are judged by their own content, not by the platform's pages."""

from __future__ import annotations

import asyncio
import html
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from source_discovery.core.languages import config_languages
from source_discovery.core.models import Source
from source_discovery.core.text import HtmlDocument
from source_discovery.pipeline import Pipeline
from source_discovery.plugins.probes.content import (
    claimed_sizes,
    config_sizes,
    languages_by_config,
    row_text,
    viewer_props,
)
from source_discovery.verification.base import record_segments, select_sample_links
from tests.conftest import EXAMPLE_PROFILE
from tests.mockweb import TEXT_EN, TEXT_TR, MockWeb, html_page, paragraphs, text
from tests.test_pipeline import EXTERNAL_DISCOVERERS


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("https://huggingface.co/datasets/org/name", ["org", "name"]),
        ("https://archive.org/details/Kitap", ["kitap"]),
        ("https://example.org/page", ["page"]),
        ("https://example.org/", None),
        ("https://example.org", None),
        ("https://www.aa.com.tr/tr", None),  # a language version of the site
        ("https://example.org/en-us/", None),
        ("https://example.org/index.php", None),
        ("https://example.org/anasayfa", None),
        ("https://example.org/blog", ["blog"]),
    ],
)
def test_record_segments(uri: str, expected: list[str] | None) -> None:
    assert record_segments(uri) == expected


def test_record_sample_links_stay_within_the_record() -> None:
    links = [
        "/details/kitap/page/n5",
        "/download/kitap/kitap_djvu.txt",
        "/details/kitap-baska",
        "/details/other/thing/with/kitap-extra",
        "/about/the/archive/and/more",
    ]
    anchors = "".join(f'<p><a href="{href}">a long descriptive link text</a></p>' for href in links)
    document = HtmlDocument(
        f"<html><body><main>{anchors}</main></body></html>", base_url="https://archive.org/details/kitap"
    )
    inside = select_sample_links(document, 10, within=["kitap"])
    assert sorted(inside) == [
        "https://archive.org/details/kitap/page/n5",
        "https://archive.org/download/kitap/kitap_djvu.txt",
    ]
    assert len(select_sample_links(document, 10)) == 5


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("tr", ["tr"]),
        ("tur_Latn", ["tr"]),
        ("20231101.tr", ["tr"]),
        ("en-tr", ["en", "tr"]),
        ("Turkish", ["tr"]),
        ("arb_Arab", ["ar"]),
        ("default", []),
        ("en.noblocklist", []),
        ("sft", []),
        ("all_languages", []),
    ],
)
def test_config_languages(name: str, expected: list[str]) -> None:
    assert config_languages(name) == expected


def viewer_page(summaries: list[dict[str, Any]], *, props_first: bool = False, extra: str = "") -> str:
    props = html.escape(json.dumps({"data": {"splitSizeSummaries": summaries, "sampleData": {"split": "train"}}}))
    attrs = [f'data-props="{props}"', 'data-target="DatasetViewer"']
    if not props_first:
        attrs.reverse()
    viewer = f'<div class="SVELTE_HYDRATER contents" {" ".join(attrs)}></div>'
    return html_page("org/wiki · Datasets at Hugging Face", paragraphs(TEXT_EN, 3) + viewer + extra)


SUMMARIES = [
    {"config": "20231101.tr", "split": "train", "numRows": 100, "numBytesParquet": 2_000_000},
    {"config": "20231101.en", "split": "train", "numRows": 900, "numBytesParquet": 20_000_000},
    {"config": "20231101.de", "split": "train", "numRows": 300, "numBytesParquet": 5_000_000},
    {"config": "en-tr", "split": "train", "numRows": 10, "numBytesParquet": 200},
    {"config": "en-tr", "split": "test", "numRows": 2, "numBytesParquet": 40},
]


@pytest.mark.parametrize("props_first", [False, True])
def test_viewer_sizes_by_language(props_first: bool) -> None:
    sizes = config_sizes(viewer_props(viewer_page(SUMMARIES, props_first=props_first)))
    assert sizes["en-tr"] == {"rows": 12, "bytes": 240}
    by_language = languages_by_config(sizes)
    assert by_language["tr"]["bytes"] == 2_000_120  # half of the en-tr pair
    assert by_language["tr"]["separate"] == ["20231101.tr"]
    assert by_language["en"]["configs"] == ["20231101.en", "en-tr"]


def test_viewer_props_absent_or_broken() -> None:
    assert viewer_props(html_page("x", "<p>no viewer</p>")) == {}
    assert viewer_props('<div data-target="DatasetViewer" data-props="{not json"></div>') == {}


def test_claimed_sizes_and_row_text() -> None:
    assert claimed_sizes({"hf": {"config_sizes": {"tr": [10, 2]}}}) == {"tr": {"bytes": 10, "rows": 2}}
    assert claimed_sizes({"hf": {"license": "mit"}}) == {}
    rows = [
        {"row": {"id": "1", "url": "https://x.example/1", "text": TEXT_TR, "meta": {"title": "Başlık uzun bir metin"}}}
    ]
    sample = row_text(rows, 10_000)
    assert TEXT_TR.strip() in sample
    assert "Başlık" in sample
    assert "https://" not in sample


# -- end to end ---------------------------------------------------------------------


def records_pipeline(make_pipeline: Callable[..., Pipeline], only: str, extra: list[str] | None = None) -> Pipeline:
    overrides = [f"discovery.discoverers.{name}.enabled=false" for name in EXTERNAL_DISCOVERERS if name != only]
    overrides += ["discovery.discoverers.seeds.params.files=[]", *(extra or [])]
    return make_pipeline(str(EXAMPLE_PROFILE), overrides, seeds=False)


def run(pipeline: Pipeline) -> None:
    asyncio.run(pipeline.run(stages=["discover", "verify", "classify", "prioritize"]))


def only_source(pipeline: Pipeline, uri: str) -> Source:
    source = pipeline.catalog.get_source(uri)
    assert source is not None
    return source


def json_handler(data: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(200, json=data)


def platform_robots(web: MockWeb, host: str) -> None:
    web.add(
        host,
        "/robots.txt",
        text(f"User-agent: *\nDisallow: /control/\nSitemap: https://{host}/sitemap.xml\n", "text/plain"),
    )
    web.add(host, "/sitemap.xml", text('<?xml version="1.0"?><urlset/>', "application/xml"))


def test_archive_item_is_judged_by_its_text(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    doc = {
        "identifier": "turkce-kitap",
        "title": "Kitap",
        "mediatype": "texts",
        "language": "tur",
        "licenseurl": "https://creativecommons.org/publicdomain/mark/1.0/",
    }
    web.add("archive.org", "/advancedsearch.php", json_handler({"response": {"numFound": 1, "docs": [doc]}}))
    platform_robots(web, "archive.org")
    links = (
        '<p><a href="/details/other-item">Another uploaded item with a long title</a></p>'
        '<p><a href="/details/turkce-kitap/page/n5">Page five of this very book</a></p>'
    )
    page = html_page("Kitap : Free Download, Borrow, and Streaming : Internet Archive", paragraphs(TEXT_EN, 4) + links)
    web.add("archive.org", "/details/turkce-kitap", text(page))
    web.add("archive.org", "/details/turkce-kitap/page/n5", text(html_page("Page 5", paragraphs(TEXT_EN, 4))))
    files = {
        "result": [
            {"name": "turkce-kitap.pdf", "size": "5000000", "format": "Text PDF"},
            {"name": "turkce-kitap_djvu.txt", "size": "250000", "format": "DjVuTXT"},
        ]
    }
    web.add("archive.org", "/metadata/turkce-kitap/files", json_handler(files))
    web.add(
        "archive.org",
        "/stream/turkce-kitap/turkce-kitap_djvu.txt",
        text(f"<html><body><pre>{TEXT_TR * 30}</pre></body></html>"),
    )

    pipeline = records_pipeline(make_pipeline, "archive_turkish")
    run(pipeline)
    source = only_source(pipeline, "https://archive.org/details/turkce-kitap")
    results = pipeline.catalog.results(source.id)

    language = results["language"]
    assert language.status.value == "pass", language.message
    assert language.details["basis"] == "content"
    volume = results["volume"]
    assert volume.details["value"] == 250_000
    assert volume.details["scope"] == "record"
    assert results["quality"].status.value != "skipped"
    license_ = results["license"]
    assert license_.status.value == "warn"
    assert "uploader" in license_.message
    assert results["usage_rights"].status.value == "warn"

    paths = web.paths_requested("archive.org")
    assert "/sitemap.xml" not in paths  # the platform's size says nothing about the record
    assert "/details/other-item" not in paths
    assert "/about" not in paths
    content = pipeline.store.latest(source.id)["content"]
    assert content.data["text_bytes"] == 250_000
    assert content.data["samples"][0]["chars"] > 1000


def test_multilingual_dataset_with_a_turkish_part(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    items = [
        {
            "id": "org/wiki",
            "tags": [
                "language:tr",
                "language:en",
                "language:de",
                "language:fr",
                "license:cc-by-sa-3.0",
                "modality:text",
            ],
        },
        {"id": "org/speech", "tags": [f"language:{c}" for c in ("tr", "en", "de", "fr")] + ["modality:audio"]},
        {"id": "org/small", "tags": ["language:tr", "license:mit"]},
    ]
    web.add("huggingface.co", "/api/datasets", json_handler(items))
    platform_robots(web, "huggingface.co")
    other = '<p><a href="/datasets/other/thing">Some other trending dataset</a></p>'
    web.add("huggingface.co", "/datasets/org/wiki", text(viewer_page(SUMMARIES, extra=other)))

    def first_rows(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("dataset") == "org/wiki" and request.url.params.get("config") == "20231101.tr":
            return httpx.Response(200, json={"rows": [{"row": {"text": TEXT_TR * 3}} for _ in range(10)]})
        return httpx.Response(404, json={"error": "not found"})

    web.add("datasets-server.huggingface.co", "/first-rows", first_rows)

    pipeline = records_pipeline(make_pipeline, "hf_multilingual")
    run(pipeline)
    assert pipeline.catalog.get_source("https://huggingface.co/datasets/org/speech") is None  # audio
    assert pipeline.catalog.get_source("https://huggingface.co/datasets/org/small") is None  # one language
    source = only_source(pipeline, "https://huggingface.co/datasets/org/wiki")
    results = pipeline.catalog.results(source.id)

    language = results["language"]
    assert language.status.value == "pass", language.message
    assert language.details["basis"] == "sizes"
    assert language.details["parts"] == ["20231101.tr"]
    volume = results["volume"]
    assert volume.details["value"] == 2_000_120  # only the Turkish part counts
    assert volume.details["total"] == 27_000_240
    assert results["quality"].status.value != "skipped"  # the first rows were sampled
    content = pipeline.store.latest(source.id)["content"]
    assert content.data["sizes_from"] == "viewer"
    assert content.data["samples"][0]["config"] == "20231101.tr"
    paths = web.paths_requested("huggingface.co")
    assert "/sitemap.xml" not in paths
    assert "/datasets/other/thing" not in paths


def test_dataset_without_viewer_uses_card_sizes(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    card = {
        "dataset_info": {
            "config_name": "default",
            "splits": [{"name": "train", "num_bytes": 900_000, "num_examples": 3000}],
        }
    }
    items = [{"id": "org/small", "tags": ["language:tr", "license:cc-by-4.0", "modality:text"], "cardData": card}]
    web.add("huggingface.co", "/api/datasets", json_handler(items))
    platform_robots(web, "huggingface.co")
    web.add(
        "huggingface.co",
        "/datasets/org/small",
        text(html_page("org/small · Datasets at Hugging Face", paragraphs(TEXT_EN, 4))),
    )
    # datasets-server.huggingface.co is unreachable: no content sample

    pipeline = records_pipeline(make_pipeline, "hf_turkish")
    run(pipeline)
    source = only_source(pipeline, "https://huggingface.co/datasets/org/small")
    results = pipeline.catalog.results(source.id)
    assert source.metadata["claims"]["hf_turkish"]["config_sizes"] == {"default": [900_000, 3000]}
    language = results["language"]
    assert language.status.value == "pass", language.message
    assert language.details["basis"] == "catalogue"  # not the English page text
    assert results["volume"].details["value"] == 900_000
    quality = results["quality"]
    assert quality.status.value == "skipped"
    assert "no content sample" in quality.message
    content = pipeline.store.latest(source.id)["content"]
    assert content.data["sizes_from"] == "card"
    assert content.data["samples"][0].get("error")


def test_dataset_size_falls_back_to_the_repository(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    def datasets(request: httpx.Request) -> httpx.Response:
        assert "mainSize" in request.url.params.get_list("expand[]")
        assert "full" not in request.url.params
        return httpx.Response(
            200, json=[{"id": "org/raw", "tags": ["language:tr", "license:mit"], "mainSize": 25_000_000}]
        )

    web.add("huggingface.co", "/api/datasets", datasets)
    platform_robots(web, "huggingface.co")
    # the viewer lists a configuration but could not compute its size
    broken = viewer_page([]).replace("splitSizeSummaries", "unused")
    web.add("huggingface.co", "/datasets/org/raw", text(broken))

    pipeline = records_pipeline(make_pipeline, "hf_turkish")
    run(pipeline)
    source = only_source(pipeline, "https://huggingface.co/datasets/org/raw")
    assert source.metadata["claims"]["hf_turkish"]["repo_bytes"] == 25_000_000
    volume = pipeline.catalog.results(source.id)["volume"]
    assert volume.details["value"] == 25_000_000
    content = pipeline.store.latest(source.id)["content"]
    assert content.data["sizes_from"] == "repository"
    assert content.data["records"] is None
