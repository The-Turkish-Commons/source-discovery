"""Plugin base class and registry.

All behaviour of Source Discovery is provided by plugins. Plugins are ordinary
classes registered under a *kind* and a *name*. The registry finds them through
Python entry points (``source_discovery.<kind>s`` groups), through modules listed
in a profile, or through direct ``module:Class`` references.
"""

from __future__ import annotations

import importlib
import logging
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from importlib import metadata
from pathlib import Path
from typing import Any, ClassVar, TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError

from source_discovery.core.errors import PluginError
from source_discovery.core.knowledge import KnowledgeBase

__all__ = [
    "API_VERSION",
    "EmptyParams",
    "Params",
    "Plugin",
    "PluginEnv",
    "PluginKind",
    "PluginRegistry",
    "default_registry",
]

#: Version of the plugin API. Bumped on incompatible changes.
API_VERSION = 1

logger = logging.getLogger(__name__)


class PluginKind(str, Enum):
    DISCOVERER = "discoverer"
    PROBE = "probe"
    CRITERION = "criterion"
    CLASSIFIER = "classifier"
    PRIORITIZER = "prioritizer"
    REPORTER = "reporter"
    EVIDENCE_STORE = "evidence_store"

    @property
    def group(self) -> str:
        plural = {
            "discoverer": "discoverers",
            "probe": "probes",
            "criterion": "criteria",
            "classifier": "classifiers",
            "prioritizer": "prioritizers",
            "reporter": "reporters",
            "evidence_store": "evidence_stores",
        }[self.value]
        return f"source_discovery.{plural}"


class Params(BaseModel):
    """Base class for plugin parameter models (unknown keys are rejected)."""

    model_config = ConfigDict(extra="forbid")


class EmptyParams(Params):
    """Parameters of plugins that take none."""


@dataclass
class PluginEnv:
    """Runtime environment shared by all plugin instances of a pipeline."""

    knowledge: KnowledgeBase = field(default_factory=KnowledgeBase.builtin)
    vars: dict[str, Any] = field(default_factory=dict)
    profile_name: str = "default"
    workspace: Path | None = None
    profile_dir: Path | None = None

    def resolve_path(self, value: str | Path) -> Path:
        """Resolve a relative path against the profile directory, then the working directory."""
        path = Path(value).expanduser()
        if path.is_absolute():
            return path
        if self.profile_dir is not None and (self.profile_dir / path).exists():
            return self.profile_dir / path
        return Path.cwd() / path


P = TypeVar("P", bound="Plugin")


class Plugin:
    """Base class of all plugins."""

    kind: ClassVar[PluginKind]
    name: ClassVar[str] = ""
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = ""
    api_version: ClassVar[int] = API_VERSION
    Params: ClassVar[type[BaseModel]] = EmptyParams

    def __init__(
        self,
        params: BaseModel | Mapping[str, Any] | None = None,
        *,
        instance_id: str | None = None,
        env: PluginEnv | None = None,
    ) -> None:
        if isinstance(params, self.Params):
            self.params = params
        else:
            try:
                self.params = self.Params.model_validate(dict(params or {}))
            except ValidationError as exc:
                raise PluginError(
                    f"invalid parameters for {self.kind.value} '{instance_id or self.name}': {exc}"
                ) from exc
        self.id = instance_id or self.name
        self.env = env or PluginEnv()
        self.log = logging.getLogger(f"source_discovery.{self.kind.value}.{self.id}")
        self.setup()

    def setup(self) -> None:
        """Hook for subclasses; called after parameters are validated."""

    @property
    def knowledge(self) -> KnowledgeBase:
        return self.env.knowledge

    @classmethod
    def help_text(cls) -> str:
        """The plugin's description (or docstring) with reST literals shown as Markdown code."""
        return re.sub(r"``([^`]+)``", r"`\1`", (cls.description or (cls.__doc__ or "")).strip())

    @classmethod
    def describe(cls) -> dict[str, Any]:
        """Machine-readable self-description (used by ``plugins describe``)."""
        info: dict[str, Any] = {
            "kind": cls.kind.value,
            "name": cls.name,
            "version": cls.version,
            "api_version": cls.api_version,
            "description": cls.help_text(),
            "class": f"{cls.__module__}:{cls.__qualname__}",
            "params": cls.Params.model_json_schema(),
        }
        for attribute in ("provides", "applies_to"):
            value = getattr(cls, attribute, None)
            if value:
                info[attribute] = value if isinstance(value, str) else list(value)
        return info


