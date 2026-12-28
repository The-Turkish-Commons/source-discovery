"""The Turkish Commons profile under TTC's own content policy (examples/profiles/turkish-commons/ttc-policy.yaml)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from source_discovery.config.loader import load_profile
from source_discovery.core.models import Status
from source_discovery.core.plugin import PluginKind
from tests.helpers import criterion_ctx, license_entry, plugin, source

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "examples" / "profiles" / "turkish-commons" / "ttc-policy.yaml"
sys.path.insert(0, str(ROOT / "scripts"))

import collect_qualified as cq  # noqa: E402


def licence_params() -> dict[str, Any]:
    profile = load_profile(PROFILE).profile
    (criterion,) = [c for c in profile.verification.criteria if c.id == "license"]
    return dict(criterion.params)


def judge(uri: str, kind: str, licence: str, *, method: str = "declared", **metadata: Any) -> Any:
    criterion = plugin(PluginKind.CRITERION, "license", licence_params())
    entry = license_entry(licence, method=method, confidence=0.85)
    ctx = criterion_ctx(source(uri, kind, **metadata), license={"primary": entry, "candidates": [entry]})
    return criterion.evaluate(ctx)  # type: ignore[attr-defined]


def test_it_discovers_only_its_own_routes(tmp_path: Path) -> None:
    settings = cq.build_settings(cq.parse_args(["-p", str(PROFILE), "-w", str(tmp_path / "ws")]))
    assert settings.waves == [["zenodo_ttc_publications", "doaj_turkish"]]
    assert settings.gates == ["availability", "robots", "ai_optout", "license", "usage_rights", "language"]


@pytest.mark.parametrize("licence", ["CC-BY-4.0", "CC-BY-SA-4.0", "CC0-1.0", "CC-BY-3.0"])
def test_a_publication_under_a_licence_ttc_takes_counts(licence: str) -> None:
    assert judge("https://zenodo.org/records/1", "document", licence).status == Status.PASS


@pytest.mark.parametrize("licence", ["MIT", "Apache-2.0", "GFDL-1.3-or-later", "CC-PDM-1.0", "CC-BY-1.0"])
def test_other_open_licences_go_to_review(licence: str) -> None:
    assert judge("https://zenodo.org/records/1", "document", licence).status == Status.WARN


def test_restricted_licences_still_fail() -> None:
    assert judge("https://zenodo.org/records/1", "document", "CC-BY-NC-4.0").status in (Status.WARN, Status.FAIL)


def test_a_dataset_goes_to_review() -> None:
    outcome = judge("https://huggingface.co/datasets/org/name", "dataset", "CC-BY-4.0")
    assert outcome.status == Status.WARN
    assert outcome.details["exception"] == "ttc_dataset_texts"


def test_a_website_waits_for_the_domain_review_but_a_doaj_journal_counts() -> None:
    site = judge("https://example.org.tr/", "website", "CC-BY-4.0", method="rel_license")
    assert site.status == Status.WARN
    assert site.details["exception"] == "ttc_web_domain_review"
    journal = judge(
        "https://dergi.example.edu.tr/", "website", "CC-BY-4.0", method="rel_license", claims={"doaj_turkish": {}}
    )
    assert journal.status == Status.PASS


def test_dergipark_and_sources_ttc_already_takes_go_to_review() -> None:
    claims = {"doaj_turkish": {}}
    dergipark = judge("https://dergipark.org.tr/tr/pub/x", "website", "CC-BY-4.0", claims=claims)
    assert dergipark.details["exception"] == "ttc_no_dergipark"
    known = judge("https://zemindergi.com/", "website", "CC-BY-4.0", claims=claims)
    assert known.status == Status.WARN
    assert known.details["exception"] == "ttc_already_a_source"
