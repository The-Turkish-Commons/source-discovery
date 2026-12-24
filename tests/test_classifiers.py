from __future__ import annotations

from source_discovery.classification.base import ClassifierContext
from source_discovery.core.plugin import PluginKind
from tests.helpers import KB, evidence, label, license_entry, plugin, result, source


def classify(
    name: str,
    params: dict[str, object] | None = None,
    *,
    uri: str = "https://example.org/",
    kind: str = "website",
    labels: dict[str, object] | None = None,
    results: dict[str, object] | None = None,
    **data: dict[str, object],
) -> dict[str, object]:
    src = source(uri, kind=kind)
    ctx = ClassifierContext(
        source=src,
        evidence={k: evidence(k, v, source_id=src.id) for k, v in data.items()},
        results=results or {},
        labels=labels or {},
        knowledge=KB,
    )  # type: ignore[arg-type]
    classifier = plugin(PluginKind.CLASSIFIER, name, params)
    return {lab.name: lab.value for lab in classifier.classify(ctx)}  # type: ignore[attr-defined]


def test_domain_category() -> None:
    assert classify("domain_category", uri="https://www.mevzuat.gov.tr/")["domain_category"] == "government"
    assert classify("domain_category", uri="https://cs.example.edu/")["domain_category"] == "academic"
    assert classify("domain_category", uri="https://tr.wikipedia.org/")["domain_category"] == "encyclopedia"
    assert classify("domain_category", uri="https://dergipark.org.tr/")["tld"] == "tr"


def test_domain_category_extra() -> None:
    labels = classify(
        "domain_category", {"extra_categories": {"local_gov": ["*.bel.tr"]}}, uri="https://www.ibb.bel.tr/"
    )
    assert labels["domain_category"] == "local_gov"


def test_license_family() -> None:
    labels = classify("license_family", license={"primary": license_entry("CC-BY-SA-4.0")})
    assert labels["license"] == "CC-BY-SA-4.0"
    assert labels["license_family"] == "copyleft"
    assert 0.8 <= labels["openness"] < 1.0  # share-alike is slightly less open than CC BY


def test_site_type() -> None:
    labels = classify("site_type", html_meta={"generator": ["WordPress 6.5"], "jsonld_types": []}, page={"headers": {}})
    assert labels["platform"] == "wordpress"
    labels = classify("site_type", uri="https://data.example.org/dataset/abc", kind="dataset")
    assert labels["site_type"] in ("dataset", "data_portal")


def test_rules_classifier() -> None:
    params = {
        "rules": [
            {"label": "sector", "value": "kamu", "when": "host_in(source.host, ['gov.tr', 'bel.tr'])"},
            {"label": "sector", "value": "akademik", "when": "host_in(source.host, ['edu.tr'])"},
            {"label": "needs_legal_review", "when": "criteria.usage_rights.status == 'warn'"},
            {
                "label": "size_class",
                "value_expr": "'large' if evidence.volume.estimated_pages > 1000 else 'small'",
                "when": "exists(evidence.volume.estimated_pages)",
            },
        ],
        "mode": "all",
    }
    labels = classify(
        "rules",
        params,
        uri="https://www.ibb.bel.tr/",
        results={"usage_rights": result("usage_rights", "warn")},
        volume={"estimated_pages": 5000},
    )
    assert labels == {"sector": "kamu", "needs_legal_review": True, "size_class": "large"}
    first = classify("rules", {**params, "mode": "first"}, uri="https://www.ibb.bel.tr/")
    assert first == {"sector": "kamu"}


def test_rules_see_earlier_labels() -> None:
    params = {"rules": [{"label": "priority_review", "when": "labels.sector == 'kamu'"}]}
    labels = classify("rules", params, labels={"sector": label("sector", "kamu")})
    assert labels == {"priority_review": True}
