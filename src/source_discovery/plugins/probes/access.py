"""Access probe: how content can be obtained (API, bulk files, feeds) and what blocks it."""

from __future__ import annotations

import re
from typing import Any, ClassVar
from urllib.parse import urlsplit

from pydantic import Field

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.verification.base import Probe, ProbeContext

BULK_EXTENSIONS = (
    "zip",
    "tar",
    "tgz",
    "gz",
    "bz2",
    "xz",
    "7z",
    "csv",
    "tsv",
    "json",
    "jsonl",
    "ndjson",
    "parquet",
    "xml",
    "xlsx",
    "xls",
    "ods",
    "warc",
    "sql",
    "rdf",
    "ttl",
    "nt",
    "nq",
    "geojson",
    "shp",
    "txt",
    "epub",
    "arrow",
    "feather",
    "sqlite",
    "db",
)
_BULK = re.compile(r"\.(?:" + "|".join(BULK_EXTENSIONS) + r")(?:\.gz|\.bz2|\.zst)?$", re.IGNORECASE)
_API_TEXT = re.compile(
    r"\b(?:api|openapi|swagger|graphql|sparql|geliştirici|developer|web servis|"
    r"veri servisi|data service)\b",
    re.IGNORECASE,
)
_API_PATH = re.compile(r"/(?:api|apis|openapi|swagger|graphql|sparql|developers?|rest)(?:/|$|\.|\?)", re.IGNORECASE)
_OAI = re.compile(r"oai(?:-pmh|_pmh)?(?:/request)?(?:$|\?|/)|verb=identify", re.IGNORECASE)
_GIT_HOSTS = ("github.com", "gitlab.com", "codeberg.org", "bitbucket.org", "sr.ht", "gitea.com")
# Paywall prompts only: "abone olun" alone is usually a newsletter or a video channel, and
# "devamını okumak için tıklayın" a plain "read more" link.
_PAYWALL = re.compile(
    r"subscribe to (?:continue|keep) reading|subscribe (?:now )?to read|(?:for|available to) subscribers only|"
    r"this (?:article|story|content) is (?:only )?(?:for|available to) (?:paying |premium )?subscribers|"
    r"(?:devamını okumak|okumaya devam etmek|haberin devamı) için (?:abone|üye|giriş|oturum)|"
    r"(?:sadece|yalnızca)? ?abonelere özel|premium (?:içerik|üyelere özel)",
    re.IGNORECASE,
)
_CHALLENGE = re.compile(
    r"just a moment\.\.\.|cf-chl|challenge-platform|captcha|"
    r"attention required|ddos-guard|checking your browser",
    re.IGNORECASE,
)
_LOGIN_PATH = re.compile(r"/(?:login|signin|sign-in|giris|oturum-ac|auth)(?:/|$|\?)", re.IGNORECASE)

PLATFORMS = {
    "ckan": ("ckan",),
    "dspace": ("dspace",),
    "ojs": ("open journal systems", "ojs "),
    "dataverse": ("dataverse",),
    "mediawiki": ("mediawiki",),
    "wordpress": ("wordpress",),
    "drupal": ("drupal",),
    "joomla": ("joomla",),
    "omeka": ("omeka",),
    "eprints": ("eprints",),
    "invenio": ("invenio",),
}
PLATFORM_ACCESS = {
    "ckan": ["api", "ckan"],
    "dspace": ["oai_pmh", "api"],
    "ojs": ["oai_pmh"],
    "dataverse": ["api", "oai_pmh"],
    "mediawiki": ["api"],
    "wordpress": ["api", "feed"],
    "eprints": ["oai_pmh"],
    "invenio": ["api", "oai_pmh"],
    "omeka": ["api"],
}


class AccessParams(Params):
    max_links: int = Field(default=50, description="Maximum number of links recorded per type.")
    min_text_chars: int = Field(default=200, description="Below this, a page may need JavaScript.")


