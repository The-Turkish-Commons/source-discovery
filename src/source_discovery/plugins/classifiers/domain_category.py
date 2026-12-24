"""Domain category classifier: government, academic, media, NGO … from host patterns."""

from __future__ import annotations

import re
from typing import ClassVar

from pydantic import Field

from source_discovery.classification.base import Classifier, ClassifierContext
from source_discovery.core.models import Label
from source_discovery.core.plugin import Params
from source_discovery.core.urls import host_matches

DEFAULT_CATEGORIES: dict[str, list[str]] = {
    "government": [
        "re:(^|\\.)gov(\\.[a-z]{2})?$",
        "re:(^|\\.)gouv\\.[a-z]{2}$",
        "re:(^|\\.)gob\\.[a-z]{2}$",
        "re:(^|\\.)go\\.[a-z]{2}$",
        "re:(^|\\.)gv\\.[a-z]{2}$",
        "re:(^|\\.)government\\.[a-z]{2}$",
        "bel.tr",
        "tbmm.gov.tr",
        "europa.eu",
        "admin.ch",
        "bund.de",
        "gc.ca",
        "mil",
    ],
    "academic": [
        "re:(^|\\.)edu(\\.[a-z]{2})?$",
        "re:(^|\\.)ac\\.[a-z]{2}$",
        "re:(^|\\.)uni-[a-z\\-]+\\.de$",
        "arxiv.org",
        "zenodo.org",
        "openalex.org",
        "doaj.org",
        "dergipark.org.tr",
        "hal.science",
        "re:(^|\\.)univ(ersity|ersite|ersitesi)?[a-z\\-]*\\.[a-z.]+$",
    ],
    "library_archive": [
        "archive.org",
        "europeana.eu",
        "loc.gov",
        "bl.uk",
        "bnf.fr",
        "dnb.de",
        "mkutup.gov.tr",
        "re:(^|\\.)(library|kutuphane|bibliothek|biblioteca|archives?|arsiv)[a-z\\-]*\\.",
    ],
    "open_data": [
        "data.gov",
        "data.europa.eu",
        "data.gov.uk",
        "data.gouv.fr",
        "govdata.de",
        "re:(^|\\.)(open)?data\\.[a-z.]+$",
        "re:(^|\\.)acikveri\\.[a-z.]+$",
        "huggingface.co",
        "kaggle.com",
    ],
    "encyclopedia": [
        "wikipedia.org",
        "wikimedia.org",
        "wikidata.org",
        "wikisource.org",
        "wiktionary.org",
        "wikibooks.org",
        "wikiquote.org",
        "wikinews.org",
    ],
    "code": ["github.com", "gitlab.com", "codeberg.org", "bitbucket.org", "sourceforge.net"],
    "nonprofit": ["re:(^|\\.)org\\.[a-z]{2}$", "re:\\.ngo$", "re:\\.ong$"],
    "social": [
        "facebook.com",
        "twitter.com",
        "x.com",
        "instagram.com",
        "tiktok.com",
        "youtube.com",
        "linkedin.com",
        "reddit.com",
        "pinterest.com",
        "t.me",
        "vk.com",
        "eksisozluk.com",
    ],
    "media": [
        "re:(^|\\.)(news|haber|gazete|times|post|tribune|journal)[a-z\\-]*\\.",
        "bbc.co.uk",
        "bbc.com",
        "reuters.com",
        "apnews.com",
        "aa.com.tr",
        "trt.net.tr",
    ],
    "commercial": ["re:(^|\\.)com\\.[a-z]{2}$", "re:\\.(com|shop|store|biz)$"],
}


def _matches(host: str, pattern: str) -> bool:
    if pattern.startswith("re:"):
        return re.search(pattern[3:], host) is not None
    return host_matches(host, pattern)


class DomainCategoryParams(Params):
    categories: dict[str, list[str]] = Field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_CATEGORIES.items()},
        description="Category → host patterns, checked in order. 're:' prefixes a regular expression.",
    )
    extra_categories: dict[str, list[str]] = Field(
        default_factory=dict, description="Checked before the defaults; use to add or override categories."
    )
    default: str = "other"


class DomainCategoryClassifier(Classifier):
    """Labels ``domain_category`` and ``tld`` from the source host."""

    name: ClassVar[str] = "domain_category"
    version: ClassVar[str] = "1.0.0"
    Params = DomainCategoryParams
    params: DomainCategoryParams

    def classify(self, ctx: ClassifierContext) -> list[Label]:
        host = ctx.source.host
        tld = host.rsplit(".", 1)[-1] if "." in host else host
        labels = [self.label("tld", tld, reason=host)]
        categories = {
            **self.params.extra_categories,
            **{k: v for k, v in self.params.categories.items() if k not in self.params.extra_categories},
        }
        for category, patterns in categories.items():
            for pattern in patterns:
                if _matches(host, pattern):
                    labels.append(
                        self.label("domain_category", category, confidence=0.8, reason=f"{host} matches {pattern}")
                    )
                    return labels
        labels.append(self.label("domain_category", self.params.default, confidence=0.3, reason="no pattern matched"))
        return labels