class PluginRegistry:
    """Registry of plugin classes by kind and name."""

    def __init__(self) -> None:
        self._plugins: dict[PluginKind, dict[str, type[Plugin]]] = {k: {} for k in PluginKind}
        self._entry_points_loaded = False
        self.load_errors: list[str] = []
        self.allow_module_refs = True

    # -- registration --------------------------------------------------------
    def register(self, cls: type[P], *, name: str | None = None, replace: bool = False) -> type[P]:
        kind = getattr(cls, "kind", None)
        if not isinstance(kind, PluginKind):
            raise PluginError(f"{cls!r} does not declare a valid plugin kind")
        key = name or cls.name
        if not key:
            raise PluginError(f"{cls!r} has no plugin name")
        if getattr(cls, "api_version", API_VERSION) > API_VERSION:
            raise PluginError(
                f"plugin {key!r} requires plugin API {cls.api_version}, this engine provides {API_VERSION}"
            )
        existing = self._plugins[kind].get(key)
        if existing is not None and existing is not cls and not replace:
            raise PluginError(f"{kind.value} plugin {key!r} is already registered by {existing!r}")
        self._plugins[kind][key] = cls
        return cls

    def load_entry_points(self) -> None:
        """Load all plugins advertised through entry points (idempotent)."""
        if self._entry_points_loaded:
            return
        self._entry_points_loaded = True
        for kind in PluginKind:
            for entry_point in _entry_points(kind.group):
                try:
                    cls = entry_point.load()
                    self.register(cls, name=entry_point.name, replace=True)
                except Exception as exc:  # a broken plugin must not break the engine
                    message = f"failed to load {kind.value} plugin {entry_point.name!r}: {exc}"
                    logger.warning(message)
                    self.load_errors.append(message)
        self._register_builtin_fallbacks()

    def _register_builtin_fallbacks(self) -> None:
        """Register built-ins when the package metadata is unavailable (e.g. vendored)."""
        from source_discovery.plugins import BUILTIN_PLUGINS

        for kind_name, plugins in BUILTIN_PLUGINS.items():
            kind = PluginKind(kind_name)
            for name, ref in plugins.items():
                if name in self._plugins[kind]:
                    continue
                try:
                    self.register(_import_ref(ref), name=name)
                except Exception as exc:  # pragma: no cover - defensive
                    message = f"failed to load built-in {kind.value} {name!r}: {exc}"
                    logger.warning(message)
                    self.load_errors.append(message)

    def import_modules(self, modules: Iterable[str], paths: Iterable[str | Path] = ()) -> None:
        """Import modules that register plugins (``plugins.modules`` in a profile)."""
        for path in paths:
            resolved = str(Path(path).expanduser().resolve())
            if resolved not in sys.path:
                sys.path.insert(0, resolved)
        for module_name in modules:
            try:
                module = importlib.import_module(module_name)
            except Exception as exc:
                raise PluginError(f"cannot import plugin module {module_name!r}: {exc}") from exc
            hook = getattr(module, "register_plugins", None)
            if callable(hook):
                hook(self)

    # -- lookup --------------------------------------------------------------
    def available(self, kind: PluginKind) -> dict[str, type[Plugin]]:
        self.load_entry_points()
        return dict(sorted(self._plugins[kind].items()))

    def resolve(self, kind: PluginKind, ref: str) -> type[Plugin]:
        self.load_entry_points()
        if ref in self._plugins[kind]:
            return self._plugins[kind][ref]
        if ":" in ref:
            if not self.allow_module_refs:
                raise PluginError(f"module references are disabled (plugin {ref!r})")
            cls = _import_ref(ref)
            if getattr(cls, "kind", None) is not kind:
                raise PluginError(f"{ref!r} is not a {kind.value} plugin")
            return cls
        known = ", ".join(sorted(self._plugins[kind])) or "none"
        raise PluginError(f"unknown {kind.value} plugin {ref!r} (available: {known})")

    def create(
        self,
        kind: PluginKind,
        ref: str,
        params: Mapping[str, Any] | None = None,
        *,
        instance_id: str | None = None,
        env: PluginEnv | None = None,
    ) -> Plugin:
        cls = self.resolve(kind, ref)
        return cls(params, instance_id=instance_id or ref, env=env)


def _import_ref(ref: str) -> type[Plugin]:
    module_name, _, attribute = ref.partition(":")
    if not module_name or not attribute:
        raise PluginError(f"invalid plugin reference {ref!r}; expected 'module:Class'")
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise PluginError(f"cannot import {module_name!r}: {exc}") from exc
    target: Any = module
    for part in attribute.split("."):
        target = getattr(target, part, None)
        if target is None:
            raise PluginError(f"{ref!r} not found")
    if not isinstance(target, type) or not issubclass(target, Plugin):
        raise PluginError(f"{ref!r} is not a plugin class")
    return target


def _entry_points(group: str) -> list[metadata.EntryPoint]:
    return list(metadata.entry_points(group=group))


_DEFAULT: PluginRegistry | None = None


def default_registry() -> PluginRegistry:
    """Process-wide registry with entry points loaded lazily."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = PluginRegistry()
    return _DEFAULT
