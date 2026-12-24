"""Site type classifier: platform and type (blog, news, wiki, forum, repository …)."""

from __future__ import annotations

import re
from typing import ClassVar

from pydantic import Field

from source_discovery.classification.base import Classifier, ClassifierContext
from source_discovery.core.models import Label
from source_discovery.core.plugin import Params
from source_discovery.core.urls import path_and_query

JSONLD_TYPES = {
    "NewsArticle": "news",
    "NewsMediaOrganization": "news",
    "BlogPosting": "blog",
    "Blog": "blog",
    "Dataset": "dataset",
    "DataCatalog": "data_catalog",
    "ScholarlyArticle": "academic",
    "Periodical": "academic",
    "Book": "books",
    "DiscussionForumPosting": "forum",
    "QAPage": "forum",
    "GovernmentOrganization": "government",
    "Product": "shop",
    "Store": "shop",
    "Recipe": "recipes",
    "CollegeOrUniversity": "academic",
    "Library": "library",
    "Course": "education",
}
GENERATORS = {
    "wordpress": ("wordpress", None),
    "blogger": ("blogger", "blog"),
    "ghost": ("ghost", "blog"),
    "medium": ("medium", "blog"),
    "mediawiki": ("mediawiki", "wiki"),
    "dokuwiki": ("dokuwiki", "wiki"),
    "ckan": ("ckan", "data_catalog"),
    "dspace": ("dspace", "repository"),
    "eprints": ("eprints", "repository"),
    "open journal systems": ("ojs", "academic"),
    "drupal": ("drupal", None),
    "joomla": ("joomla", None),
    "phpbb": ("phpbb", "forum"),
    "discourse": ("discourse", "forum"),
    "xenforo": ("xenforo", "forum"),
    "vbulletin": ("vbulletin", "forum"),
    "omeka": ("omeka", "library"),
    "hugo": ("hugo", None),
    "jekyll": ("jekyll", None),
    "shopify": ("shopify", "shop"),
    "woocommerce": ("woocommerce", "shop"),
    "magento": ("magento", "shop"),
    "docusaurus": ("docusaurus", "documentation"),
    "sphinx": ("sphinx", "documentation"),
    "mkdocs": ("mkdocs", "documentation"),
}
URL_PATTERNS = [
    (r"(^|\.)wiki|/wiki/", "wiki"),
    (r"(^|\.)blog|/blog(/|$)", "blog"),
    (r"(^|\.)forum|/forums?(/|$)|/konu/", "forum"),
    (r"(^|\.)(news|haber)|/(news|haberler?)(/|$)", "news"),
    (r"(^|\.)(docs?|documentation)\.|/docs?(/|$)", "documentation"),
    (r"(^|\.)(dergi|journal)|/(journal|dergi)(/|$)", "academic"),
    (r"(^|\.)(shop|store|magaza)\.", "shop"),
]


class SiteTypeParams(Params):
    url_patterns: list[tuple[str, str]] = Field(default_factory=lambda: list(URL_PATTERNS))


class SiteTypeClassifier(Classifier):
    """Infers ``site_type`` and ``platform`` from generator meta, JSON-LD and the URL."""

    name: ClassVar[str] = "site_type"
    version: ClassVar[str] = "1.0.0"
    Params = SiteTypeParams
    params: SiteTypeParams

    def classify(self, ctx: ClassifierContext) -> list[Label]:
        labels: list[Label] = []
        site_type: tuple[str, float, str] | None = None
        meta = ctx.data("html_meta") or {}
        access = ctx.data("access") or {}
        generators = " ".join(meta.get("generator", [])).lower()
        platform = access.get("platform")
        for needle, (name, kind) in GENERATORS.items():
            if needle in generators:
                platform = platform or name
                if kind and site_type is None:
                    site_type = (kind, 0.8, f"generator: {name}")
                break
        if platform:
            labels.append(self.label("platform", platform, confidence=0.8, reason="generator / access probe"))
        if site_type is None:
            for jsonld_type in meta.get("jsonld_types", []):
                if jsonld_type in JSONLD_TYPES:
                    site_type = (JSONLD_TYPES[jsonld_type], 0.7, f"JSON-LD @type {jsonld_type}")
                    break
        if site_type is None and ctx.source.kind in ("dataset", "repository", "api", "feed", "file"):
            site_type = (ctx.source.kind, 0.9, "source kind")
        if site_type is None:
            target = ctx.source.host + path_and_query(ctx.source.uri)
            for pattern, kind in self.params.url_patterns:
                if re.search(pattern, target, re.IGNORECASE):
                    site_type = (kind, 0.5, f"URL matches {pattern}")
                    break
        if site_type is not None:
            labels.append(self.label("site_type", site_type[0], confidence=site_type[1], reason=site_type[2]))
        return labels
