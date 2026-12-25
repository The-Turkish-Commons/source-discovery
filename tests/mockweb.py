"""A small simulated web used by the integration tests (no network access)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

TEXT_EN = (
    "The city library opened a new reading room for children and families this spring. "
    "Volunteers organised weekly story hours, and the archive digitised old newspapers. "
    "Researchers can now browse historical maps, photographs and letters online. "
    "The project was funded by a public grant and will continue for three more years. "
)
TEXT_TR = (
    "Belediye kütüphanesi bu bahar çocuklar ve aileler için yeni bir okuma salonu açtı. "
    "Gönüllüler her hafta masal saatleri düzenledi ve arşiv eski gazeteleri dijital ortama aktardı. "
    "Araştırmacılar artık tarihi haritalara, fotoğraflara ve mektuplara çevrimiçi olarak ulaşabiliyor. "
    "Proje kamu desteğiyle yürütülüyor ve üç yıl daha devam edecek. Ancak bazı belgeler henüz taranmadı. "
)


def html_page(title: str, body: str, *, lang: str = "en", head: str = "", footer: str = "") -> str:
    return (
        f'<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8"><title>{title}</title>'
        f'<meta name="description" content="{title} description">{head}</head><body>'
        '<header><nav><a href="/">Home</a> <a href="/about">About</a> <a href="/articles/one">One</a> '
        '<a href="/articles/two">Two</a> <a href="/articles/three">Three</a> <a href="/terms">Terms of use</a>'
        f"</nav></header><main><h1>{title}</h1>{body}</main>"
        f'<footer>{footer} <a href="https://partner.example.net/">Partner</a> '
        '<a href="https://www.facebook.com/x">Facebook</a></footer></body></html>'
    )


def paragraphs(text: str, count: int = 12, label: str = "Paragraph") -> str:
    return "".join(f"<p>{text} {label} {i} adds more detail about the collection number {i}.</p>" for i in range(count))


@dataclass
class Resource:
    body: bytes
    media_type: str = "text/html"
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)


def text(body: str, media_type: str = "text/html", status: int = 200, **headers: str) -> Resource:
    return Resource(body.encode("utf-8"), media_type, status, {k.replace("_", "-"): v for k, v in headers.items()})


class MockWeb:
    """Maps ``host`` → ``path`` (or ``path?query``) → :class:`Resource` or callable."""

    def __init__(self) -> None:
        self.sites: dict[str, dict[str, Resource | Callable[[httpx.Request], httpx.Response]]] = {}
        self.requests: list[httpx.Request] = []

    def add(self, host: str, path: str, resource: Resource | Callable[[httpx.Request], httpx.Response]) -> None:
        self.sites.setdefault(host, {})[path] = resource

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        site = self.sites.get(request.url.host)
        if site is None:
            raise httpx.ConnectError(f"cannot connect to {request.url.host}", request=request)
        path = request.url.path
        query = request.url.query.decode() if isinstance(request.url.query, bytes) else str(request.url.query)
        entry = site.get(f"{path}?{query}") if query else None
        if entry is None:
            entry = site.get(path)
        if entry is None:
            return httpx.Response(404, text="not found", headers={"content-type": "text/html"})
        if callable(entry):
            return entry(request)
        headers = {"content-type": f"{entry.media_type}; charset=utf-8", **entry.headers}
        return httpx.Response(entry.status, content=entry.body, headers=headers)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def paths_requested(self, host: str) -> list[str]:
        return [r.url.path for r in self.requests if r.url.host == host]


def open_site(web: MockWeb, host: str = "open.example.org") -> None:
    body = paragraphs(TEXT_EN)
    head = '<link rel="license" href="https://creativecommons.org/licenses/by/4.0/"><meta name="generator" content="WordPress 6.5">'
    footer = (
        'Content is available under <a rel="license" href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>.'
    )
    web.add(
        host,
        "/robots.txt",
        text(
            "User-agent: *\nAllow: /\n\nUser-agent: GPTBot\nDisallow: /private/\n\n"
            f"Sitemap: https://{host}/sitemap.xml\n",
            "text/plain",
        ),
    )
    web.add(host, "/", text(html_page("Open Library", body, head=head, footer=footer)))
    for path, title in (
        ("/about", "About"),
        ("/articles/one", "Article one"),
        ("/articles/two", "Article two"),
        ("/articles/three", "Article three"),
    ):
        web.add(host, path, text(html_page(title, paragraphs(TEXT_EN, label=title), footer=footer)))
    web.add(host, "/terms", text(html_page("Terms", "<p>You may freely reuse content with attribution.</p>")))
    urls = "".join(
        f"<url><loc>https://{host}/p/{i}</loc><lastmod>2026-11-0{1 + i % 9}</lastmod></url>" for i in range(250)
    )
    web.add(
        host,
        "/sitemap.xml",
        text(
            f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
            "application/xml",
        ),
    )


def closed_site(web: MockWeb, host: str = "closed.example.com") -> None:
    body = paragraphs(TEXT_EN, 10, "Item")
    footer = "© 2026 Closed Media Inc. All rights reserved."
    web.add(
        host,
        "/robots.txt",
        text(
            "User-agent: GPTBot\nDisallow: /\n\nUser-agent: CCBot\nDisallow: /\n\n"
            "User-agent: Google-Extended\nDisallow: /\n\nUser-agent: *\nAllow: /\nContent-Usage: train-ai=n\n",
            "text/plain",
        ),
    )
    web.add(host, "/", text(html_page("Closed Media", body, footer=footer), tdm_reservation="1"))
    web.add(host, "/about", text(html_page("About", paragraphs(TEXT_EN, 10, "About item"), footer=footer)))
    web.add(host, "/articles/one", text(html_page("One", paragraphs(TEXT_EN, 10, "Story item"), footer=footer)))
    web.add(
        host,
        "/terms",
        text(
            html_page(
                "Terms",
                "<p>Text and data mining, scraping and use for artificial intelligence training are "
                "prohibited without prior written permission.</p>",
            )
        ),
    )
    web.add(
        host,
        "/.well-known/tdmrep.json",
        text(json.dumps([{"location": "/*", "tdm-reservation": 1}]), "application/json"),
    )


def turkish_site(web: MockWeb, host: str = "arsiv.example.tr") -> None:
    body = paragraphs(TEXT_TR, 12, "Bölüm")
    footer = (
        'Bu eser <a rel="license" href="https://creativecommons.org/licenses/by-sa/4.0/deed.tr">'
        "Creative Commons Atıf-AynıLisanslaPaylaş 4.0 Uluslararası Lisansı</a> ile lisanslanmıştır."
    )
    web.add(host, "/robots.txt", text("User-agent: *\nDisallow: /yonetim/\n", "text/plain"))
    web.add(host, "/", text(html_page("Açık Arşiv", body, lang="tr", footer=footer)))
    for path, title in (("/about", "Hakkında"), ("/articles/one", "Birinci"), ("/articles/two", "İkinci")):
        web.add(host, path, text(html_page(title, paragraphs(TEXT_TR, 12, title), lang="tr", footer=footer)))


def standard_web() -> MockWeb:
    web = MockWeb()
    open_site(web)
    closed_site(web)
    turkish_site(web)
    return web


async def public_resolver(host: str) -> list[str]:
    return ["93.184.216.34"]


async def no_sleep(seconds: float) -> None:
    return None
