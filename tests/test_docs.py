"""Keep the documentation true: generated files are current and examples are valid."""

from __future__ import annotations

import importlib.util
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from source_discovery.config.loader import load_profile
from source_discovery.core.yamlio import safe_dump, safe_load
from source_discovery.pipeline import Pipeline
from source_discovery.rules.conditions import compile_condition
from source_discovery.rules.context import CONTEXT_NAMES

ROOT = Path(__file__).resolve().parent.parent
DOCUMENTS = sorted(
    [ROOT / "README.md", *ROOT.glob("README.*.md"), *(ROOT / "docs").glob("*.md"), *(ROOT / "examples").rglob("*.md")]
)
SECTIONS = {"discovery", "verification", "classification", "prioritization", "reporting", "evidence", "http"}
PROFILE_KEYS = SECTIONS | {"extends", "profile", "vars", "workspace", "data", "plugins"}
FRAGMENT_LISTS = [
    ("verification", "criteria"),
    ("discovery", "discoverers"),
    ("verification", "probes"),
    ("classification", "classifiers"),
    ("reporting", "reporters"),
]
_BLOCK = re.compile(r"^```ya?ml\n(.*?)^```", re.MULTILINE | re.DOTALL)
_CODE = re.compile(r"^```.*?^```|`[^`\n]*`", re.MULTILINE | re.DOTALL)


def load_generator() -> Any:
    spec = importlib.util.spec_from_file_location("gen_plugin_reference", ROOT / "scripts" / "gen_plugin_reference.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plugin_reference_is_current() -> None:
    expected = load_generator().generate()
    current = (ROOT / "docs" / "plugin-reference.md").read_text(encoding="utf-8")
    assert current == expected, "docs/plugin-reference.md is stale: run python scripts/gen_plugin_reference.py"


def yaml_blocks() -> Iterator[Any]:
    for document in DOCUMENTS:
        text = document.read_text(encoding="utf-8")
        for match in _BLOCK.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            name = f"{document.relative_to(ROOT)}:{line}"
            yield pytest.param(document, match.group(1), id=name)


def example_plugins(document: Path) -> dict[str, Any] | None:
    """The ``plugins`` section that loads the example package a document belongs to."""
    try:
        package = document.relative_to(ROOT / "examples" / "plugins").parts[0]
    except ValueError:
        return None
    src = ROOT / "examples" / "plugins" / package / "src"
    modules = sorted(p.name for p in src.iterdir() if (p / "__init__.py").is_file())
    return {"paths": [str(src)], "modules": modules}


def validate(data: dict[str, Any], directory: Path, plugins: dict[str, Any] | None = None) -> list[str]:
    data = dict(data)
    data.setdefault("extends", "default")
    if plugins:
        data["plugins"] = plugins
    (directory / "seeds.txt").write_text("https://example.org/\n", encoding="utf-8")
    path = directory / "profile.yaml"
    path.write_text(safe_dump(data), encoding="utf-8")
    pipeline = Pipeline(load_profile(str(path)), workspace=directory / "ws")
    try:
        return pipeline.validate()
    finally:
        pipeline.close()


@pytest.mark.parametrize(("document", "block"), list(yaml_blocks()))
def test_yaml_examples(document: Path, block: str, tmp_path: Path) -> None:
    """Every YAML example parses; profiles and plugin lists also validate."""
    data = safe_load(block)
    plugins = example_plugins(document)
    if isinstance(data, dict) and data and set(data) <= PROFILE_KEYS and set(data) & SECTIONS:
        if "plugins" in data or "data" in data:
            return  # refers to modules / files that only exist in the reader's project
        assert validate(data, tmp_path, plugins) == []
    elif isinstance(data, list) and data and all(isinstance(i, dict) and ("id" in i or "plugin" in i) for i in data):
        problems: dict[str, list[str]] = {}
        for section, key in FRAGMENT_LISTS:
            problems[f"{section}.{key}"] = validate({section: {key: data}}, tmp_path, plugins)
            if not problems[f"{section}.{key}"]:
                return
        pytest.fail(f"fragment is not valid in any plugin list: {problems}")
    elif isinstance(data, dict) and set(data) == {"when"}:
        compile_condition(data["when"], allowed_names=CONTEXT_NAMES)
    elif isinstance(data, dict) and set(data) == {"adjustments"}:
        assert validate({"prioritization": {"prioritizer": {"params": data}}}, tmp_path, plugins) == []


def test_documents_link_to_existing_files() -> None:
    link = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")
    missing = []
    for document in DOCUMENTS:
        prose = _CODE.sub("", document.read_text(encoding="utf-8"))
        for target in link.findall(prose):
            if "://" in target or target.startswith("mailto:"):
                continue
            if not (document.parent / target).exists():
                missing.append(f"{document.relative_to(ROOT)} → {target}")
    assert missing == []
