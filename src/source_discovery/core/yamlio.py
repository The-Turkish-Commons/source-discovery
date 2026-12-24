"""YAML loading with YAML 1.2 boolean semantics.

PyYAML implements YAML 1.1, where ``no``, ``yes``, ``on`` and ``off`` are booleans.
That silently turns the Norwegian language code ``no`` or the French stop word
``on`` into booleans, so Source Discovery only accepts ``true``/``false``.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

__all__ = ["YamlError", "safe_dump", "safe_load"]

YamlError = yaml.YAMLError


class _Loader(yaml.SafeLoader):
    """Safe loader that only resolves ``true``/``false`` as booleans."""


_Loader.yaml_implicit_resolvers = {
    key: [item for item in resolvers if item[0] != "tag:yaml.org,2002:bool"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)


def safe_load(text: str | bytes) -> Any:
    return yaml.load(text, Loader=_Loader)


def safe_dump(data: Any) -> str:
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
