"""The dataset scan discoverer against a simulated Hugging Face Hub serving Parquet files."""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from source_discovery.pipeline import Pipeline
from source_discovery.plugins.discoverers import dataset_scan
from source_discovery.plugins.discoverers.dataset_scan import phrase_key, words_of
from tests.mockweb import MockWeb
from tests.test_discoverers import by_uri, discover

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

HUB = "huggingface.co"
CDN = "cdn.example.net"
PHRASE = "Creative Commons Atıf 4.0 Uluslararası Lisansı"
FILLER = "Belediye kütüphanesi bu bahar çocuklar için yeni bir okuma salonu açtı. " * 3


def parquet_file(rows: list[dict[str, Any]]) -> bytes:
    buffer = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), buffer, row_group_size=2)
    return buffer.getvalue()


def row(url: str, sentence: str, column: str = "url") -> dict[str, Any]:
    return {"id": url, column: url, "text": f"{FILLER}{sentence} {FILLER}"}


def hub(
    web: MockWeb,
    files: dict[str, bytes],
    *,
    dataset: str = "web/corpus",
    config: str = "default",
    split: str = "train",
    ranges: list[tuple[str, str]] | None = None,
    failing: set[str] | None = None,
) -> None:
    """The listing of *dataset*'s Parquet files, each address sent on to a CDN that serves ranges."""
    names = sorted(files)
    listing = [f"https://{HUB}/api/datasets/{dataset}/parquet/{config}/{split}/{name}" for name in names]
    web.add(HUB, f"/api/datasets/{dataset}/parquet/{config}/{split}", lambda request: httpx.Response(200, json=listing))
    for name in names:
        web.add(
            HUB,
            f"/api/datasets/{dataset}/parquet/{config}/{split}/{name}",
            lambda request, name=name: httpx.Response(302, headers={"location": f"https://{CDN}/blob/{name}?sig=1"}),
        )

    def blob(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        if failing and name in failing:
            return httpx.Response(500, text="broken")
        body = files[name]
        wanted = request.headers.get("range")
        if ranges is not None:
            ranges.append((name, wanted or ""))
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", wanted or "")
        if not match:
            return httpx.Response(200, content=body)
        start, end = int(match[1]), min(int(match[2]), len(body) - 1)
        return httpx.Response(
            206,
            content=body[start : end + 1],
            headers={"content-range": f"bytes {start}-{end}/{len(body)}", "content-type": "application/octet-stream"},
        )

    for name in names:
        web.add(CDN, f"/blob/{name}", blob)


def scan(make_pipeline: Callable[..., Pipeline], **params: Any) -> tuple[Pipeline, dict[str, Any]]:
    defaults: dict[str, Any] = {"datasets": [{"dataset": "web/corpus"}], "queries": [PHRASE]}
    return discover(make_pipeline, "dataset_scan", {**defaults, **params})


def test_phrase_key_and_words_of_match_whatever_case_accents_and_punctuation() -> None:
    key = phrase_key(PHRASE)
    assert key == " creative commons atif 4 0 uluslararasi lisansi "
    assert key in words_of("İçerik CREATIVE COMMONS ATIF-4.0 ULUSLARARASI LİSANSI altındadır.")
    assert key in words_of("Creative  Commons Atif 4.0 Uluslararasi Lisansi ile.")
    assert key not in words_of("Creative bir ekip, Uluslararası bir yarışmada Atıf ödülü aldı: 4.0 puan.")
    assert key not in words_of("XCreative Commons Atıf 4.0 Uluslararası Lisansı")  # a whole word only


def test_dataset_scan_finds_the_sites_of_matching_rows(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dataset_scan, "CHUNK_BYTES", 700)  # a file is read in several ranges
    ranges: list[tuple[str, str]] = []
    first = parquet_file(
        [
            row("https://acik.example.tr/a/1", f"Bu eser {PHRASE} ile lisanslanmıştır."),
            row("https://acik.example.tr/a/2", "İçerik CREATIVE COMMONS ATIF-4.0 ULUSLARARASI LİSANSI altındadır."),
            row("https://acik.example.tr/a/1#yorum", f"Yorum: {PHRASE}."),
            row("https://kelime.example.tr/x", "Creative bir ekip Uluslararası bir yarışmada Atıf ödülü aldı."),
            row("https://www.tumblr.com/biri", f"{PHRASE} ile paylaşıyorum."),
        ]
    )
    second = parquet_file([row("https://ikinci.example.tr/haber", f"Haberlerimiz {PHRASE} ile.")])
    hub(web, {"0000.parquet": first, "0001.parquet": second}, ranges=ranges)
    pipeline, stats = scan(make_pipeline, exclude_hosts=["tumblr.com"])
    assert not stats["errors"]
    sources = by_uri(pipeline)
    assert list(sources) == ["https://acik.example.tr/", "https://ikinci.example.tr/"]
    claims = sources["https://acik.example.tr/"].metadata["claims"]["under_test"]
    assert claims["matching_pages"] == 2  # a/1 and a/1#yorum are one page
    assert claims["matched_queries"] == [PHRASE]
    assert claims["found_in"] == ["web/corpus default/train"]
    assert PHRASE in claims["excerpt"]
    # Each file read by ranges, from the address the Hub sent to.
    assert len([r for r in ranges if r[0] == "0000.parquet"]) == -(-len(first) // 700)
    assert ranges[0] == ("0001.parquet", "bytes=0-699")  # spread: the middle file first


def test_dataset_scan_reads_files_spread_over_the_split_up_to_its_budget(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    files = {f"{i:04d}.parquet": parquet_file([row(f"https://s{i}.example.tr/p", PHRASE)]) for i in range(8)}
    hub(web, files)
    size = len(files["0000.parquet"])
    pipeline, stats = scan(make_pipeline, max_bytes=2 * size)
    assert not stats["errors"]
    assert set(by_uri(pipeline)) == {"https://s4.example.tr/", "https://s2.example.tr/"}


def test_dataset_scan_passes_over_a_file_too_large_and_one_that_fails(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    small = parquet_file([row("https://ok.example.tr/p", PHRASE)])
    large = parquet_file([row(f"https://big.example.tr/{i}", PHRASE * 20) for i in range(40)])
    broken = parquet_file([row("https://broken.example.tr/p", PHRASE)])
    hub(web, {"0000.parquet": small, "0001.parquet": large, "0002.parquet": broken}, failing={"0002.parquet"})
    with caplog.at_level(logging.INFO):
        pipeline, stats = scan(make_pipeline, max_file_bytes=len(small) + 10)
    assert set(by_uri(pipeline)) == {"https://ok.example.tr/"}
    assert not stats["errors"]  # one file read: the discovery is done
    assert "0001.parquet passed over" in caplog.text
    assert "0002.parquet not read: HTTP 500" in caplog.text
    assert "1 of 3 files read" in caplog.text
    assert "file 1 read (" in caplog.text  # a line for each file read


def test_dataset_scan_finds_the_columns_by_themselves(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    hub(web, {"0000.parquet": parquet_file([row("https://hplt.example.tr/p", PHRASE, column="u")])})
    pipeline, stats = scan(make_pipeline)
    assert not stats["errors"]
    assert list(by_uri(pipeline)) == ["https://hplt.example.tr/"]


@pytest.mark.parametrize(
    ("listing", "error"),
    [
        (httpx.Response(404, json={"error": "Repository not found"}), "files not listed: HTTP 404"),
        (httpx.Response(200, json=[]), "files not listed: no Parquet file listed"),
    ],
)
def test_dataset_scan_a_split_not_listed_is_an_error(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, listing: httpx.Response, error: str
) -> None:
    web.add(HUB, "/api/datasets/web/corpus/parquet/default/train", lambda request: listing)
    pipeline, stats = scan(make_pipeline)
    assert len(stats["errors"]) == 1
    assert error in stats["errors"][0]
    assert not by_uri(pipeline)


def test_dataset_scan_a_split_none_of_whose_files_is_read_is_an_error(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    hub(web, {"0000.parquet": parquet_file([row("https://x.example.tr/p", PHRASE)])}, failing={"0000.parquet"})
    _pipeline, stats = scan(make_pipeline)
    assert stats["errors"] == ["under_test: web/corpus default/train: none of its files could be read"]


def test_dataset_scan_refuses_phrases_without_words() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        dataset_scan.DatasetScanParams(datasets=[{"dataset": "a/b"}], queries=["--", " "])
