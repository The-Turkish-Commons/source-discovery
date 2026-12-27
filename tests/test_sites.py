"""Behaviour found by running the engine against real Turkish websites."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from source_discovery.config.loader import load_profile
from source_discovery.config.schema import HttpConfig
from source_discovery.core.errors import PluginError
from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.langdetect import Detection, detect_language, prose_text
from source_discovery.core.models import CriterionResult, Source, Status, isoformat, utcnow
from source_discovery.core.text import HtmlDocument, strip_shared_lines
from source_discovery.extract import pdf_supported
from source_discovery.http.fetcher import Fetcher
from source_discovery.pipeline import Pipeline, accept_language
from source_discovery.plugins.probes.access import _PAYWALL
from source_discovery.plugins.probes.license import LicenseProbe
from source_discovery.plugins.probes.volume import _language_shares, parse_sitemap_languages
from source_discovery.verification.base import select_sample_links
from source_discovery.verification.engine import _made_unread
from tests import docfiles
from tests.conftest import EXAMPLE_PROFILE
from tests.docfiles import RangeServer
from tests.mockweb import TEXT_EN, TEXT_TR, MockWeb, html_page, no_sleep, paragraphs, public_resolver, text
from tests.test_pipeline import EXTERNAL_DISCOVERERS

KB = KnowledgeBase.builtin()


def site_pipeline(
    make_pipeline: Callable[..., Pipeline], *urls: str, extra: list[str] | None = None, **kwargs: Any
) -> Pipeline:
    overrides = [f"discovery.discoverers.{name}.enabled=false" for name in EXTERNAL_DISCOVERERS]
    overrides += [
        "discovery.discoverers.seeds.params.files=[]",
        f"discovery.discoverers.seeds.params.urls=[{', '.join(urls)}]",
        *(extra or []),
    ]
    return make_pipeline(str(EXAMPLE_PROFILE), overrides, seeds=False, **kwargs)


def results_for(pipeline: Pipeline, uri: str) -> dict[str, CriterionResult]:
    asyncio.run(pipeline.run(stages=["discover", "verify", "classify", "prioritize"]))
    source = pipeline.catalog.get_source(uri)
    assert source is not None
    return pipeline.catalog.results(source.id)


def source_of(pipeline: Pipeline, uri: str) -> Source:
    source = pipeline.catalog.get_source(uri)
    assert source is not None
    return source


def is_excluded(pipeline: Pipeline, source_id: str) -> bool:
    priority = pipeline.catalog.priority(source_id)
    assert priority is not None
    return priority.excluded


def robots(web: MockWeb, host: str, sitemap: str | None = None) -> None:
    lines = "User-agent: *\nAllow: /\n" + (f"Sitemap: https://{host}{sitemap}\n" if sitemap else "")
    web.add(host, "/robots.txt", text(lines, "text/plain"))


def urlset(paths: list[str], host: str, *, news: bool = False) -> str:
    ns = ' xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"' if news else ""
    item = "<news:news><news:title>Haber</news:title></news:news>" if news else ""
    entries = "".join(f"<url><loc>https://{host}{p}</loc>{item}</url>" for p in paths)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"{ns}>{entries}</urlset>'


# -- volume ------------------------------------------------------------------------------


def test_mediawiki_statistics_give_the_volume(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "viki.example.tr"
    robots(web, host)
    head = f'<link rel="EditURI" type="application/rsd+xml" href="//{host}/w/api.php?action=rsd">'
    body = paragraphs(TEXT_TR, 6) + '<p><a href="/wiki/Madde_bir">Birinci madde hakkında uzun bir yazı</a></p>'
    web.add(host, "/", text(html_page("Anasayfa", body, lang="tr", head=head)))
    web.add(host, "/wiki/Madde_bir", text(html_page("Madde", paragraphs(TEXT_TR, 8), lang="tr")))
    stats = {"query": {"statistics": {"pages": 2_000_000, "articles": 600_000, "edits": 1}}}
    random_pages = {"query": {"pages": {str(i): {"title": f"M{i}", "length": 1000 + 500 * i} for i in range(5)}}}

    def api(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=random_pages if request.url.params.get("generator") else stats)

    web.add(host, "/w/api.php", api)

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    volume = results_for(pipeline, f"https://{host}/")["volume"]

    assert volume.status.value == "pass", volume.message
    assert volume.details["platform"] == "mediawiki"
    assert volume.details["basis"] == "platform"
    data = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["volume"].data
    assert data["estimated_pages"] == 600_000
    assert data["platform"]["avg_bytes"] == 2000  # random articles, not the pages linked from the main page
    assert data["estimated_text_bytes"] == 600_000 * 2000
    api = [r for r in web.requests if r.url.path == "/w/api.php"]
    assert api
    assert api[0].url.params["meta"] == "siteinfo"
    assert "Bot" not in api[0].headers["user-agent"]  # an API request, not a crawl


def test_wordpress_counts_posts_and_pages(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "dernek.example.tr"
    robots(web, host)
    head = f'<link rel="https://api.w.org/" href="https://{host}/wp-json/">'
    web.add(host, "/", text(html_page("Dernek", paragraphs(TEXT_TR, 6), lang="tr", head=head)))
    web.add(host, "/wp-sitemap.xml", text(urlset(["/a", "/b"], host), "application/xml"))
    for kind, total in (("posts", "1200"), ("pages", "34")):
        web.add(host, f"/wp-json/wp/v2/{kind}", text("[]", "application/json", x_wp_total=total))

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    results = results_for(pipeline, f"https://{host}/")
    data = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["volume"].data

    assert data["platform"]["platform"] == "wordpress"
    assert data["platform"]["counts"] == {"posts": 1200, "pages": 34}
    assert data["estimated_pages"] == 1234  # more than the two URLs of its sitemap
    assert results["volume"].details["basis"] == "platform"


def test_news_sitemap_is_not_the_whole_site(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "haber.example.tr"
    robots(web, host, "/sitemap/haberler")
    web.add(host, "/", text(html_page("Haberler", paragraphs(TEXT_TR, 4), lang="tr")))
    web.add(host, "/sitemap/haberler", text(urlset([f"/haber/{i}" for i in range(60)], host, news=True), "text/xml"))

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    volume = results_for(pipeline, f"https://{host}/")["volume"]

    assert volume.status.value == "unknown", volume.message  # not "too small"
    assert volume.details["incomplete"] is True
    assert "sitemaps list only 60 pages" in volume.message


def test_a_page_served_as_a_sitemap_is_not_malformed_xml(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    # Resmî Gazete and Mevzuat answer /sitemap.xml with a page (status 200): "unparseable sitemap".
    host = "gazete.example.tr"
    sitemaps = "".join(f"Sitemap: https://{host}/{name}\n" for name in ("sitemap.xml", "sitemap-tr.xml"))
    web.add(host, "/robots.txt", text("User-agent: *\nAllow: /\n" + sitemaps, "text/plain"))
    page = html_page("Gazete", paragraphs(TEXT_TR, 4), lang="tr")
    web.add(host, "/", text(page))
    web.add(host, "/sitemap.xml", text("\ufeff<!-- önbellek -->\n" + page))
    web.add(host, "/sitemap-tr.xml", text(urlset(["/a", "/b"], host), "text/html"))  # a sitemap all the same

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    results_for(pipeline, f"https://{host}/")
    checked = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["volume"].data["sitemaps_checked"]
    errors = {entry["url"].rsplit("/", 1)[1]: entry.get("error") for entry in checked}
    assert errors == {"sitemap.xml": "not a sitemap: an HTML page", "sitemap-tr.xml": None}
    assert [entry.get("entries") for entry in checked] == [None, 2]


# -- language and sampling ------------------------------------------------------------------

LANGUAGE_LIST = " • ".join(
    f"{native} ({turkish})"
    for native, turkish in [
        ("Deutsch", "Almanca"),
        ("中文", "Çince"),
        ("Nederlands", "Felemenkçe"),
        ("Русский", "Rusça"),
        ("ไทย", "Tayca"),
        ("Ελληνικά", "Yunanca"),
        ("Español", "İspanyolca"),
        ("Svenska", "İsveççe"),
        ("Italiano", "İtalyanca"),
        ("日本語", "Japonca"),
        ("Català", "Katalanca"),
        ("Polski", "Lehçe"),
    ]
)


def test_language_lists_do_not_decide_the_language() -> None:
    portal = "\n".join([f"{n * 1000}+: {LANGUAGE_LIST}" for n in range(1, 9)] + [TEXT_TR])
    prose = prose_text(portal)
    assert prose.strip() == TEXT_TR.strip()
    assert detect_language(prose, KB.stopwords, backend="builtin").language == "tr"
    assert prose_text("kısa") == "kısa"  # too little text left: keep everything
    menu = "\n".join(["Ders Kataloğu", "Matematik", "Fizik", "Kimya", "Biyoloji", "Hakkımızda", "İletişim"] * 3)
    assert prose_text(menu) == menu  # short lines are kept: only lists and alphabets go
    assert prose_text("Кирил: Аа Бб Вв Гг Дд Ее Жж Зз Ии\n" + TEXT_TR).strip() == TEXT_TR.strip()


def test_a_third_language_does_not_win_on_mixed_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    from source_discovery.core import langdetect

    entry = "\n".join(
        ["sözlük: Bir dilin sözcüklerini alfabetik sırayla veren ve açıklayan kitap."] * 6
        + ["Almanca: Wörterbuch (de)", "Macarca: szótár (hu)", "Rusça: словарь (ru)"]
    )

    def fake(text: str, stopwords: Any, *, backend: str = "auto", candidates: Any = None) -> Detection:
        if "\n" in text:  # the whole page: identified as a language that hardly occurs in it
            return Detection("crh", 0.96, {"crh": 0.96}, "fake")
        lang = "tr" if text.startswith("sözlük") else text.split("(")[-1].rstrip(")")
        return Detection(lang, 0.9, {lang: 0.9}, "fake")

    monkeypatch.setattr(langdetect, "detect_language", fake)
    detection = langdetect.detect_page_language(entry, KB.stopwords)
    assert detection.language == "tr"
    assert detection.method == "fake+lines"
    homogeneous = "\n".join(["Vasco da Gama Portekizli bir kâşiftir."] * 5)
    monkeypatch.setattr(langdetect, "detect_language", lambda text, *a, **k: Detection("tr", 1.0, {"tr": 1.0}, "fake"))
    assert langdetect.detect_page_language(homogeneous, KB.stopwords).method == "fake"


def test_lines_every_page_repeats_are_not_content() -> None:
    menu = "Ana Sayfa\nHakkımızda\nİletişim"
    cookie = "Bu sitede çerezler kullanılmaktadır. " * 4  # long, but on every page
    lead = "Kütüphane yeni okuma salonunu açtı ve gönüllüler her hafta masal saatleri düzenledi. " * 2
    home = f"{menu}\n{lead}\n{cookie}"
    article = f"{menu}\n{lead}\nYazının devamı burada.\n{cookie}"
    other = f"{menu}\nBaşka bir yazı.\n{cookie}"
    stripped = strip_shared_lines([home, article, other])
    assert stripped == [lead, f"{lead}\nYazının devamı burada.", "Başka bir yazı."]
    assert strip_shared_lines([home]) == [home]  # nothing to compare with


def test_link_density_of_the_main_content() -> None:
    languages = "".join(f'<li><a href="https://{c}.example.org/">{c} dili</a></li>' for c in range(200))
    article = "<p>" + TEXT_TR * 3 + ' <a href="/wiki/Ankara">Ankara</a></p>'
    page = f"<html><body><nav><ul>{languages}</ul></nav><main>{article}</main></body></html>"
    document = HtmlDocument(page, base_url="https://viki.example.tr/wiki/Madde")
    assert document.link_text_ratio() > 0.5
    assert document.main_link_text_ratio() < 0.05


def test_sampling_skips_switches_and_wiki_namespaces() -> None:
    hrefs = [
        "/wiki/%C3%96zel:Ara",
        "/wiki/%C3%96zel:%C3%96nekDizini/B",
        "/wiki/Kategori:Tarih",
        "/wiki/Vikipedi_tart%C4%B1%C5%9Fma:Deneme",
        "/w/index.php?title=Ankara&action=edit",
        "/Language/Index/EN?url=%2F",
        "/?lang=en",
        "/wiki/Ankara_Antla%C5%9Fmas%C4%B1",
    ]
    anchors = "".join(f'<p><a href="{h}">uzun ve açıklayıcı bir bağlantı metni</a></p>' for h in hrefs)
    document = HtmlDocument(f"<html><body><main>{anchors}</main></body></html>", base_url="https://viki.example.tr/")
    assert select_sample_links(document, 10) == ["https://viki.example.tr/wiki/Ankara_Antla%C5%9Fmas%C4%B1"]


def test_language_cookie_does_not_change_later_pages(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "muze.example.tr"
    robots(web, host)
    english = "The museum is open every day. Tickets can be bought online. " * 20

    def page(request: httpx.Request) -> httpx.Response:
        lang = "en" if "LN=EN" in request.headers.get("cookie", "") else "tr"
        body = paragraphs(english if lang == "en" else TEXT_TR, 4, request.url.path)
        links = (
            '<p><a href="/Language/Index/EN?url=%2F">EN</a></p>'
            '<p><a href="/sergi/osmanli-donemi">Osmanlı dönemi eserleri sergisi hakkında</a></p>'
        )
        return httpx.Response(200, html=html_page("Müze", body + links, lang=lang))

    def switch(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/", "set-cookie": "LN=EN; path=/"})

    web.add(host, "/", page)
    web.add(host, "/sergi/osmanli-donemi", page)
    web.add(host, "/Language/Index/EN", switch)

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    language = results_for(pipeline, f"https://{host}/")["language"]

    assert language.status.value == "pass", language.message
    assert "/Language/Index/EN" not in web.paths_requested(host)


def test_cookies_last_for_one_redirect_chain() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie", ""))
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/end", "set-cookie": "session=1; path=/"})
        return httpx.Response(200, text="ok")

    async def fetch_twice() -> None:
        config = HttpConfig(per_host_delay=0, retries=0, respect_robots=False, respect_robots_for_apis=False)
        async with Fetcher(
            config, transport=httpx.MockTransport(handler), resolver=public_resolver, sleep=no_sleep
        ) as fetcher:
            first = await fetcher.fetch("https://site.example.org/start", purpose="api")
            await fetcher.fetch("https://site.example.org/other", purpose="api")
            assert first.ok
            assert first.final_url.endswith("/end")

    asyncio.run(fetch_twice())
    assert seen == ["", "session=1", ""]


# -- licences, terms and access --------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("Metin Creative Commons Atıf-BenzerPaylaşım Lisansı altındadır", ["LicenseRef-CC-BY-SA"]),
        ("Creative Commons Atıf-BenzerPaylaşım 4.0 Uluslararası Lisansı", ["CC-BY-SA-4.0"]),
        ("Creative Commons Atıf-Türev Yasak 4.0", ["CC-BY-ND-4.0"]),
        ("Creative Commons Atıf-Bilinmeyen Lisansı", []),  # an element we do not know: no guess
    ],
)
def test_turkish_licence_names(statement: str, expected: list[str]) -> None:
    assert [m.license.id for m in KB.licenses.match_text(statement)] == expected


@pytest.mark.parametrize(
    ("statement", "found"),
    [
        # what corpora built from crawled pages, and copies of them, say on their cards
        ("We do not own any of the text from which these data has been extracted.", True),
        ("We license the actual packaging, the metadata and the annotations of these data under CC0.", True),
        ("The use of this dataset is also subject to CommonCrawl's Terms of Use.", True),
        ("By using it you are also bound by the Common Crawl terms of use in respect of the content.", True),
        ("The licence does not apply to the underlying texts, which stay with their publishers.", True),
        ("Copyright of the original articles remains with the news outlets.", True),
        ("The texts remain the property of their respective owners.", True),
        ("I don't own the content: it was scraped from public forums.", True),
        ("Metinlerin sahibi değiliz; yalnızca derlemeyi paylaşıyoruz.", True),
        ("Haberlerin telif hakları ilgili kaynak sitelere aittir.", True),
        ("İçeriklerin telif hakları ilgili sahiplerine aittir.", True),
        ("Veri seti Common Crawl'ın kullanım koşullarına tabidir.", True),
        # what open sources say about the rights in their own texts
        ("Authors retain copyright and grant the journal the right of first publication under CC BY 4.0.", False),
        ("Makalelerin telif hakları yazarlarına aittir ve CC BY-NC 4.0 ile lisanslanmıştır.", False),
        ("Yayınlanan makalelerin telif hakları ilgili yazarlarına aittir.", False),
        ("All trademarks and copyrights belong to their respective owners.", False),
        ("This dataset was built from Wikipedia and is released under CC BY-SA 4.0.", False),
        ("We do not own a car, and we hold the data in Ankara.", False),
        ("© 2026 Kapalı Yayın A.Ş. Tüm hakları saklıdır.", False),
    ],
)
def test_statements_that_a_licence_covers_only_the_compilation(statement: str, found: bool) -> None:
    pattern = LicenseProbe()._contents
    assert pattern is not None
    assert (pattern.search(statement) is not None) is found


def test_a_statement_pattern_that_does_not_compile_is_a_configuration_error() -> None:
    with pytest.raises(PluginError, match="contents_not_covered_phrases"):
        LicenseProbe({"contents_not_covered_phrases": ["(unclosed"]})
    assert LicenseProbe({"contents_not_covered_phrases": []})._contents is None


def test_policy_pages_naming_other_licences_are_not_conflicts(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    host = "kaynak.example.tr"
    robots(web, host)
    head = '<link rel="license" href="https://creativecommons.org/licenses/by-sa/4.0/">'
    footer = 'Metin Creative Commons Atıf-BenzerPaylaşım Lisansı altındadır. <a href="/telif">Telif hakları</a>'
    web.add(host, "/", text(html_page("Vikikaynak", paragraphs(TEXT_TR, 6), lang="tr", head=head, footer=footer)))
    policy = (
        "<p>Kamu malı eserler ve CC0 1.0 ile sunulan veriler serbestçe kullanılabilir. Bazı görseller "
        "Creative Commons Attribution 4.0 lisanslıdır. Metinler CC BY-SA 4.0 altındadır.</p>"
    )
    web.add(host, "/telif", text(html_page("Telif hakları", policy + paragraphs(TEXT_TR, 2), lang="tr")))

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    license_ = results_for(pipeline, f"https://{host}/")["license"]

    assert license_.status.value == "pass", license_.message
    assert license_.details["license"] == "CC-BY-SA-4.0"
    assert license_.details["conflict"] is False


def test_more_restrictive_statements_still_conflict(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "karisik.example.tr"
    robots(web, host)
    head = '<link rel="license" href="https://creativecommons.org/licenses/by-sa/4.0/">'
    footer = "İçerik CC BY-NC 4.0 lisansı ile sunulmaktadır."
    web.add(host, "/", text(html_page("Karışık", paragraphs(TEXT_TR, 6), lang="tr", head=head, footer=footer)))

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    license_ = results_for(pipeline, f"https://{host}/")["license"]

    assert license_.status.value == "warn"
    assert "conflicting" in license_.message


@pytest.mark.parametrize("keep", ["90d", "0"])
def test_a_page_down_for_now_does_not_undo_what_was_found(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, keep: str
) -> None:
    # A source excluded for its licence was let in when its page answered 503 once: the
    # licence was unknown that time, and an unknown licence only lowers the score.
    host = "sozluk.example.org"
    uri = f"https://{host}/"
    robots(web, host)
    footer = "Copyright © 2026 Örnek Kurumu. Tüm hakları saklıdır."
    page = html_page("Sözlük", paragraphs(TEXT_TR, 8), lang="tr", footer=footer)
    down = {"now": False}

    def landing(request: httpx.Request) -> httpx.Response:
        if down["now"]:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, text=page, headers={"content-type": "text/html; charset=utf-8"})

    web.add(host, "/", landing)
    pipeline = site_pipeline(make_pipeline, uri, extra=[f"verification.keep_verdicts_for={keep}"])
    found = results_for(pipeline, uri)["license"]
    assert found.status.value == "fail", found.message
    source = source_of(pipeline, uri)
    assert is_excluded(pipeline, source.id)

    down["now"] = True
    asyncio.run(pipeline.run(stages=["verify", "classify", "prioritize"], reverify=True))
    results = pipeline.catalog.results(source.id)
    assert source_of(pipeline, uri).last_error == "transient: HTTP 503"  # verified again after a day
    assert results["availability"].status.value == "unknown"  # about the failure itself: this run's
    assert "kept" not in results["availability"].details
    excluded = is_excluded(pipeline, source.id)
    if keep == "0":
        assert results["license"].status.value == "unknown"
        assert not excluded
        return
    license_ = results["license"]
    assert license_.status.value == "fail"
    assert license_.details["kept"] == {"message": found.message, "reason": "HTTP 503"}
    assert (
        license_.message == f"{found.message} (verdict of {found.evaluated_at:%Y-%m-%d}, not checked again: HTTP 503)"
    )
    assert license_.evidence == found.evidence  # what it was found in
    assert results["usage_rights"].status.value == "fail"
    assert excluded

    # The next run judges the stored evidence again, the 503 the latest: still kept, once.
    asyncio.run(pipeline.run(stages=["rescore", "prioritize"]))
    assert pipeline.catalog.results(source.id)["license"].message == license_.message
    assert is_excluded(pipeline, source.id)

    # Not for ever: a verdict older than keep_verdicts_for is not kept.
    with pipeline.catalog.transaction() as db:
        old = isoformat(utcnow() - dt.timedelta(days=91))
        db.execute("UPDATE criterion_results SET evaluated_at = ? WHERE source_id = ?", (old, source.id))
    asyncio.run(pipeline.run(stages=["rescore", "prioritize"]))
    assert pipeline.catalog.results(source.id)["license"].status.value == "unknown"

    down["now"] = False  # back: judged afresh
    asyncio.run(pipeline.run(stages=["verify", "classify", "prioritize"], reverify=True))
    again = pipeline.catalog.results(source.id)["license"]
    assert again.status.value == "fail"
    assert "kept" not in again.details
    assert source_of(pipeline, uri).last_error is None
    assert is_excluded(pipeline, source.id)


def test_an_unreadable_robots_txt_does_not_lift_an_opt_out(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    # The opt-out is in robots.txt. When robots.txt answered 503, ai_optout passed on the
    # signals left (none of them read: the page is not fetched then) and the source got in.
    host = "yayin.example.org"
    uri = f"https://{host}/"
    rules = "".join(f"User-agent: {agent}\nDisallow: /\n\n" for agent in ("GPTBot", "CCBot", "Google-Extended"))
    rules += "User-agent: *\nAllow: /\n"
    down = {"now": False}

    def robots_txt(request: httpx.Request) -> httpx.Response:
        if down["now"]:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, text=rules, headers={"content-type": "text/plain"})

    web.add(host, "/robots.txt", robots_txt)
    footer = "İçerik CC BY 4.0 lisansı ile sunulmaktadır."
    web.add(host, "/", text(html_page("Yayın", paragraphs(TEXT_TR, 8), lang="tr", footer=footer)))
    pipeline = site_pipeline(make_pipeline, uri)
    found = results_for(pipeline, uri)["ai_optout"]
    assert found.status.value == "fail", found.message
    source = source_of(pipeline, uri)
    assert is_excluded(pipeline, source.id)

    down["now"] = True
    asyncio.run(pipeline.run(stages=["verify", "classify", "prioritize"], reverify=True))
    optout = pipeline.catalog.results(source.id)["ai_optout"]
    assert optout.status.value == "fail"
    assert optout.details["kept"]["reason"] == "not fetched: robots.txt returned HTTP 503"
    assert is_excluded(pipeline, source.id)

    # A pass made without robots.txt (as 0.1.0 gave them) saw no more: it is not kept.
    legacy = optout.model_copy(
        update={"status": Status.PASS, "message": "no opt-out signal found (6 signals checked)",
                "details": {"signals": [], "checked": [], "unavailable": ["robots"]}}
    )  # fmt: skip
    pipeline.catalog.save_results(source.id, [legacy], None, replace=False)
    asyncio.run(pipeline.run(stages=["verify", "classify", "prioritize"], reverify=True))
    assert pipeline.catalog.results(source.id)["ai_optout"].status.value == "unknown"

    # With no earlier verdict to keep: unknown, not a pass.
    pipeline.profile.verification.keep_verdicts_for = 0
    asyncio.run(pipeline.run(stages=["verify", "classify", "prioritize"], reverify=True))
    optout = pipeline.catalog.results(source.id)["ai_optout"]
    assert optout.status.value == "unknown"
    assert optout.message == "no opt-out signal found, but robots.txt and the landing page could not be read"


@pytest.mark.parametrize(
    ("unavailable", "unread"),
    [(["robots"], True), (["page", "ai_txt"], True), (["ai_txt"], False), ([], False), (True, False), (None, False),
     ("robots", False)],
)  # fmt: skip
def test_what_a_pass_was_made_without(unavailable: Any, unread: bool) -> None:
    # Criteria are plugins: the detail may hold anything, and must not break verification.
    result = CriterionResult(criterion="c", plugin="c", status=Status.PASS, details={"unavailable": unavailable})
    assert _made_unread(result) is unread


def test_official_works_go_to_review_not_exclusion(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "www.mevzuat.gov.tr"
    robots(web, host)
    footer = "Copyright © 2026 T.C. Cumhurbaşkanlığı İdari İşler Başkanlığı. Tüm hakları saklıdır."
    web.add(host, "/", text(html_page("Mevzuat Bilgi Sistemi", paragraphs(TEXT_TR, 8), lang="tr", footer=footer)))

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    results = results_for(pipeline, f"https://{host}/")
    license_ = results["license"]

    assert license_.status.value == "warn", license_.message
    assert license_.details["exception"] == "fsek_31_official_works"
    assert license_.details["replaced"]["status"] == "fail"
    assert results["usage_rights"].status.value == "warn"
    source = source_of(pipeline, f"https://{host}/")
    priority = pipeline.catalog.priority(source.id)
    assert priority is not None
    assert priority.tier != "excluded"
    labels = pipeline.catalog.labels(source.id)
    assert labels["needs_legal_review"].value is True


def test_licence_exception_keeps_open_licences(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "www.resmigazete.gov.tr"
    robots(web, host)
    footer = "İçerik CC BY 4.0 lisansı ile sunulmaktadır."
    web.add(host, "/", text(html_page("Resmî Gazete", paragraphs(TEXT_TR, 8), lang="tr", footer=footer)))

    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    license_ = results_for(pipeline, f"https://{host}/")["license"]

    assert license_.status.value == "pass"  # the exception only replaces fail/unknown
    assert "exception" not in license_.details


@pytest.mark.parametrize(
    ("page_text", "paywalled"),
    [
        ("bianet bültene abone olun", False),
        ("Haberin devamını okumak için tıklayın", False),
        ("YouTube kanalımıza abone olun!", False),
        ("Üye girişi yap", False),
        ("Bu haberin devamını okumak için abone olun", True),
        ("Bu içerik abonelere özel", True),
        ("Subscribe to continue reading", True),
        ("This article is for subscribers only.", True),
    ],
)
def test_paywall_phrases(page_text: str, paywalled: bool) -> None:
    assert bool(_PAYWALL.search(page_text)) is paywalled


def test_profile_shares_the_official_works_condition() -> None:
    profile = load_profile(str(EXAMPLE_PROFILE))
    criteria: dict[str, Any] = {c.id: c.params for c in profile.profile.verification.criteria}
    license_rule = criteria["license"]["exceptions"][0]["when"]
    usage_rule = criteria["usage_rights"]["exceptions"][0]["when"]
    assert license_rule == usage_rule


def test_svg_titles_are_not_the_page_title() -> None:
    page = (
        "<html><head><title>T.C. Trabzon Valiliği </title></head><body>"
        "<svg><title>Erişilebilirlik Menüsü İkonu</title><path d='M0'/></svg><p>Metin</p></body></html>"
    )
    assert HtmlDocument(page).title == "T.C. Trabzon Valiliği"


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        ("Sitemiz Bakımdadır", "Web sitemizde planlı bir bakım çalışması yürütülmektedir.", "maintenance"),
        ("Akademi", "Sitemiz şu anda bakımdadır. Kısa süre içinde yeniden hizmetinizde olacağız.", "maintenance"),
        ("Example", "This domain is for sale! Buy this domain today.", "parked"),
        ("Oto Servis", "Araç bakımı ve onarımı için randevu alın. " * 200, None),  # a long page about car care
        ("Belediye", TEXT_TR * 3, None),
    ],
)
def test_placeholder_pages(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, title: str, body: str, expected: str | None
) -> None:
    host = "yer.example.tr"
    robots(web, host)
    web.add(host, "/", text(html_page(title, f"<p>{body}</p>", lang="tr")))
    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    availability = results_for(pipeline, f"https://{host}/")["availability"]
    page = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["page"].data
    assert page["placeholder"] == expected
    if expected == "maintenance":
        assert availability.status.value == "unknown"
        assert source_of(pipeline, f"https://{host}/").last_error == "transient: maintenance page"
    elif expected == "parked":
        assert availability.status.value == "fail"
    else:
        assert availability.status.value == "pass"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("mit-license", "MIT"),  # Zenodo's identifier
        ("agpl-3.0-or-later", "AGPL-3.0-or-later"),
        ("eupl-1.2", "EUPL-1.2"),
        ("GNU Affero General Public License v3", "AGPL-3.0-or-later"),
    ],
)
def test_more_licence_identifiers(value: str, expected: str) -> None:
    found = KB.licenses.resolve(value)
    assert found is not None
    assert found.id == expected


@pytest.mark.skipif(not pdf_supported(), reason="pypdf is not installed")
def test_documents_linked_from_a_site_are_sampled(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "gazete.example.tr"
    robots(web, host)
    body = paragraphs(TEXT_EN, 2) + '<p><a href="/sayilar/2026-12-25.pdf">Bugünkü sayı (PDF)</a></p>'
    web.add(host, "/", text(html_page("Gazete", body, lang="tr")))
    issue = docfiles.pdf([TEXT_TR[i : i + 90] for i in range(0, len(TEXT_TR), 90)] * 3)
    web.add(host, "/sayilar/2026-12-25.pdf", RangeServer(issue))
    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    results_for(pipeline, f"https://{host}/")
    language = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["language"].data
    (document,) = [page for page in language["per_page"] if page["url"].endswith(".pdf")]
    assert document["language"] == "tr"
    assert "tr" in language["shares"]


def test_multilingual_site_is_sampled_in_the_wanted_language(
    make_pipeline: Callable[..., Pipeline], web: MockWeb
) -> None:
    host = "dergi.example.org"
    robots(web, host, "/sitemap.xml")
    # The sitemap index lists one sitemap per language: two in Turkish, four in other languages.
    children = ["/sitemap-tr.xml", "/sitemap-en.xml", "/sitemap-de.xml", "/sitemap-fr.xml", "/sitemap-es.xml"]
    index = "".join(f"<sitemap><loc>https://{host}{c}</loc></sitemap>" for c in children)
    web.add(host, "/sitemap.xml", text(f'<?xml version="1.0"?><sitemapindex>{index}</sitemapindex>', "application/xml"))
    for child in children:
        code = child[9:11]
        web.add(host, child, text(urlset([f"/{code}/makale-{i}" for i in range(200)], host), "application/xml"))
    alternates = "".join(
        f'<link rel="alternate" hreflang="{code}" href="https://{host}/{code}/">' for code in ("en", "tr", "de")
    )
    sections = "".join(
        f'<p><a href="/{code}/makale-{i}">Article {code} {i} in the journal</a></p>'
        for code in ("en", "de", "tr")
        for i in range(3)
    )
    seen: list[str | None] = []

    def landing(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("accept-language"))
        page = html_page("Journal", paragraphs(TEXT_EN, 3) + sections, lang="en", head=alternates)
        return httpx.Response(200, text=page, headers={"content-type": "text/html"})

    web.add(host, "/", landing)
    home = paragraphs(TEXT_TR, 4, label="Dergi") + sections
    web.add(host, "/tr/", text(html_page("Dergi", home, lang="tr", head=alternates)))
    for i in range(3):
        for code, body in (("tr", TEXT_TR), ("en", TEXT_EN), ("de", TEXT_EN)):
            article = paragraphs(body, 5, label=f"Makale {i}")
            web.add(host, f"/{code}/makale-{i}", text(html_page(f"Makale {i}", article, lang=code)))
    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    results = results_for(pipeline, f"https://{host}/")
    language = results["language"]
    assert language.status.value == "pass", language.message
    assert language.message.endswith("(the site is published in de, en, tr; tr: 20% of its pages)")
    volume = results["volume"]
    assert volume.details["languages"] == ["tr"]
    assert volume.details["value"] == volume.details["total"] / 5  # the Turkish sitemap of five
    data = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["language"].data
    assert data["alternate_sampled"] == f"https://{host}/tr/"
    sampled = [page["url"].split(host)[1] for page in data["per_page"]]
    assert sampled[1] == "/tr/"
    assert sorted(sampled[2:]) == ["/tr/makale-0", "/tr/makale-1", "/tr/makale-2"]  # not /en/ or /de/
    assert seen[0] == "tr,en;q=0.5"  # the profile's own header wins over accept_language: auto


def test_accept_language_from_the_wanted_languages() -> None:
    assert accept_language(["tr"]) == "tr, *;q=0.5"
    assert accept_language(["Turkish", "az-Latn", "en"]) == "tr, az;q=0.9, en;q=0.8, *;q=0.5"
    assert accept_language([]) is None


def test_sitemap_languages() -> None:
    xml = b"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">
<url><loc>https://x.example/haber/1</loc>
  <xhtml:link rel="alternate" hreflang="tr-TR" href="https://x.example/haber/1"/>
  <xhtml:link rel="alternate" hreflang="en" href="https://x.example/news/1"/></url>
<url><loc>https://x.example/news/1</loc>
  <xhtml:link rel="alternate" hreflang="tr-TR" href="https://x.example/haber/1"/>
  <xhtml:link rel="alternate" hreflang="en" href="https://x.example/news/1"/></url>
<url><loc>https://x.example/de/seite</loc></url>
<url><loc>https://x.example/about</loc></url>
</urlset>"""
    kind, locations, _mods, _news, languages = parse_sitemap_languages(xml)
    assert kind == "urlset"
    assert len(locations) == 4
    assert languages == ["tr", "en", "de", None]
    assert _language_shares({"tr": 30, "en": 10}, 40, {}, 0) == ({"tr": 0.75, "en": 0.25}, "page URLs")
    assert _language_shares({"tr": 10}, 40, {}, 0) == ({}, None)  # one language: nothing to split
    assert _language_shares({"tr": 5, "en": 5}, 10, {}, 0) == ({}, None)  # too few pages
    assert _language_shares({"tr": 40}, 40, {"tr": 1, "en": 3}, 4) == ({"tr": 0.25, "en": 0.75}, "sitemap names")


