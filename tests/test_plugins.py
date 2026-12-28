from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest

from source_discovery.core.errors import PluginError
from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.plugin import Params, PluginEnv, PluginKind, PluginRegistry
from source_discovery.plugins import BUILTIN_PLUGINS
from source_discovery.verification.base import Criterion, CriterionContext


def test_every_builtin_plugin_resolves() -> None:
    registry = PluginRegistry()
    for kind_name, plugins in BUILTIN_PLUGINS.items():
        kind = PluginKind(kind_name)
        for name in plugins:
            cls = registry.resolve(kind, name)
            assert cls.name == name
            assert cls.kind is kind
            info = cls.describe()
            assert info["name"] == name
            assert info["description"], f"{name} needs a description"
    assert registry.load_errors == []


def test_every_builtin_plugin_instantiates_with_defaults(tmp_path: Path) -> None:
    registry = PluginRegistry()
    env = PluginEnv(knowledge=KnowledgeBase.builtin(), vars={}, profile_name="t", workspace=tmp_path)
    skip = {("evidence_store", "local")}
    needs_params = {
        ("discoverer", "json_api"),
        ("discoverer", "oai_pmh"),
        ("discoverer", "searxng"),
        ("discoverer", "ckan"),
        ("discoverer", "internet_archive"),
        ("discoverer", "dataset_search"),
        ("discoverer", "dataset_scan"),
        ("criterion", "rule"),
    }
    for kind_name, plugins in BUILTIN_PLUGINS.items():
        for name in plugins:
            if (kind_name, name) in skip or (kind_name, name) in needs_params:
                continue
            registry.create(PluginKind(kind_name), name, {}, env=env)


def test_invalid_params_raise_plugin_error(tmp_path: Path) -> None:
    registry = PluginRegistry()
    env = PluginEnv(knowledge=KnowledgeBase.builtin(), vars={}, profile_name="t", workspace=tmp_path)
    with pytest.raises(PluginError):
        registry.create(PluginKind.CRITERION, "language", {"min_share": "lots"}, env=env)
    with pytest.raises(PluginError):
        registry.create(PluginKind.CRITERION, "language", {"no_such_param": 1}, env=env)


def test_unknown_plugin_lists_alternatives() -> None:
    with pytest.raises(PluginError, match="available"):
        PluginRegistry().resolve(PluginKind.CRITERION, "nope")


class EchoParams(Params):
    status: str = "pass"


class EchoCriterion(Criterion):
    name = "echo"
    description = "Test criterion that returns a fixed status."
    Params = EchoParams
    requires: ClassVar[tuple[str, ...]] = ()

    def evaluate(self, ctx: CriterionContext):  # type: ignore[no-untyped-def]
        return self.result(self.params.status, score=1.0, message="echo")


def test_custom_registration_and_duplicates() -> None:
    registry = PluginRegistry()
    registry.register(EchoCriterion)
    assert registry.resolve(PluginKind.CRITERION, "echo") is EchoCriterion

    class Other(EchoCriterion):
        pass

    with pytest.raises(PluginError, match="already registered"):
        registry.register(Other, name="echo")


def test_module_references_can_be_disabled() -> None:
    registry = PluginRegistry()
    ref = "tests.test_plugins:EchoCriterion"
    assert registry.resolve(PluginKind.CRITERION, ref) is EchoCriterion
    registry.allow_module_refs = False
    with pytest.raises(PluginError, match="disabled"):
        registry.resolve(PluginKind.CRITERION, ref)


def test_module_reference_kind_is_checked() -> None:
    with pytest.raises(PluginError, match="not a probe"):
        PluginRegistry().resolve(PluginKind.PROBE, "tests.test_plugins:EchoCriterion")
