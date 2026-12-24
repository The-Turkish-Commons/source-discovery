"""Knowledge bases (licences, AI agents, stop-words, public suffixes).

Built-in data ships as YAML inside the package. Profiles extend or replace it through
the ``data`` section, so signals and vocabularies can be updated without code changes.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from source_discovery.core.errors import ConfigError
from source_discovery.core.licenses import LicenseKB
from source_discovery.core.text import normalize_token
from source_discovery.core.urls import DEFAULT_MULTI_LABEL_SUFFIXES
from source_discovery.core.yamlio import YamlError, safe_load

__all__ = ["AgentCatalog", "AgentDef", "KnowledgeBase", "load_builtin_yaml", "product_token"]


def load_builtin_yaml(name: str) -> Any:
    """Load ``source_discovery/data/<name>`` from the installed package."""
    resource = resources.files("source_discovery").joinpath("data").joinpath(name)
    return safe_load(resource.read_text(encoding="utf-8"))


def _load_document(item: str | Mapping[str, Any] | Path) -> Any:
    if isinstance(item, Mapping):
        return item
    path = Path(item).expanduser()
    if not path.is_file():
        raise ConfigError(f"knowledge base file not found: {path}")
    try:
        return safe_load(path.read_text(encoding="utf-8")) or {}
    except YamlError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc


_TOKEN_RE = re.compile(r"[A-Za-z_\-]+")


def product_token(value: str) -> str:
    """Return the robots.txt product token of a user-agent string (lower case).

    RFC 9309 product tokens consist of letters, ``_`` and ``-``; anything after the
    first other character (``/2.1``, a space …) is ignored, as Google does.
    """
    value = value.strip()
    if value == "*":
        return "*"
    match = _TOKEN_RE.match(value)
    return match.group(0).lower() if match else value.lower()


@dataclass
class AgentDef:
    token: str
    categories: list[str] = field(default_factory=list)
    operator: str = ""


class AgentCatalog:
    """Catalogue of AI crawler tokens grouped by category."""

    def __init__(self) -> None:
        self.agents: dict[str, AgentDef] = {}
        self.categories: dict[str, str] = {}
        self.policy_tokens: dict[str, dict[str, Any]] = {}

    def extend(self, document: Mapping[str, Any]) -> None:
        self.categories.update(document.get("categories") or {})
        for entry in document.get("policy_tokens") or []:
            token = str(entry["token"])
            self.policy_tokens[token] = dict(entry)
        for entry in document.get("agents") or []:
            if isinstance(entry, str):
                entry = {"token": entry, "categories": ["undocumented"]}
            token = str(entry["token"])
            if entry.get("remove"):
                self.agents.pop(token, None)
                continue
            current = self.agents.get(token)
            categories = [str(c) for c in entry.get("categories") or []]
            if current is None:
                self.agents[token] = AgentDef(
                    token=token,
                    categories=categories or ["undocumented"],
                    operator=str(entry.get("operator", "")),
                )
            else:
                if categories:
                    current.categories = categories
                if entry.get("operator"):
                    current.operator = str(entry["operator"])

    def tokens(self, categories: Iterable[str] | None = None, include: Iterable[str] | None = None) -> list[str]:
        """Agent tokens in the given categories (all if ``None``) plus *include*."""
        wanted = set(categories) if categories is not None else None
        result = [
            agent.token for agent in self.agents.values() if wanted is None or wanted.intersection(agent.categories)
        ]
        for token in include or []:
            if token not in result:
                result.append(token)
        return result

    def get(self, token: str) -> AgentDef | None:
        if token in self.agents:
            return self.agents[token]
        key = product_token(token)
        for agent in self.agents.values():
            if product_token(agent.token) == key:
                return agent
        return None


class KnowledgeBase:
    """Container of all knowledge bases used by plugins."""

    def __init__(
        self,
        licenses: LicenseKB,
        agents: AgentCatalog,
        stopwords: dict[str, frozenset[str]],
        public_suffixes: frozenset[str],
    ) -> None:
        self.licenses = licenses
        self.agents = agents
        self.stopwords = stopwords
        self.public_suffixes = public_suffixes

    @classmethod
    @functools.lru_cache(maxsize=1)
    def builtin(cls) -> KnowledgeBase:
        return cls.from_config({})

    @classmethod
    def from_config(cls, data: Mapping[str, Any] | None) -> KnowledgeBase:
        """Build a knowledge base from built-ins plus a profile ``data`` section."""
        data = dict(data or {})
        replace = data.get("replace") or {}

        licenses = LicenseKB()
        if not replace.get("licenses"):
            licenses.extend(load_builtin_yaml("licenses.yaml"))
        for item in data.get("licenses") or []:
            licenses.extend(_load_document(item))

        agents = AgentCatalog()
        if not replace.get("ai_agents"):
            agents.extend(load_builtin_yaml("ai_agents.yaml"))
        for item in data.get("ai_agents") or []:
            agents.extend(_load_document(item))

        stopwords: dict[str, set[str]] = {}
        if not replace.get("stopwords"):
            for lang, words in (load_builtin_yaml("stopwords.yaml") or {}).items():
                stopwords.setdefault(str(lang), set()).update(normalize_token(w) for w in words if isinstance(w, str))
        extra = data.get("stopwords") or {}
        documents = extra if isinstance(extra, list) else [extra]
        for document in documents:
            for lang, words in (_load_document(document) or {}).items():
                stopwords.setdefault(str(lang), set()).update(normalize_token(w) for w in words if isinstance(w, str))

        suffixes = set() if replace.get("public_suffixes") else set(DEFAULT_MULTI_LABEL_SUFFIXES)
        suffixes.update(s.strip().lower().lstrip(".") for s in data.get("public_suffixes") or [])

        return cls(
            licenses=licenses,
            agents=agents,
            stopwords={k: frozenset(v) for k, v in stopwords.items()},
            public_suffixes=frozenset(suffixes),
        )
