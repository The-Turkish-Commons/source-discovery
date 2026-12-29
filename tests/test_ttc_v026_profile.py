"""The Turkish Commons run for v0.2.6 (examples/profiles/turkish-commons/ttc-v026.yaml)."""

from __future__ import annotations

import sys
from pathlib import Path

from source_discovery.config.loader import load_profile

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / "examples" / "profiles" / "turkish-commons"
PROFILE = PROFILES / "ttc-v026.yaml"
sys.path.insert(0, str(ROOT / "scripts"))

import collect_qualified as cq  # noqa: E402

SPLITS = ["zenodo_ttc_2025", "zenodo_ttc_2024", "zenodo_ttc_2022", "zenodo_ttc_2021", "zenodo_ttc_untagged"]
LICENCES = ["cc-by-4.0", "cc-by-sa-4.0", "cc0-1.0", "cc-by-3.0", "cc-by-sa-3.0"]


def enabled() -> dict[str, dict]:  # type: ignore[type-arg]
    profile = load_profile(PROFILE).profile
    return {d.instance_id: dict(d.params) for d in profile.discovery.discoverers if d.enabled}


def test_it_discovers_all_of_zenodo_in_parts_and_doaj(tmp_path: Path) -> None:
    settings = cq.build_settings(cq.parse_args(["-p", str(PROFILE), "-w", str(tmp_path / "ws")]))
    assert settings.waves == [[*SPLITS, "doaj_turkish"]]
    assert set(enabled()) == {*SPLITS, "doaj_turkish"}


def test_each_part_asks_for_the_licences_ttc_takes_and_stays_under_zenodos_window() -> None:
    found = enabled()
    for name in SPLITS:
        params = found[name]
        query = " ".join(params["query"].split())
        assert all(f"metadata.rights.id:{licence}" in query for licence in LICENCES), name
        assert params["resource_type"] == "publication"
        assert params["max_results"] <= 10_000  # Zenodo answers at most 10,000 hits per search
        assert params["min_size_bytes"] == 102400


def test_the_years_do_not_overlap_and_leave_no_gap() -> None:
    queries = {name: " ".join(enabled()[name]["query"].split()) for name in SPLITS[:4]}
    assert "publication_date:[2025-01-01 TO *]" in queries["zenodo_ttc_2025"]
    assert "publication_date:[2024-01-01 TO 2024-12-31]" in queries["zenodo_ttc_2024"]
    assert "publication_date:[2022-01-01 TO 2023-12-31]" in queries["zenodo_ttc_2022"]
    assert "NOT publication_date:[2022-01-01 TO *]" in queries["zenodo_ttc_2021"]  # and undated records
    assert all(q.startswith("language:tur AND ") for q in queries.values())


def test_untagged_records_are_found_by_turkish_words_only() -> None:
    query = " ".join(enabled()["zenodo_ttc_untagged"]["query"].split())
    assert query.startswith("NOT _exists_:metadata.languages AND title:(")
    words = query.split("title:(", 1)[1].split(")", 1)[0].split(" OR ")
    assert "üzerine" in words
    assert "incelenmesi" in words
    assert not {"ve", "bir", "va"} & set(words)  # also Uzbek and Vietnamese titles


def test_it_judges_as_the_ttc_policy_profile_does() -> None:
    def licence(path: Path) -> dict:  # type: ignore[type-arg]
        (criterion,) = [c for c in load_profile(path).profile.verification.criteria if c.id == "license"]
        return dict(criterion.params)

    assert licence(PROFILE) == licence(PROFILES / "ttc-policy.yaml")


def test_it_leaves_room_for_ttcs_own_capture_from_zenodo() -> None:
    http = load_profile(PROFILE).profile.http
    # 30 requests a minute without a token: 60 / 3 = 20 here, 6 for TTC's capture (one per 10 s).
    assert 60 / http.host_delays["zenodo.org"] + 6 <= 30
    faster = load_profile(PROFILE, overrides=['http.host_delays={"zenodo.org": 2}']).profile.http
    assert faster.host_delays == {"zenodo.org": 2.0}