class AccessProbe(Probe):
    """Detects access methods and barriers (login, paywall, bot challenge, JavaScript)."""

    name: ClassVar[str] = "access"
    provides: ClassVar[str] = "access"
    version: ClassVar[str] = "1.0.0"
    Params = AccessParams
    params: AccessParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        page = await ctx.require("page")
        meta = await ctx.require("html_meta")
        robots = await ctx.require("robots")
        declared = await ctx.require("declared")
        landing = await ctx.landing()
        document = await ctx.document()
        methods: set[str] = set()
        apis: list[str] = []
        bulk: list[str] = []
        git: list[str] = []
        feeds: list[str] = []
        oai: list[str] = []
        platform = None

        if robots is not None and not robots.is_error and robots.data.get("sitemaps"):
            methods.add("sitemap")
        if meta is not None and not meta.is_error:
            feeds = list(meta.data.get("feeds", []))
            generators = " ".join(meta.data.get("generator", [])).lower()
            for name, needles in PLATFORMS.items():
                if any(n in generators for n in needles):
                    platform = name
                    break
        if feeds:
            methods.add("feed")
        if landing is not None and landing.ok:
            methods.add("html" if landing.is_html else "file")
        if document is not None:
            for anchor in document.anchors:
                url = anchor.url
                if not url:
                    continue
                parts = urlsplit(url)
                host = parts.hostname or ""
                path = parts.path
                if _BULK.search(path) and url not in bulk:
                    bulk.append(url)
                elif (
                    any(host == h or host.endswith("." + h) for h in _GIT_HOSTS)
                    and path.count("/") >= 2
                    and url not in git
                ):
                    git.append(url)
                if _OAI.search(url) and url not in oai:
                    oai.append(url)
                elif (_API_PATH.search(path) or _API_TEXT.search(anchor.text or "")) and url not in apis:
                    apis.append(url)
            for link in document.links:
                rel = (link.get("rel") or "").lower()
                if any(r in rel.split() for r in ("service-desc", "api", "https://api.w.org/")):
                    href = document.absolute(link.get("href"))
                    if href and href not in apis:
                        apis.append(href)
        probable = sorted(set(PLATFORM_ACCESS.get(platform, [])) - methods) if platform else []
        has_claims = declared is not None and not declared.is_error and bool(declared.data.get("claims_from"))
        if has_claims and ctx.source.kind in ("dataset", "collection", "repository"):
            assert declared is not None
            methods.add("api")
            if declared.data.get("files"):
                methods.add("bulk_download")
        if bulk:
            methods.add("bulk_download")
        if apis:
            methods.add("api")
        if oai:
            methods.add("oai_pmh")
        if git:
            methods.add("git")

        body = landing.text()[:200_000] if landing is not None and landing.content else ""
        status = landing.status if landing is not None else 0
        login_required = bool(
            status == 401
            or (landing is not None and any(_LOGIN_PATH.search(u) for u in landing.redirects))
            or (
                document is not None
                and document.has_password_form
                and len(document.main_text()) < self.params.min_text_chars * 2
            )
        )
        captcha = bool(status in (403, 429, 503) and _CHALLENGE.search(body)) or bool(
            body and len(body) < 20_000 and _CHALLENGE.search(body[:5000])
        )
        paywall = bool(document is not None and _PAYWALL.search(document.visible_text()[:100_000]))
        # A page whose text is written by scripts needs a browser to be harvested, even
        # when this run could render it (the document is then the rendered page).
        render = ctx.render_state()
        js_required = bool(render and render.get("reason") == "application shell") or bool(
            document is not None
            and len(document.visible_text()) < self.params.min_text_chars
            and body.count("<script") >= 3
        )
        page_data = page.data if page is not None and not page.is_error else {}
        data: dict[str, Any] = {
            "methods": sorted(methods),
            "probable_methods": probable,
            "platform": platform,
            "apis": apis[: self.params.max_links],
            "oai_pmh": oai[: self.params.max_links],
            "bulk_downloads": bulk[: self.params.max_links],
            "git": git[: self.params.max_links],
            "feeds": feeds[: self.params.max_links],
            "login_required": login_required,
            "paywall": paywall,
            "captcha": captcha,
            "js_required": js_required,
            "rendered": bool(render and render.get("rendered")),
            "https": bool(page_data.get("https")),
            "status": status,
            "landing_error": (landing.error or f"HTTP {landing.status}")
            if landing is not None and not landing.ok
            else (None if landing is not None else "not fetched"),
            "response_ms": page_data.get("elapsed_ms"),
            "gated": bool(declared.data.get("gated")) if declared is not None and not declared.is_error else False,
        }
        derived = [e.id for e in (page, meta, robots, declared) if e is not None]
        return self.draft(
            ctx,
            data,
            artifacts=[ctx.landing_artifact],
            derived_from=derived,
            method="heuristic",
            confidence=0.8 if landing is not None and landing.ok else 0.4,
        )
