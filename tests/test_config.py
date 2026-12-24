from __future__ import annotations

import sys
from pathlib import Path

import pytest

from source_discovery.config.loader import (
    apply_overrides,
    deep_merge,
    expand_env,
    list_profiles,
    load_profile,
    profile_json_schema,
)
from source_discovery.config.schema import parse_duration, parse_size
from source_discovery.core.errors import ConfigError

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_PROFILE = ROOT / "examples" / "profiles" / "turkish-commons" / "profile.yaml"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1KB", 1000), ("1 KiB", 1024), ("2MB", 2_000_000), ("1.5GiB", int(1.5 * 1024**3)), (42, 42), ("512", 512)],
)
def test_parse_size(value: object, expected: int) -> None:
    assert parse_size(value) == expected


@pytest.mark.parametrize(("value", "expected"), [("30s", 30), ("2m", 120), ("1h", 3600), ("7d", 604800), (5, 5)])
def test_parse_duration(value: object, expected: float) -> None:
    assert parse_duration(value) == expected


@pytest.mark.parametrize("value", ["lots", "-1KB", "1XB", -5, True, "nanKB"])
def test_parse_size_invalid(value: object) -> None:
    with pytest.raises(ValueError):
        parse_size(value)


@pytest.mark.parametrize("value", ["soon", "-3d", -1, "xh"])
def test_parse_duration_invalid(value: object) -> None:
    with pytest.raises(ValueError):
        parse_duration(value)


class TestMerge:
    def test_plugin_lists_merge_by_id(self) -> None:
        base = {"criteria": [{"id": "a", "weight": 1, "params": {"x": 1}}, {"id": "b"}]}
        override = {"criteria": [{"id": "a", "params": {"y": 2}}, {"id": "c"}, {"id": "b", "remove": True}]}
        merged = deep_merge(base, override)
        assert merged["criteria"] == [{"id": "a", "weight": 1, "params": {"x": 1, "y": 2}}, {"id": "c"}]

    def test_plain_lists_are_replaced_and_plus_appends(self) -> None:
        assert deep_merge({"a": [1, 2]}, {"a": [3]}) == {"a": [3]}
        assert deep_merge({"a": [1, 2]}, {"a+": [3]}) == {"a": [1, 2, 3]}

    def test_env_expansion(self) -> None:
        env = {"NAME": "x"}
        assert expand_env({"a": "${NAME}", "b": ["${MISSING:-d}"], "c": "$${NAME}"}, env) == {
            "a": "x",
            "b": ["d"],
            "c": "${NAME}",
        }
        with pytest.raises(ConfigError, match="MISSING"):
            expand_env("${MISSING}", env)

    def test_overrides(self) -> None:
        data = {"criteria": [{"id": "license", "params": {"min_confidence": 0.5}}], "http": {"timeout": 20}}
        # (apply_overrides works on raw dictionaries; the nesting does not need to match a profile)
        result = apply_overrides(
            data,
            [
                "criteria.license.params.min_confidence=0.8",
                "http.timeout=5",
                "criteria.new.plugin=rule",
                "vars.languages=[tr, en]",
            ],
        )
        assert result["criteria"][0]["params"]["min_confidence"] == 0.8
        assert result["criteria"][1] == {"id": "new", "plugin": "rule"}
        assert result["http"]["timeout"] == 5
        assert result["vars"]["languages"] == ["tr", "en"]
        with pytest.raises(ConfigError):
            apply_overrides(data, ["no-equals-sign"])


class TestProfiles:
    @pytest.mark.parametrize("name", ["default", "open-data", "ai-training"])
    def test_builtin_profiles_load(self, name: str) -> None:
        loaded = load_profile(name)
        assert loaded.profile.name == name
        assert loaded.digest
        assert loaded.profile.enabled_criteria()

    def test_example_profile_loads(self) -> None:
        loaded = load_profile(EXAMPLE_PROFILE)
        profile = loaded.profile
        assert profile.name == "turkish-commons"
        ids = [c.instance_id for c in profile.enabled_criteria()]
        assert {"language", "official_works", "ai_optout", "license", "usage_rights"} <= set(ids)
        assert profile.vars["languages"] == ["tr"]
        assert "language" in profile.prioritization.prioritizer.params["gates"]
        # ai-training settings are inherited
        assert profile.http.per_host_delay == 2.0

    def test_contact_comes_from_environment_only(self) -> None:
        assert load_profile(EXAMPLE_PROFILE, env={}).profile.http.contact in ("", None)
        assert load_profile(EXAMPLE_PROFILE, env={"SD_CONTACT": "ops@example.org"}).profile.http.contact == (
            "ops@example.org"
        )

    def test_in_memory_profile_with_extends(self) -> None:
        loaded = load_profile(
            data={
                "extends": "default",
                "profile": {"name": "inline"},
                "verification": {
                    "criteria": [
                        {"id": "volume", "enabled": False},
                        {"id": "own", "plugin": "rule", "params": {"fail_when": "source.tld == 'xyz'"}},
                    ]
                },
            }
        )
        ids = [c.instance_id for c in loaded.profile.enabled_criteria()]
        assert "volume" not in ids
        assert "own" in ids

    def test_cycles_are_detected(self, tmp_path: Path) -> None:
        (tmp_path / "a.yaml").write_text("extends: b.yaml\nprofile: {name: a}\n")
        (tmp_path / "b.yaml").write_text("extends: a.yaml\nprofile: {name: b}\n")
        with pytest.raises(ConfigError, match="cycle"):
            load_profile(tmp_path / "a.yaml")

    def test_unknown_keys_are_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.yaml"
        path.write_text("profile: {name: bad}\nhttp: {timeoutt: 3}\n")
        with pytest.raises(ConfigError, match="timeoutt"):
            load_profile(path)

    def test_missing_profile(self) -> None:
        with pytest.raises(ConfigError):
            load_profile("does-not-exist")

    def test_list_profiles(self) -> None:
        names = {p["name"] for p in list_profiles()}
        assert {"default", "open-data", "ai-training"} <= names

    def test_json_schema(self) -> None:
        schema = profile_json_schema()
        assert "properties" in schema
        assert "verification" in schema["properties"]
        assert "CriterionConfig" in schema["$defs"]

    def test_digest_changes_with_configuration(self) -> None:
        assert load_profile("default").digest != load_profile("default", overrides=["http.timeout=3"]).digest


@pytest.mark.skipif(tomllib is None, reason="tomllib requires Python 3.11+")
def test_entry_points_match_builtin_map() -> None:
    from source_discovery.core.plugin import PluginKind
    from source_discovery.plugins import BUILTIN_PLUGINS

    assert tomllib is not None
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    entry_points = pyproject["project"]["entry-points"]
    assert set(BUILTIN_PLUGINS) == {kind.value for kind in PluginKind}
    for kind, plugins in BUILTIN_PLUGINS.items():
        assert entry_points[PluginKind(kind).group] == plugins, kind
