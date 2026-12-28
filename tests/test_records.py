"""Records on data platforms are judged by their own content, not by the platform's pages."""

from __future__ import annotations

import asyncio
import html
import json
import re
import time
import tracemalloc
from collections.abc import Callable, Mapping
from typing import Any

import httpx
import pytest

from source_discovery.core.languages import config_languages, language_parts, sibling_languages
from source_discovery.core.models import Source
from source_discovery.core.text import HtmlDocument, strip_tags
from source_discovery.extract import pdf_supported
from source_discovery.pipeline import Pipeline
from source_discovery.plugins.probes.content import (
    _PRE,
    claimed_sizes,
    config_sizes,
    file_role,
    file_text,
    languages_by_config,
    row_text,
    viewer_props,
)
from source_discovery.verification.base import record_segments, select_sample_links
from tests import docfiles
from tests.conftest import EXAMPLE_PROFILE
from tests.docfiles import RangeServer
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


def test_licences_that_cover_a_compilation_and_not_its_texts(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    items = [
        {"id": f"org/{name}", "tags": ["language:tr", f"license:{licence}", "modality:text"]}
        for name, licence in (
            ("web-tr", "cc0-1.0"),
            ("derleme", "odc-by"),
            ("oscar-mini", "cc0-1.0"),
            ("kitaplar", "cc-by-4.0"),
        )
    ]
    web.add("huggingface.co", "/api/datasets", json_handler(items))
    platform_robots(web, "huggingface.co")
    cards = {
        # a web corpus whose card says what its CC0 covers
        "web-tr": "<h2>Licensing</h2><p>We do not own any of the text from which these data has been extracted. "
        "We license the actual packaging of these data under CC0.</p>",
        # a corpus under a database licence: the licence itself says it leaves the texts out
        "derleme": "<p>A corpus of Turkish texts.</p>",
        # a copy of a web corpus whose card leaves out what the original says
        "oscar-mini": "<p>A small sample for quick experiments.</p>",
        # the authors themselves license their texts
        "kitaplar": "<p>The authors retain copyright and license their texts under CC BY 4.0.</p>",
    }
    for name, card in cards.items():
        page = html_page(f"org/{name} · Datasets at Hugging Face", card + paragraphs(TEXT_EN, 4))
        web.add("huggingface.co", f"/datasets/org/{name}", text(page))

    pipeline = records_pipeline(make_pipeline, "hf_turkish")
    run(pipeline)

    def judged(name: str) -> tuple[Any, Any]:
        source = only_source(pipeline, f"https://huggingface.co/datasets/org/{name}")
        return pipeline.catalog.results(source.id)["license"], pipeline.store.latest(source.id)["license"]

    stated, evidence = judged("web-tr")
    assert stated.status.value == "warn", stated.message
    assert 'the source says "We do not own any of the text"' in stated.message
    phrases = [s["phrase"] for s in evidence.data["contents_not_covered"]]
    assert phrases == ["We do not own any of the text", "license the actual packaging"]
    assert evidence.data["contents_not_covered"][0]["artifact"]  # the quote can be checked against the page
    database, _ = judged("derleme")
    assert database.status.value == "warn", database.message
    assert database.details["contents_not_covered"]["licence_terms"] is True
    named, _ = judged("oscar-mini")  # The Turkish Commons knows web corpora by name too
    assert named.status.value == "warn", named.message
    assert named.details["exception"] == "web_crawl_corpus"
    licensed, evidence = judged("kitaplar")
    assert licensed.status.value == "pass", licensed.message
    assert "contents_not_covered" not in licensed.details
    assert evidence.data["contents_not_covered"] == []


def zenodo_record(record_id: int, files: list[tuple[str, int]]) -> dict[str, Any]:
    api = f"https://zenodo.org/api/records/{record_id}"
    return {
        "id": record_id,
        "links": {"self": api, "self_html": f"https://zenodo.org/records/{record_id}"},
        "metadata": {
            "title": "Türkçe haber derlemi",
            "license": {"id": "cc-by-4.0"},
            "language": "tur",
            "resource_type": {"type": "dataset"},
            "access_right": "open",
        },
        "files": [{"key": key, "size": size, "links": {"self": f"{api}/files/{key}/content"}} for key, size in files],
        "stats": {"unique_downloads": 100},
    }


def refuse_bots(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[[httpx.Request], httpx.Response]:
    """Like Zenodo: user agents containing 'Bot' are refused, on the pages and the API alike."""

    def respond(request: httpx.Request) -> httpx.Response:
        if "Bot" in request.headers.get("user-agent", ""):
            return httpx.Response(403, text="Forbidden", headers={"content-type": "text/html"})
        return handler(request)

    return respond


def zenodo_site(web: MockWeb, record: dict[str, Any], contents: Mapping[str, str | bytes]) -> None:
    record_id = record["id"]
    found = {"hits": {"hits": [record]}}
    empty: dict[str, Any] = {"hits": {"hits": []}}
    web.add(
        "zenodo.org",
        "/api/records",
        refuse_bots(lambda r: httpx.Response(200, json=found if r.url.params["page"] == "1" else empty)),
    )
    web.add("zenodo.org", f"/api/records/{record_id}", refuse_bots(json_handler(record)))
    robots_txt = "User-agent: *\nDisallow: /api\nAllow: /api/records/*/files\nCrawl-delay: 10\n"
    web.add(
        "zenodo.org",
        "/robots.txt",
        refuse_bots(lambda r: httpx.Response(200, text=robots_txt, headers={"content-type": "text/plain"})),
    )
    page = html_page("Türkçe haber derlemi | Zenodo", paragraphs(TEXT_EN, 3))
    web.add(
        "zenodo.org",
        f"/records/{record_id}",
        refuse_bots(lambda r: httpx.Response(200, text=page, headers={"content-type": "text/html"})),
    )
    for key, body in contents.items():
        if isinstance(body, bytes):  # binary files are served with range support, as Zenodo does
            web.add("zenodo.org", f"/api/records/{record_id}/files/{key}/content", refuse_bots(RangeServer(body)))
            continue
        web.add(
            "zenodo.org",
            f"/api/records/{record_id}/files/{key}/content",
            refuse_bots(
                lambda r, body=body: httpx.Response(
                    200, text=body, headers={"content-type": "application/octet-stream"}
                )
            ),
        )


def test_zenodo_record_is_judged_by_its_files(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    record = zenodo_record(42, [("haberler.jsonl", 900_000), ("README.md", 3_000), ("ekler.zip", 5_000_000)])
    rows = "\n".join(json.dumps({"id": i, "metin": TEXT_TR}, ensure_ascii=False) for i in range(40))
    zenodo_site(web, record, {"haberler.jsonl": rows, "README.md": "# Dataset\n\n" + TEXT_EN})

    pipeline = records_pipeline(make_pipeline, "zenodo_turkish")
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/42")
    results = pipeline.catalog.results(source.id)

    availability = results["availability"]
    assert availability.status.value == "pass", availability.message
    assert "platform API" in availability.message
    assert "HTTP 403" in availability.message
    assert "refused (HTTP 403)" in results["robots"].message
    language = results["language"]
    assert language.status.value == "pass", language.message
    assert language.details["basis"] == "content"
    assert results["volume"].details["value"] == 900_000  # the JSON Lines file, not the README or the archive
    assert results["quality"].status.value not in ("skipped", "unknown"), results["quality"].message
    content = pipeline.store.latest(source.id)["content"].data
    assert content["text_files"] == 1
    assert content["archive_bytes"] == 5_000_000
    assert [s["file"] for s in content["samples"]] == ["haberler.jsonl"]
    assert "/api/records/42/files/README.md/content" not in web.paths_requested("zenodo.org")


def test_record_added_by_hand_is_described_by_its_api(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    record = zenodo_record(44, [("haberler.jsonl", 900_000)])
    rows = "\n".join(json.dumps({"id": i, "metin": TEXT_TR}, ensure_ascii=False) for i in range(40))
    zenodo_site(web, record, {"haberler.jsonl": rows})
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish")
    ((source, _created),) = pipeline.add_sources(["https://zenodo.org/records/44"], kind="dataset")
    asyncio.run(pipeline.run(["verify"], source_refs=[source.id], reverify=True))
    declared = pipeline.store.latest(source.id, ["declared"])["declared"].data
    assert declared["claims_from"] == ["record_api"]
    assert declared["license_ids"] == ["CC-BY-4.0"]
    assert declared["languages"] == ["tr"]
    license_result = pipeline.catalog.results(source.id)["license"]
    assert license_result.details["license"] == "CC-BY-4.0", license_result.message
    assert web.paths_requested("zenodo.org").count("/api/records/44") == 1  # shared by the probes


def test_zenodo_record_without_text_files(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    record = zenodo_record(43, [("derlem.zip", 3_458_340_317), ("tablolar.xlsx", 80_000), ("README.md", 2_000)])
    zenodo_site(web, record, {})
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish")
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/43")
    volume = pipeline.catalog.results(source.id)["volume"]
    assert volume.details["value"] is None  # the archive's size is not taken for text
    assert "were not opened" in volume.message


def test_record_file_roles_and_text() -> None:
    assert file_role("README.md") == "meta"
    assert file_role("CITATION.cff") == "meta"
    assert file_role("data/corpus.jsonl") == "text"
    assert file_role("ekler.zip") == "archive"
    assert file_role("tez.pdf") == "document"
    assert file_role("veri.xlsx") == "table"
    assert file_role("train.parquet") == "table"
    assert file_role("01_1_010.wav") == "other"
    sentence = "Bu, yirmi karakterden uzun bir Türkçe cümledir."
    csv_body = f'id;metin;puan\n1;"{sentence}";4\n2;"{sentence} Bir daha.";5\n' * 5
    assert sentence in file_text("veri.csv", csv_body, max_chars=10_000)
    truncated = json.dumps([{"metin": sentence}, {"metin": sentence * 3}], ensure_ascii=False)[:-30]
    assert sentence in file_text("veri.json", truncated, max_chars=10_000, complete=False)
    tei = f"<TEI><text><p>{html.escape(sentence)} &amp; daha fazlası</p></text></TEI>"
    assert file_text("derlem.xml", tei, max_chars=10_000) == f"{sentence} & daha fazlası"


def test_markup_without_closing_brackets_is_read_in_linear_time() -> None:
    # Text with "<" and no ">" after it (malformed or hostile): the tag regexes tried again
    # at every "<", scanning to the end each time, and held the event loop for minutes.
    body = "a < b " * 100_000
    started = time.perf_counter()
    assert file_text("veri.xml", body, max_chars=50) == body.strip()[:50]
    assert _PRE.search("<pre" * 100_000) is None
    assert time.perf_counter() - started < 3
    for markup in ("<a>x</a> 1 < 2 <b>y", "<p>bir</p><", "<>", "x > y", "<!-- a < b -->metin"):
        assert strip_tags(markup) == re.sub(r"<[^>]+>", " ", markup)
    found = _PRE.search('<html><pre class="t">Merhaba &amp; dünya</pre></html>')
    assert found is not None
    assert found.group(1) == "Merhaba &amp; dünya"
    assert _PRE.search("<preview>yok</preview>") is None


def test_large_files_are_read_only_as_far_as_their_sample() -> None:
    # A body of up to 16 MB was converted whole for its first 40,000 characters (150 MB and
    # 2 s of the event loop), and a CSV of short cells took 20 s: its cells were added up
    # again for every row.
    sentence = "Türkiye'nin dağlık bölgelerinde yaşayan çiftçiler üzüm topluyor."
    rows = [{"id": i, "metin": sentence} for i in range(60_000)]
    bodies = {
        "derlem.txt": f"{sentence}\n" * 60_000,
        "derlem.xml": "".join(f"<s n='{i}'>{sentence}</s>\n" for i in range(60_000)),
        "veri.jsonl": "\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
        "veri.json": json.dumps(rows, ensure_ascii=False),
        "veri.csv": "id,metin\n" + "".join(f'{i},"{sentence}"\n' for i in range(60_000)),
        "kelimeler.csv": "kelime,sıklık\n" + "".join(f"ev,{i}\n" for i in range(60_000)),
        "sayfa.html": "<html><body>" + f"<p>{sentence}</p>" * 60_000 + "</body></html>",
    }
    for name, body in bodies.items():
        # Timed without tracemalloc, which makes allocations ten times slower: a CI runner with
        # coverage took over a second for what takes 30 ms.
        started = time.perf_counter()
        text = file_text(name, body, max_chars=40_000)
        elapsed = time.perf_counter() - started
        tracemalloc.start()
        try:
            file_text(name, body, max_chars=40_000)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert len(text) == 40_000, name
        assert elapsed < 1, (name, elapsed)
        assert peak < 5_000_000, (name, peak)
    # The items of a top-level JSON array are its rows, as the lines of JSON Lines (only
    # its first 50 were read).
    assert file_text("veri.json", bodies["veri.json"], max_chars=50_000).count(sentence) > 500


def test_multilingual_zenodo_record_with_a_turkish_part(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    record = zenodo_record(44, [("pairs.csv", 2_000_000)])
    languages = [{"id": "eng"}, {"id": "spa"}, {"id": "deu"}, {"id": "tur"}]
    hit = {**record, "metadata": {**record["metadata"], "languages": languages, "language": None}}
    rows = "id,text\n" + "".join(f'{i},"{TEXT_EN.strip()}"\n' for i in range(60))
    zenodo_site(web, record, {"pairs.csv": rows})
    found = {"hits": {"hits": [hit]}}
    web.add(
        "zenodo.org",
        "/api/records",
        refuse_bots(
            lambda r: httpx.Response(200, json=found if r.url.params["page"] == "1" else {"hits": {"hits": []}})
        ),
    )
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish")
    run(pipeline)
    language = pipeline.catalog.results(only_source(pipeline, "https://zenodo.org/records/44").id)["language"]
    # The profile judges declarations by majority (warn_share 0.3): one of four is too few.
    assert language.status.value == "fail", language.message
    assert (
        language.message == "sampled text in en, the rest unsampled: catalogue declares en, es, de, tr (1 of 4 wanted)"
    )


def test_bilingual_zenodo_record_sampled_in_the_other_language(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    record = zenodo_record(45, [("pairs.csv", 2_000_000)])
    hit = {**record, "metadata": {**record["metadata"], "languages": [{"id": "eng"}, {"id": "tur"}], "language": None}}
    rows = "id,text\n" + "".join(f'{i},"{TEXT_EN.strip()}"\n' for i in range(60))
    zenodo_site(web, record, {"pairs.csv": rows})
    found = {"hits": {"hits": [hit]}}
    web.add(
        "zenodo.org",
        "/api/records",
        refuse_bots(
            lambda r: httpx.Response(200, json=found if r.url.params["page"] == "1" else {"hits": {"hits": []}})
        ),
    )
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish")
    run(pipeline)
    language = pipeline.catalog.results(only_source(pipeline, "https://zenodo.org/records/45").id)["language"]
    assert language.status.value == "warn", language.message  # en + tr: half the declared languages
    assert "catalogue declares en, tr (1 of 2 wanted)" in language.message


def test_zenodo_record_with_small_text_files_and_large_archives(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    record = zenodo_record(46, [("ornek.txt", 120_000), ("tutanaklar.zip", 400_000_000)])
    zenodo_site(web, record, {"ornek.txt": TEXT_TR * 40})
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish")
    run(pipeline)
    volume = pipeline.catalog.results(only_source(pipeline, "https://zenodo.org/records/46").id)["volume"]
    assert volume.status.value != "fail", volume.message  # not "too small": the archive could not be opened
    assert volume.message == (
        "at least 120,000 text_bytes; 400,000,000 bytes in archives, documents and tables were not opened (zip)"
    )


def test_zenodo_record_of_audio_files_holds_no_text(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    record = zenodo_record(47, [(f"{i:02d}_1_010.wav", 300_000) for i in range(12)] + [("README.md", 2_000)])
    zenodo_site(web, record, {})
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish")
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/47")
    volume = pipeline.catalog.results(source.id)["volume"]
    assert volume.status.value == "fail"
    assert volume.message == "no text: none of the record's 13 files holds text (wav)"
    priority = pipeline.catalog.priority(source.id)
    assert priority is not None
    assert priority.excluded
    assert any("holds no text" in reason for reason in priority.reasons)


SMALL_RECORDS = ["discovery.discoverers.zenodo_turkish.params.min_size_bytes=0"]


def test_zenodo_record_with_a_zipped_corpus(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    members = {f"derlem/haber{i:03d}.txt": TEXT_TR * 40 for i in range(30)}
    members["derlem/ses.wav"] = "RIFF" * 100
    archive = docfiles.zipped(members)
    record = zenodo_record(48, [("derlem.zip", len(archive)), ("README.md", 2_000)])
    zenodo_site(web, record, {"derlem.zip": archive})
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish", SMALL_RECORDS)
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/48")
    results = pipeline.catalog.results(source.id)
    text_bytes = 30 * len((TEXT_TR * 40).encode())
    volume = results["volume"]
    assert volume.details["value"] == text_bytes  # the uncompressed size of the text members
    assert volume.details["contained_text_bytes"] == text_bytes
    assert "estimated" not in volume.details  # counted from the archive's directory
    assert f"({text_bytes:,} of them in archives and documents, counted)" in volume.message
    assert results["language"].status.value == "pass", results["language"].message
    content = pipeline.store.latest(source.id, ["content"])["content"]
    (opened,) = content.data["opened"]
    assert opened["kind"] == "zip"
    assert opened["members"] == 31
    assert opened["samples"] == ["derlem/haber000.txt", "derlem/haber001.txt"]
    assert opened["formats"] == {"wav": 1}


def test_zenodo_record_with_a_zip_of_recordings(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    archive = docfiles.zipped({f"kayit{i}.wav": b"RIFF" * 3000 for i in range(8)})
    record = zenodo_record(49, [("kayitlar.zip", len(archive))])
    zenodo_site(web, record, {"kayitlar.zip": archive})
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish", SMALL_RECORDS)
    run(pipeline)
    volume = pipeline.catalog.results(only_source(pipeline, "https://zenodo.org/records/49").id)["volume"]
    assert volume.status.value == "fail"
    assert volume.message == "no text: none of the record's 1 file holds text (wav)"


@pytest.mark.skipif(not pdf_supported(), reason="pypdf is not installed")
def test_zenodo_record_of_documents(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    line = "Bu tutanak, gorusmelerin tam metnidir ve kamuya aciktir."
    report = docfiles.pdf([f"{line}\n{line}"] * 3)
    scanned = docfiles.image_pdf(4)
    record = zenodo_record(50, [("tutanak.pdf", len(report))])
    zenodo_site(web, record, {"tutanak.pdf": report})
    scanned_record = zenodo_record(51, [("tarama.pdf", len(scanned))])
    zenodo_site(web, scanned_record, {"tarama.pdf": scanned})
    found = {"hits": {"hits": [record, scanned_record]}}
    web.add(
        "zenodo.org",
        "/api/records",
        refuse_bots(
            lambda r: httpx.Response(200, json=found if r.url.params["page"] == "1" else {"hits": {"hits": []}})
        ),
    )
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish", SMALL_RECORDS)
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/50")
    volume = pipeline.catalog.results(source.id)["volume"]
    assert volume.details["contained_text_bytes"] == len("\n\n".join([f"{line}\n{line}"] * 3).encode())
    content = pipeline.store.latest(source.id, ["content"])["content"]
    assert content.data["opened"][0]["pages"] == 3
    scanned_volume = pipeline.catalog.results(only_source(pipeline, "https://zenodo.org/records/51").id)["volume"]
    assert scanned_volume.status.value == "unknown"
    assert scanned_volume.message == (
        f"no text layer: {len(scanned):,} bytes of scanned documents "
        "(text needs OCR: turned off in verification.extraction.ocr)"
    )


@pytest.mark.skipif(not pdf_supported(), reason="pypdf is not installed")
def test_a_document_that_states_stricter_terms_than_its_record(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    # The record says CC BY 4.0; the copyright page of its PDF says CC BY-NC 4.0, as some journals' do.
    notice = "Telif Hakki ve Lisans: Bu makale CC BY-NC 4.0 lisansi altinda yayimlanmistir."
    report = docfiles.pdf([notice] + [TEXT_TR] * 2)
    record = zenodo_record(52, [("makale.pdf", len(report))])
    zenodo_site(web, record, {"makale.pdf": report})
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish", SMALL_RECORDS)
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/52")
    content = pipeline.store.latest(source.id, ["content"])["content"]
    assert [s["id"] for s in content.data["licence_statements"]] == ["CC-BY-NC-4.0"]
    assert content.data["licence_statements"][0]["file"] == "makale.pdf"
    licence = pipeline.catalog.results(source.id)["license"]
    assert licence.status.value == "warn", licence.message
    assert "the document itself states CC-BY-NC-4.0" in licence.message


def zenodo_search(web: MockWeb, hit: dict[str, Any]) -> None:
    found = {"hits": {"hits": [hit]}}
    web.add(
        "zenodo.org",
        "/api/records",
        refuse_bots(
            lambda r: httpx.Response(200, json=found if r.url.params["page"] == "1" else {"hits": {"hits": []}})
        ),
    )


def test_zenodo_record_split_into_files_per_language(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    turkish = "".join(f"{i}. {TEXT_TR.strip()}\n" for i in range(400)).encode()
    english = "".join(f"{i}. {TEXT_EN.strip()}\n" for i in range(400)).encode()
    files = [("corpus_en.txt", len(english) * 3), ("corpus_tr.txt", len(turkish)), ("corpus_de.txt", len(english))]
    record = zenodo_record(46, files)
    languages = [{"id": "eng"}, {"id": "tur"}, {"id": "deu"}]
    hit = {**record, "metadata": {**record["metadata"], "languages": languages, "language": None}}
    zenodo_site(web, record, {"corpus_en.txt": english, "corpus_tr.txt": turkish, "corpus_de.txt": english})
    zenodo_search(web, hit)
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish", SMALL_RECORDS)
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/46")
    content = pipeline.store.latest(source.id, ["content"])["content"].data
    assert content["languages_from"] == "file names"
    assert sorted(content["by_language"]) == ["de", "en", "tr"]
    assert content["samples"][0]["file"] == "corpus_tr.txt"  # the wanted language first
    results = pipeline.catalog.results(source.id)
    language = results["language"]
    assert language.status.value == "pass", language.message
    assert language.message.startswith("tr published as separate part(s) corpus_tr.txt:")
    share = len(turkish) / (len(turkish) + 4 * len(english))
    assert f"{share:.1%} of the record (3 languages)" in language.message
    volume = results["volume"]
    assert volume.details["languages"] == ["tr"]
    assert volume.details["value"] == content["by_language"]["tr"]["bytes"]


def test_dataset_without_viewer_is_sampled_from_its_files(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    repo = "org/noviewer"
    items = [
        {"id": repo, "tags": ["language:tr", "license:cc-by-4.0"], "mainSize": 400_000, "cardData": {"viewer": False}}
    ]
    web.add("huggingface.co", "/api/datasets", json_handler(items))
    platform_robots(web, "huggingface.co")
    web.add("huggingface.co", f"/datasets/{repo}", text(html_page(f"{repo} · Datasets", paragraphs(TEXT_EN, 4))))
    refusal = {"error": f"Not supported: dataset viewer is disabled in {repo} configuration."}
    web.add("datasets-server.huggingface.co", "/splits", lambda request: httpx.Response(501, json=refusal))
    rows = "".join(
        json.dumps({"id": i, "text": f"{i}. {TEXT_TR.strip()}"}, ensure_ascii=False) + "\n" for i in range(40)
    )
    shard = lambda name, size: {"type": "file", "path": name, "size": size}  # noqa: E731
    listing = [
        shard(".gitattributes", 2_400),
        shard("README.md", 3_000),
        shard("CONTRIBUTORS.md", 2_000),  # documentation, not data
        shard("dataset_infos.json", 1_500),
        {"type": "directory", "path": "data", "size": 0},
        shard("data/info.json", 300),  # metadata
        shard("data/examples.json", 9_000),  # data, but JSON Lines and Parquet come first
        shard("data/en/train.jsonl", 200_000),  # another language
        shard("data/train-00000-of-00002.jsonl", 200_000),
        shard("data/train-00001-of-00002.jsonl", 200_000),
    ]
    hf_tree_site(web, repo, {"": listing}, {"data/train-00000-of-00002.jsonl": rows.encode()})
    pipeline = records_pipeline(make_pipeline, "hf_turkish")
    run(pipeline)
    source = only_source(pipeline, f"https://huggingface.co/datasets/{repo}")
    content = pipeline.store.latest(source.id, ["content"])["content"].data
    splits, sampled = content["samples"]
    assert splits["error"] == f"HTTP 501: {refusal['error']}"  # why the viewer gave no rows
    assert sampled["file"] == "data/train-00000-of-00002.jsonl"  # data, not the card or metadata
    assert sampled["from"] == "repository files"
    results = pipeline.catalog.results(source.id)
    assert results["quality"].status.value != "skipped"  # judged on the rows of the file
    assert results["language"].status.value == "pass", results["language"].message


def test_gated_dataset_files_are_not_fetched(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    repo = "org/gated"
    items = [{"id": repo, "tags": ["language:tr", "license:cc-by-4.0"], "mainSize": 400_000}]
    web.add("huggingface.co", "/api/datasets", json_handler(items))
    platform_robots(web, "huggingface.co")
    web.add("huggingface.co", f"/datasets/{repo}", text(html_page(f"{repo} · Datasets", paragraphs(TEXT_EN, 4))))
    refusal = {"error": "The dataset does not exist, or is not accessible without authentication (private or gated)."}
    web.add("datasets-server.huggingface.co", "/splits", lambda request: httpx.Response(401, json=refusal))
    pipeline = records_pipeline(make_pipeline, "hf_turkish")
    run(pipeline)
    source = only_source(pipeline, f"https://huggingface.co/datasets/{repo}")
    content = pipeline.store.latest(source.id, ["content"])["content"].data
    assert [entry["status"] for entry in content["samples"]] == [401]
    assert not any("/resolve/" in path for path in web.paths_requested("huggingface.co"))  # no downloads


def test_refused_downloads_are_not_repeated(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    repo = "org/blocked"
    items = [{"id": repo, "tags": ["language:tr", "language:en", "license:cc-by-4.0"], "mainSize": 900_000}]
    web.add("huggingface.co", "/api/datasets", json_handler(items))
    platform_robots(web, "huggingface.co")
    web.add("huggingface.co", f"/datasets/{repo}", text(html_page(f"{repo} · Datasets", paragraphs(TEXT_EN, 4))))
    web.add("datasets-server.huggingface.co", "/splits", lambda r: httpx.Response(501, json={"error": "No config"}))
    folder = lambda name: {"type": "directory", "path": name, "size": 0}  # noqa: E731
    shard = lambda name, size: {"type": "file", "path": name, "size": size}  # noqa: E731
    shards = [shard(f"tr/part-{i}.jsonl.gz", 300_000) for i in range(3)]
    hf_tree_site(web, repo, {"": [folder("tr"), folder("en")], "tr": shards}, {})
    for i in range(3):  # the download host refuses us
        web.add("huggingface.co", f"/datasets/{repo}/resolve/main/tr/part-{i}.jsonl.gz", lambda r: httpx.Response(403))
    pipeline = records_pipeline(make_pipeline, "hf_turkish")
    run(pipeline)
    downloads = [p for p in web.paths_requested("huggingface.co") if "/resolve/" in p]
    assert len(downloads) == 1  # not every file of the folder, nor again from the repository listing


def test_dataset_configurations_from_the_viewer_api(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    repo = "org/multi"
    items = [{"id": repo, "tags": ["language:tr", "language:en", "license:cc-by-4.0"], "mainSize": 400_000}]
    web.add("huggingface.co", "/api/datasets", json_handler(items))
    platform_robots(web, "huggingface.co")
    # The page carries no viewer data (a changed layout): the configurations come from /splits.
    web.add("huggingface.co", f"/datasets/{repo}", text(html_page(f"{repo} · Datasets", paragraphs(TEXT_EN, 4))))
    splits = [
        {"dataset": repo, "config": "en", "split": "train"},
        {"dataset": repo, "config": "tr", "split": "validation"},
        {"dataset": repo, "config": "tr", "split": "train"},
    ]
    web.add("datasets-server.huggingface.co", "/splits", json_handler({"splits": splits}))
    asked: list[tuple[str | None, str | None]] = []

    def first_rows(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.params.get("config"), request.url.params.get("split")))
        rows = [{"row_idx": i, "row": {"text": f"{i}. {TEXT_TR.strip()}"}} for i in range(30)]
        return httpx.Response(200, json={"rows": rows})

    web.add("datasets-server.huggingface.co", "/first-rows", first_rows)
    pipeline = records_pipeline(make_pipeline, "hf_turkish")
    run(pipeline)
    source = only_source(pipeline, f"https://huggingface.co/datasets/{repo}")
    assert asked == [("tr", "train")]  # the wanted language, its train split
    assert pipeline.catalog.results(source.id)["quality"].status.value != "skipped"


def hf_tree_site(web: MockWeb, repo: str, tree: dict[str, list[dict[str, Any]]], files: Mapping[str, bytes]) -> None:
    for folder, entries in tree.items():
        web.add(
            "huggingface.co",
            f"/api/datasets/{repo}/tree/main" + (f"/{folder}" if folder else ""),
            json_handler(entries),
        )

    def resolve(body: bytes) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            if "range" not in request.headers:
                return httpx.Response(200, content=body)
            start, end = (int(x) for x in request.headers["range"].removeprefix("bytes=").split("-"))
            part = body[start : end + 1]
            headers = {"content-range": f"bytes {start}-{start + len(part) - 1}/{len(body)}"}
            return httpx.Response(206, content=part, headers=headers)

        return handler

    for path, body in files.items():
        web.add("huggingface.co", f"/datasets/{repo}/resolve/main/{path}", resolve(body))


def test_dataset_split_into_language_folders(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    repo = "org/wiki-multi"
    items = [
        {"id": repo, "tags": ["language:tr", "language:en", "language:de", "license:cc-by-4.0"], "mainSize": 900_000}
    ]
    web.add("huggingface.co", "/api/datasets", json_handler(items))
    platform_robots(web, "huggingface.co")
    web.add("huggingface.co", f"/datasets/{repo}", text(html_page(f"{repo} · Datasets", paragraphs(TEXT_EN, 4))))
    rows = "".join(
        json.dumps({"id": i, "text": f"{i}. {TEXT_TR.strip()}"}, ensure_ascii=False) + "\n" for i in range(50)
    )
    folder = lambda name: {"type": "directory", "path": name, "size": 0}  # noqa: E731
    shard = lambda name, size: {"type": "file", "path": name, "size": size}  # noqa: E731
    tree = {
        "": [folder("data"), shard("README.md", 2_000), shard("wiki_multi.py", 4_000)],
        "data": [folder("data/en"), folder("data/de"), folder("data/tr")],
        "data/tr": [
            shard("data/tr/tr-00000-of-00002.jsonl", 150_000),
            shard("data/tr/tr-00001-of-00002.jsonl", 90_000),
        ],
    }
    hf_tree_site(web, repo, tree, {"data/tr/tr-00000-of-00002.jsonl": rows.encode()})
    pipeline = records_pipeline(make_pipeline, "hf_turkish")
    run(pipeline)
    source = only_source(pipeline, f"https://huggingface.co/datasets/{repo}")
    content = pipeline.store.latest(source.id, ["content"])["content"].data
    assert content["languages_from"] == "repository folders"
    assert content["by_language"]["tr"]["bytes"] == 240_000
    assert content["by_language"]["tr"]["separate"] == ["data/tr"]
    assert content["samples"][-1]["file"] == "data/tr/tr-00000-of-00002.jsonl"
    results = pipeline.catalog.results(source.id)
    language = results["language"]
    assert language.status.value == "pass", language.message
    assert language.message == "tr published as separate part(s) data/tr: 240,000 bytes (3 languages)"
    assert results["volume"].details["value"] == 240_000  # the Turkish folder, not the repository
    assert results["quality"].status.value != "skipped"  # judged on the Turkish rows


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["tr", "en"], [["tr"], ["en"]]),
        (["data/tr/", "data/en/", "data/images/"], [["tr"], ["en"], []]),
        (["dbnary_tr.ttl.bz2", "dbnary_en.ttl.bz2", "README.md"], [["tr"], ["en"], []]),
        (["wikipedia.tr.jsonl", "wikipedia.az.jsonl"], [["tr"], ["az"]]),
        (["c4-tr.tfrecord-00000-of-01024.json.gz"], [["tr"]]),
        (["pairs.en-tr.tsv", "pairs.de-tr.tsv"], [["en", "tr"], ["de", "tr"]]),
        (["TurkCanon_poems.zip", "TurkCanon_novels.zip"], [[], []]),
        (["post-sitemap.xml", "page-sitemap.xml"], [[], []]),
        (["sitemap-tr.xml", "sitemap-en.xml"], [["tr"], ["en"]]),
    ],
)
def test_languages_of_file_names(names: list[str], expected: list[list[str]]) -> None:
    found = sibling_languages(names)
    assert [found[name] for name in names] == expected


def test_language_parts() -> None:
    parts = language_parts([("corpus_tr.txt", 100), ("corpus_en.txt", 300), ("README.md", 5)])
    assert parts == {
        "tr": {"bytes": 100, "files": 1, "separate": ["corpus_tr.txt"]},
        "en": {"bytes": 300, "files": 1, "separate": ["corpus_en.txt"]},
    }
    assert language_parts([("all.zip", 1000), ("tr.txt", 10), ("en.txt", 10)]) == {}  # most bytes unnamed
    assert language_parts([("x.en-tr.tsv", 100), ("x.de-tr.tsv", 100)])["tr"] == {
        "bytes": 100,
        "files": 2,
        "separate": [],  # parallel files are not Turkish alone
    }
    folders = language_parts([("tr/", 0), ("en/", 0), ("README.md", 9)], by_count=True)
    assert sorted(folders) == ["en", "tr"]


def test_zenodo_archive_with_a_folder_per_language(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    members: dict[str, str] = {}
    for code, body in (("EN", TEXT_EN), ("HI", TEXT_EN), ("TR", TEXT_TR)):
        for topic in ("billing", "banking", "travel"):
            members[f"Dialogs/transcripts/{code}/{code}_{topic}.json"] = json.dumps(
                {"turns": [f"{i}. {body.strip()}" for i in range(30)]}, ensure_ascii=False
            )
    members["Dialogs/README.md"] = "Dialogs in three languages."
    archive = docfiles.zipped(members)
    record = zenodo_record(52, [("Dialogs.zip", len(archive))])
    languages = [{"id": "eng"}, {"id": "hin"}, {"id": "tur"}]
    hit = {**record, "metadata": {**record["metadata"], "languages": languages, "language": None}}
    zenodo_site(web, record, {"Dialogs.zip": archive})
    zenodo_search(web, hit)
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish", SMALL_RECORDS)
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/52")
    content = pipeline.store.latest(source.id, ["content"])["content"].data
    assert content["languages_from"] == "archive folders"
    assert sorted(content["by_language"]) == ["en", "hi", "tr"]
    (opened,) = content["opened"]
    assert all("/TR/" in name for name in opened["samples"])  # the Turkish folder is sampled
    language = pipeline.catalog.results(source.id)["language"]
    assert language.status.value == "pass", language.message
    assert language.message.startswith("tr published as separate part(s) Dialogs.zip:Dialogs/transcripts/TR/:")
