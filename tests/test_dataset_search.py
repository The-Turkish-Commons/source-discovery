"""The dataset search discoverer against a simulated Hugging Face Dataset Viewer."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from source_discovery.core.errors import PluginError
from source_discovery.pipeline import Pipeline
from source_discovery.plugins.discoverers.dataset_search import find_phrase, fold, phrase_pattern
from tests import conftest
from tests.mockweb import MockWeb
from tests.test_discoverers import by_uri, discover

VIEWER = "datasets-server.huggingface.co"
PHRASE = "Creative Commons Atıf 4.0 Uluslararası Lisansı"
FILLER = "Belediye kütüphanesi bu bahar çocuklar için yeni bir okuma salonu açtı. " * 3


def page(url: str, text: str, column: str = "url") -> dict[str, Any]:
    return {column: url, "text": f"{FILLER}{text} {FILLER}", "id": url}


#: What each simulated dataset holds, and what its search returns: every row that contains one
#: of the words searched for, those with the most words first (as the Dataset Viewer does).
CORPORA: dict[str, list[dict[str, Any]]] = {
    "web/fineweb": [
        page(
            "https://acik.example.tr/a/1", "Bu eser Creative Commons Atıf 4.0 Uluslararası Lisansı ile lisanslanmıştır."
        ),
        page("https://acik.example.tr/a/2", "İçerik CREATIVE COMMONS ATIF-4.0 ULUSLARARASI LİSANSI altındadır."),
        page("https://acik.example.tr/a/3", "Creative  Commons Atif 4.0 Uluslararasi Lisansi ile yayımlanır."),
        page("https://acik.example.tr/a/1#yorum", "Bu eser Creative Commons Atıf 4.0 Uluslararası Lisansı."),
        page("https://kelime.example.tr/x", "Creative bir ekip, Uluslararası bir yarışmada Atıf ödülü aldı: 4.0 puan."),
        page("https://www.tumblr.com/biri", "Creative Commons Atıf 4.0 Uluslararası Lisansı ile paylaşıyorum."),
    ],
    "web/hplt": [
        page("https://acik.example.tr/a/1", "Creative Commons Atıf 4.0 Uluslararası Lisansı.", column="u"),
        page(
            "https://ikinci.example.tr/haber", "Haberlerimiz Creative Commons Atıf 4.0 Uluslararası Lisansı ile.", "u"
        ),
    ],
}
FEATURES = {
    "web/fineweb": ["text", "id", "url"],
    "web/hplt": ["u", "text", "id"],
}


def words(text: str) -> set[str]:
    return set(fold(text).replace("-", " ").replace(".", " ").split())


def viewer(
    corpora: dict[str, list[dict[str, Any]]] | None = None,
    *,
    partial: bool = False,
    statuses: dict[str, int] | None = None,
    asked: list[httpx.Request] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    corpora = CORPORA if corpora is None else corpora

    def handler(request: httpx.Request) -> httpx.Response:
        if asked is not None:
            asked.append(request)
        params = request.url.params
        dataset = params["dataset"]
        if statuses and dataset in statuses:
            return httpx.Response(statuses[dataset], json={"error": f"simulated {statuses[dataset]}"})
        rows = corpora.get(dataset)
        if rows is None:
            return httpx.Response(404, json={"error": "The dataset does not exist on the Hub."})
        wanted = words(params["query"])
        scored = [(len(wanted & words(row.get("text") or row.get("body") or "")), i, row) for i, row in enumerate(rows)]
        matching = [(score, index, row) for score, index, row in scored if score]
        matching.sort(key=lambda item: (-item[0], item[1]))
        offset, length = int(params["offset"]), int(params["length"])
        chosen = matching[offset : offset + length]
        names = FEATURES.get(dataset) or sorted(rows[0]) if rows else []
        return httpx.Response(
            200,
            json={
                "features": [{"feature_idx": i, "name": n, "type": {"dtype": "string"}} for i, n in enumerate(names)],
                "rows": [{"row_idx": index, "row": row, "truncated_cells": []} for _, index, row in chosen],
                "num_rows_total": len(matching),
                "num_rows_per_page": length,
                "partial": partial,
            },
        )

    return handler


TARGETS = [{"dataset": "web/fineweb", "config": "tur_Latn"}, {"dataset": "web/hplt", "config": "tur_Latn"}]


def test_sites_of_the_pages_that_contain_a_phrase(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    asked: list[httpx.Request] = []
    web.add(VIEWER, "/search", viewer(partial=True, asked=asked))
    params = {"datasets": TARGETS, "queries": [PHRASE], "exclude_hosts": ["tumblr.com"]}
    pipeline, stats = discover(make_pipeline, "dataset_search", params)
    assert not stats["errors"]
    sources = by_uri(pipeline)
    # A page with only some of the words is not a match; a platform of many authors is not a site.
    assert list(sources) == ["https://acik.example.tr/", "https://ikinci.example.tr/"]
    claims = sources["https://acik.example.tr/"].metadata["claims"]["under_test"]
    assert claims["matching_pages"] == 3  # a page found again (another dataset, an anchor) counts once
    assert claims["matched_queries"] == [PHRASE]
    assert claims["found_in"] == ["web/fineweb tur_Latn/train", "web/hplt tur_Latn/train"]
    assert claims["example_pages"] == [f"https://acik.example.tr/a/{i}" for i in (1, 2, 3)]
    assert "Creative Commons Atıf 4.0 Uluslararası Lisansı ile lisanslanmıştır" in claims["excerpt"]
    assert claims["partial_search"] is True
    assert not {"license", "licenses", "languages", "rights"} & set(claims)  # what a copy says is no claim
    assert sources["https://acik.example.tr/"].priority_hint > sources["https://ikinci.example.tr/"].priority_hint
    provenance = pipeline.catalog.discoveries(sources["https://acik.example.tr/"].id)[0]
    assert provenance.query == PHRASE
    assert provenance.api_url.startswith(f"https://{VIEWER}/search?dataset=web%2Ffineweb")
    assert provenance.artifact  # the answer that named the site first is archived
    first = asked[0].url.params
    assert (first["config"], first["split"], first["offset"], first["length"]) == ("tur_Latn", "train", "0", "100")
    assert asked[0].extensions["timeout"]["read"] == 60  # a search in a large dataset is slow


def test_the_phrase_is_found_whatever_case_accents_and_punctuation() -> None:
    pattern = phrase_pattern("Creative Commons Atıf-AynıLisanslaPaylaş 4.0")
    assert pattern is not None
    assert find_phrase(pattern, "… CREATIVE COMMONS ATIF - AYNILISANSLAPAYLAŞ 4.0 lisansı …")
    assert find_phrase(pattern, "creativecommons atif aynilisanslapaylas 4.0")
    assert find_phrase(pattern, "Creative Commons Atıf 4.0") is None
    assert find_phrase(pattern, "creative commonsense atif-aynilisanslapaylas 4.0") is None
    cc = phrase_pattern("CC BY-SA 4.0")
    assert cc is not None
    assert find_phrase(cc, "Lisans: cc-by-sa-4.0.") == "Lisans: cc-by-sa-4.0."
    assert find_phrase(cc, "CC BY-SA 4.01") is None
    long = "x " * 400 + "İÇERİK Kamu Malıdır." + " y" * 400
    passage = find_phrase(phrase_pattern("içerik kamu malıdır") or cc, long)
    assert passage is not None
    assert passage.startswith("…")
    assert passage.endswith("…")
    assert "İÇERİK Kamu Malıdır." in passage
    assert phrase_pattern(" -- ") is None


def test_pages_are_read_while_the_search_still_finds_matches(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    rows = [page(f"https://s{i}.example.tr/", f"Lisans: {PHRASE}.") for i in range(150)]
    rows += [page(f"https://w{i}.example.tr/", "Creative ve Commons kelimeleri ayrı ayrı geçer.") for i in range(300)]
    asked: list[httpx.Request] = []
    web.add(VIEWER, "/search", viewer({"big/corpus": rows}, asked=asked))
    params = {"datasets": [{"dataset": "big/corpus"}], "queries": [PHRASE], "rows_per_query": 1000}
    pipeline, _ = discover(make_pipeline, "dataset_search", params)
    assert len(by_uri(pipeline)) == 150
    # Pages of 100 best-first rows: the third one holds no match, so the fourth is not asked for.
    assert [r.url.params["offset"] for r in asked] == ["0", "100", "200"]


def test_a_dataset_that_cannot_be_searched_is_skipped_and_the_others_still_are(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    asked: list[httpx.Request] = []
    statuses = {"gated/one": 401, "unindexed/one": 400, "busy/one": 500}
    web.add(VIEWER, "/search", viewer(statuses=statuses, asked=asked))
    params = {
        "datasets": [
            {"dataset": "missing/one"},
            {"dataset": "gated/one"},
            {"dataset": "unindexed/one"},
            {"dataset": "busy/one"},
            {"dataset": "web/hplt", "config": "tur_Latn"},
        ],
        "queries": [PHRASE, "Atıf 4.0 Uluslararası", "Creative Commons Atıf"],
        "retry_pause": 0,
    }
    with caplog.at_level(logging.WARNING):
        pipeline, stats = discover(make_pipeline, "dataset_search", params)
    assert set(by_uri(pipeline)) == {"https://acik.example.tr/", "https://ikinci.example.tr/"}
    # Missing, gated or without a search index: asked once, skipped, and not an error that would
    # make the discovery be done again.
    names = [r.url.params["dataset"] for r in asked]
    assert (names.count("missing/one"), names.count("gated/one"), names.count("unindexed/one")) == (1, 1, 1)
    assert "missing/one default/train cannot be searched" in caplog.text
    assert "unindexed/one default/train cannot be searched" in caplog.text
    # Failing: taken for down after two searches in a row, tried once more at the end, and as it
    # never answered while another dataset did, skipped as one that cannot be searched now.
    assert names.count("busy/one") == 4
    assert "busy/one default/train cannot be searched now, skipped: it never answered while others did" in caplog.text
    assert "HTTP 500 (simulated 500)" in caplog.text
    assert not stats["errors"]


def overloaded(times: int, status: int = 503, *, after: int = 0) -> Callable[[httpx.Request], httpx.Response]:
    """The simulated viewer, answering *status* to requests number *after* + 1 to *after* + *times*."""
    inner, calls = viewer(), [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if after < calls[0] <= after + times:
            return httpx.Response(status, json={"error": "The server is busy."})
        return inner(request)

    return handler


QUERIES = [PHRASE, "Atıf 4.0 Uluslararası", "Creative Commons Atıf"]


def test_searches_that_failed_are_tried_once_more(
    make_pipeline: Callable[..., Pipeline],
    web: MockWeb,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(conftest, "no_sleep", sleep)  # the clock of the pipelines made from now on
    web.add(VIEWER, "/search", overloaded(2))
    params = {"datasets": TARGETS[1:], "queries": QUERIES[:2]}
    with caplog.at_level(logging.WARNING):
        pipeline, stats = discover(make_pipeline, "dataset_search", params)
    assert "2 searches not done (web/hplt tur_Latn/train); tried once more in 60 s" in caplog.text
    assert 60 in waits  # by the run's clock, which a test's pipeline does not wait by
    assert set(by_uri(pipeline)) == {"https://acik.example.tr/", "https://ikinci.example.tr/"}
    assert not stats["errors"]


def test_a_dataset_that_stops_answering_has_the_discovery_done_again(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    web.add(VIEWER, "/search", overloaded(100, 500, after=1))
    params = {"datasets": TARGETS[1:], "queries": QUERIES, "retry_pause": 0}
    pipeline, stats = discover(make_pipeline, "dataset_search", params)
    assert set(by_uri(pipeline)) == {"https://acik.example.tr/", "https://ikinci.example.tr/"}  # found first
    # Short enough for a log line: what failed and why, not the address of the request.
    assert stats["errors"] == [
        "under_test: web/hplt tur_Latn/train: 2 of 3 searches not done after two tries "
        "(HTTP 500 (The server is busy.)): Atıf 4.0 Uluslararası, Creative Commons Atıf"
    ]


def test_a_search_that_failed_is_asked_again_and_not_answered_from_memory(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    inner, asked = viewer(), []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["query"])
        if len(asked) == 1:  # a page of the service's own, not an answer: kept by a cache, it would be again
            return httpx.Response(
                200, text="<html><body>Bir hata oluştu</body></html>", headers={"content-type": "text/html"}
            )
        return inner(request)

    web.add(VIEWER, "/search", handler)
    pipeline, stats = discover(make_pipeline, "dataset_search", {"datasets": TARGETS[1:], "queries": [PHRASE]})
    assert asked == [PHRASE, PHRASE]
    assert set(by_uri(pipeline)) == {"https://acik.example.tr/", "https://ikinci.example.tr/"}
    assert not stats["errors"]


def rate_limited(times: int, headers: dict[str, str] | None = None) -> Callable[[httpx.Request], httpx.Response]:
    """The simulated viewer, answering 429 to the first *times* requests."""
    inner, calls = viewer(), [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] <= times:
            return httpx.Response(429, json={"error": "Rate limit reached"}, headers=headers or {})
        return inner(request)

    return handler


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits of the pipelines made from now on (the run's clock; a test's does not wait)."""
    seen: list[float] = []

    async def sleep(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(conftest, "no_sleep", sleep)
    return seen


def test_when_the_viewer_says_to_slow_down_the_same_page_is_asked_again_later(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture, waits: list[float]
) -> None:
    # Refused once (a test's fetcher does not retry); the quota comes back in 240 s.
    web.add(VIEWER, "/search", rate_limited(1, {"RateLimit": '"api";r=0;t=240'}))
    with caplog.at_level(logging.WARNING):
        params = {"datasets": TARGETS, "queries": [PHRASE], "exclude_hosts": ["tumblr.com"]}
        pipeline, stats = discover(make_pipeline, "dataset_search", params)
    assert "the Dataset Viewer asks to slow down (HTTP 429 (Rate limit reached)); asked again in 240 s" in caplog.text
    assert [w for w in waits if w >= 60] == [240]  # waited once, as the answer said, then all went on
    # An answer that names a short wait is believed once; said again, the wait grows.
    waits.clear()
    web.add(VIEWER, "/search", rate_limited(2, {"Retry-After": "20"}))
    discover(make_pipeline, "dataset_search", {"datasets": TARGETS[1:], "queries": [PHRASE]})
    assert [w for w in waits if w >= 20] == [20, 40]
    assert set(by_uri(pipeline)) == {"https://acik.example.tr/", "https://ikinci.example.tr/"}
    assert "searches not done" not in caplog.text  # nothing failed: the search was asked again, not given up
    assert not stats["errors"]


def test_the_waits_for_the_rate_limit_grow_and_have_an_end(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, waits: list[float]
) -> None:
    web.add(VIEWER, "/search", rate_limited(1000))
    params = {"datasets": TARGETS[1:], "queries": [PHRASE], "rate_limit_pause": 100, "max_rate_limit_wait": 300}
    _, stats = discover(make_pipeline, "dataset_search", params)
    assert [w for w in waits if w >= 60] == [100, 200, 60]  # doubled, until a third (400 s) would be too many
    assert stats["errors"] == [  # then it counts as failed (the 60 s: the pause before the second try)
        "under_test: web/hplt tur_Latn/train: 1 of 1 searches not done after two tries "
        f"(HTTP 429 (Rate limit reached)): {PHRASE}"
    ]


def test_a_few_searches_that_keep_failing_are_named_and_skipped(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    heavy = ["Atıf 4.0 Uluslararası", "Creative Commons Atıf"]  # always too slow for the dataset
    inner, asked = viewer(), []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["query"])
        if request.url.params["query"] in heavy:
            return httpx.Response(500, json={"error": "The query took too long."})
        return inner(request)

    web.add(VIEWER, "/search", handler)
    queries = [*heavy, PHRASE, "Creative Commons", "Uluslararası Lisansı"]
    with caplog.at_level(logging.WARNING):
        pipeline, stats = discover(make_pipeline, "dataset_search", {"datasets": TARGETS[1:], "queries": queries})
    assert set(by_uri(pipeline)) == {"https://acik.example.tr/", "https://ikinci.example.tr/"}
    # Two failures in a row set the dataset aside; the second time, what was set aside is asked
    # first, so the two heavy queries do not have it taken for down again.
    assert asked == [*heavy, PHRASE, "Creative Commons", "Uluslararası Lisansı", *heavy]
    # At most half of its searches left: named, and not an error that would have every search
    # done again for them.
    assert "web/hplt tur_Latn/train: 2 of 5 searches not done after two tries, skipped (" in caplog.text
    assert "The query took too long.)): Atıf 4.0 Uluslararası, Creative Commons Atıf" in caplog.text
    assert not stats["errors"]


def test_how_far_the_searches_are_is_reported(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, caplog: pytest.LogCaptureFixture
) -> None:
    web.add(VIEWER, "/search", viewer())
    queries = [PHRASE, "Creative Commons", "Uluslararası Lisansı", "Atıf 4.0", "Commons Atıf"]
    with caplog.at_level(logging.INFO, logger="source_discovery.discovery.under_test"):
        discover(make_pipeline, "dataset_search", {"datasets": TARGETS, "queries": queries})
    progress = [r.getMessage() for r in caplog.records if "searches done" in r.getMessage()]
    assert len(progress) == 9  # each tenth of the 10 searches
    # The first search finds three pages of one site and one of a platform (nothing is excluded).
    assert progress[0] == "discoverer under_test: 1 of 10 searches done, 4 matching pages on 2 sites so far"
    assert progress[-1] == "discoverer under_test: 9 of 10 searches done, 5 matching pages on 3 sites so far"
    assert "web/fineweb tur_Latn/train: 30 rows read, 25 kept" in caplog.text  # a row with only some words
    assert "web/hplt tur_Latn/train: 10 rows read, 10 kept" in caplog.text


def test_when_no_dataset_answers_the_failures_are_errors(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    web.add(VIEWER, "/search", overloaded(100, 502))
    _, stats = discover(make_pipeline, "dataset_search", {"datasets": TARGETS, "queries": QUERIES, "retry_pause": 0})
    assert [error.split(" (")[0] for error in stats["errors"]] == [
        "under_test: web/fineweb tur_Latn/train: 3 of 3 searches not done after two tries",
        "under_test: web/hplt tur_Latn/train: 3 of 3 searches not done after two tries",
    ]


def test_a_refused_token_is_dropped_and_the_search_goes_on(
    make_pipeline: Callable[..., Pipeline],
    web: MockWeb,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    inner, sent = viewer(), []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append("authorization" in request.headers)
        if "authorization" in request.headers:  # a wrong token is refused, even for an open dataset
            return httpx.Response(401, json={"error": "Invalid credentials in Authorization header"})
        return inner(request)

    web.add(VIEWER, "/search", handler)
    monkeypatch.setenv("HF_TOKEN", "hf_mistyped")
    with caplog.at_level(logging.WARNING):
        params = {"datasets": TARGETS, "queries": [PHRASE], "exclude_hosts": ["tumblr.com"]}
        pipeline, stats = discover(make_pipeline, "dataset_search", params)
    assert (
        "the token in HF_TOKEN was refused (HTTP 401 (Invalid credentials in Authorization header)); "
        "searching without it: renew the token"
    ) in caplog.text
    assert sent[:2] == [True, False]
    assert not any(sent[2:])  # dropped for the rest of the run
    assert set(by_uri(pipeline)) == {"https://acik.example.tr/", "https://ikinci.example.tr/"}
    assert "cannot be searched" not in caplog.text
    assert not stats["errors"]


def test_a_dataset_the_token_does_not_open_is_skipped_and_the_token_kept(
    make_pipeline: Callable[..., Pipeline],
    web: MockWeb,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    asked: list[httpx.Request] = []
    web.add(VIEWER, "/search", viewer(statuses={"gated/one": 401}, asked=asked))
    monkeypatch.setenv("HF_TOKEN", "hf_secret")
    datasets = [{"dataset": "gated/one"}, TARGETS[1]]
    with caplog.at_level(logging.WARNING):
        pipeline, stats = discover(make_pipeline, "dataset_search", {"datasets": datasets, "queries": [PHRASE]})
    assert "gated/one default/train cannot be searched, skipped: HTTP 401 (simulated 401)" in caplog.text
    assert "was refused" not in caplog.text  # refused without it too: the dataset is closed, not the token wrong
    tokens = [(request.url.params["dataset"], request.headers.get("authorization")) for request in asked]
    assert tokens[:2] == [("gated/one", "Bearer hf_secret"), ("gated/one", None)]
    assert {token for dataset, token in tokens if dataset == "web/hplt"} == {"Bearer hf_secret"}
    assert by_uri(pipeline)
    assert not stats["errors"]


def test_a_token_is_sent_when_there_is_one(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[httpx.Request] = []
    web.add(VIEWER, "/search", viewer(asked=asked))
    monkeypatch.setenv("HF_TOKEN", "hf_secret")
    _, stats = discover(make_pipeline, "dataset_search", {"datasets": TARGETS[1:], "queries": [PHRASE]})
    assert asked[0].headers["authorization"] == "Bearer hf_secret"
    assert not stats["errors"]
    monkeypatch.delenv("HF_TOKEN")
    asked.clear()
    discover(make_pipeline, "dataset_search", {"datasets": TARGETS[1:], "queries": [PHRASE]})
    assert "authorization" not in asked[0].headers


def test_a_search_that_can_search_no_dataset_is_an_error(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    # Taken for done with nothing found, it would not be tried again: an error, so it is.
    web.add(VIEWER, "/search", viewer(statuses={"web/fineweb": 401, "web/hplt": 401}))
    _, stats = discover(make_pipeline, "dataset_search", {"datasets": TARGETS, "queries": QUERIES})
    assert stats["errors"] == ["under_test: no dataset can be searched: HTTP 401 (simulated 401)"]
    # For different reasons, each is named.
    web.add(VIEWER, "/search", viewer(statuses={"gated/two": 403}))
    params = {"datasets": [{"dataset": "gone/one"}, {"dataset": "gated/two"}], "queries": QUERIES}
    _, stats = discover(make_pipeline, "dataset_search", params)
    assert stats["errors"] == [
        "under_test: no dataset can be searched: gone/one default/train: HTTP 404 (The dataset does not exist on "
        "the Hub.); gated/two default/train: HTTP 403 (simulated 403)"
    ]


def test_columns_are_found_or_named(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    nested = [{"meta": {"warc": {"target": "https://ic.example.tr/s"}}, "body": f"{FILLER} {PHRASE}"}]
    no_address = [{"text": f"{FILLER} {PHRASE}", "id": "1"}]
    web.add(VIEWER, "/search", viewer({"nested/one": nested, "plain/one": no_address}))
    params = {
        "datasets": [
            {"dataset": "nested/one", "url_column": "meta.warc.target"},
            {"dataset": "plain/one"},
        ],
        "queries": [PHRASE],
    }
    pipeline, stats = discover(make_pipeline, "dataset_search", params)
    assert list(by_uri(pipeline)) == ["https://ic.example.tr/"]  # the text column was found by itself
    assert not stats["errors"]  # a dataset without addresses is skipped with a warning


def test_pages_themselves_can_be_emitted(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    web.add(VIEWER, "/search", viewer())
    params = {"datasets": TARGETS[:1], "queries": [PHRASE], "emit": "url", "exclude_hosts": ["tumblr.com"]}
    pipeline, _ = discover(make_pipeline, "dataset_search", params)
    sources = by_uri(pipeline)
    assert sorted(sources) == [f"https://acik.example.tr/a/{i}" for i in (1, 2, 3)]
    assert {s.kind for s in sources.values()} == {"document"}


def test_filters_select_rows_with_a_condition(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if "LIKE" not in request.url.params["where"]:
            return httpx.Response(400, json={"error": "Parameter 'where' is invalid"})
        rows = [{"row_idx": 0, "row": {"url": "https://bir.edu.tr/ders", "text": "Ders notları"}}]
        return httpx.Response(200, json={"features": [], "rows": rows, "num_rows_total": 1, "partial": False})

    web.add(VIEWER, "/filter", handler)
    params = {"datasets": [{"dataset": "web/fineweb"}], "filters": ["\"url\" LIKE '%.edu.tr/%'", "url ="]}
    pipeline, stats = discover(make_pipeline, "dataset_search", params)
    assert list(by_uri(pipeline)) == ["https://bir.edu.tr/"]  # a condition is exact: nothing to confirm
    assert not stats["errors"]  # a refused condition is skipped, the other is used
    assert [r.url.params["where"] for r in asked] == ["\"url\" LIKE '%.edu.tr/%'", "url ="]


def test_something_must_be_searched(make_pipeline: Callable[..., Pipeline]) -> None:
    with pytest.raises(PluginError, match="queries or filters"):
        discover(make_pipeline, "dataset_search", {"datasets": [{"dataset": "web/fineweb"}], "queries": [" "]})