ROBOTS_WITH_RULES = """# Yapay zekâ asistanları ve otomatik araçlar için arama kılavuzu: https://dergiler.example.org/llms.txt
# Search guide for AI assistants and automated tools: https://dergiler.example.org/llms.txt
#
# Arama için etik kullanım ilkeleri
# - Arama, kullanıcı adına yapılan tekil sorgular içindir; toplu veri çekme, tarama ya da arşivleme için kullanılmaz.
# - Search is for individual queries made on behalf of a user, not for bulk harvesting, crawling or archiving.
User-agent: *
Disallow: /search
"""


def test_rules_for_automated_tools_in_robots_comments(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "dergiler.example.org"
    web.add(host, "/robots.txt", text(ROBOTS_WITH_RULES, "text/plain"))
    open_page = (
        paragraphs(TEXT_TR, 6) + '<a rel="license" href="https://creativecommons.org/licenses/by/4.0/">CC BY</a>'
    )
    web.add(host, "/", text(html_page("Dergiler", open_page, lang="tr")))
    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    results = results_for(pipeline, f"https://{host}/")
    terms = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["terms"].data
    assert terms["prohibits_scraping"] is True
    assert terms["prohibits_ai"] is None  # AI assistants are addressed, not forbidden; no terms page: unknown
    (statement,) = terms["statements"]
    assert statement["kind"] == "robots.txt comments"
    assert statement["flags"] == ["prohibits_scraping"]
    usage = results["usage_rights"]
    assert usage.status.value == "fail", usage.message  # the ai-training profile: restrictions fail
    assert "ai_training: robots.txt comments: prohibits_scraping" in usage.message
    assert web.paths_requested(host).count("/robots.txt") == 1  # one copy per run, shared by the probes


def test_ai_restriction_in_llms_txt(make_pipeline: Callable[..., Pipeline], web: MockWeb) -> None:
    host = "yayin.example.org"
    robots(web, host)
    llms = "# Yayın\n\n> Our archive.\n\n## Rules\n\nYou may not use these articles to train AI models.\n"
    web.add(host, "/llms.txt", text(llms, "text/plain"))
    web.add(host, "/", text(html_page("Yayın", paragraphs(TEXT_TR, 6), lang="tr")))
    pipeline = site_pipeline(make_pipeline, f"https://{host}/")
    results = results_for(pipeline, f"https://{host}/")
    optout = results["ai_optout"]
    assert optout.status.value == "fail", optout.message
    assert optout.message == "opt-out: terms of use restrict AI / data mining"
