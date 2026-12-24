"""Loading, inheritance and overriding of profiles.

* ``extends`` (a name, a path or a list) is resolved recursively and merged first;
* mappings are merged recursively; lists of plugin instances (items with ``id`` or
  ``plugin``) are merged item by item, ``remove: true`` deletes an inherited item;
  other lists are replaced, unless the key ends with ``+`` (append);
* ``${VAR}``, ``${VAR:-default}`` and ``${PROFILE_DIR}`` are expanded per file
  (``$${...}`` is a literal);
* ``--set dotted.path=value`` overrides are applied last (values parsed as YAML).
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from source_discovery.config.schema import Profile
from source_discovery.core.errors import ConfigError
from source_discovery.core.hashing import digest_json
from source_discovery.core.yamlio import YamlError, safe_load

__all__ = [
    "LoadedProfile",
    "apply_overrides",
    "builtin_profiles_dir",
    "deep_merge",
    "expand_env",
    "find_profile",
    "list_profiles",
    "load_profile",
    "load_profile_data",
    "profile_json_schema",
]

MAX_EXTENDS_DEPTH = 10
_ENV_RE = re.compile(r"\$(\$?)\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_PROFILE_SUFFIXES = (".yaml", ".yml", ".json")


@dataclass
class LoadedProfile:
    profile: Profile
    data: dict[str, Any]
    files: list[Path] = field(default_factory=list)
    digest: str = ""

    @property
    def name(self) -> str:
        return self.profile.name

    @property
    def base_dir(self) -> Path:
        return self.files[-1].parent if self.files else Path.cwd()


def builtin_profiles_dir() -> Path:
    return Path(str(resources.files("source_discovery").joinpath("profiles")))


def _search_path(extra: Iterable[str | Path] = ()) -> list[Path]:
    paths = [Path(p) for p in extra]
    env = os.environ.get("SD_PROFILE_PATH")
    if env:
        paths.extend(Path(p) for p in env.split(os.pathsep) if p)
    paths.append(Path.cwd() / "profiles")
    paths.append(builtin_profiles_dir())
    return paths


def find_profile(ref: str | Path, *, relative_to: Path | None = None, search_path: Iterable[str | Path] = ()) -> Path:
    """Resolve a profile reference (path or name) to a file."""
    text = str(ref)
    candidate = Path(text).expanduser()
    looks_like_path = "/" in text or "\\" in text or text.endswith(_PROFILE_SUFFIXES)
    bases = [relative_to] if relative_to is not None else []
    if looks_like_path:
        options = [candidate] if candidate.is_absolute() else [b / candidate for b in bases] + [candidate]
        for option in options:
            if option.is_dir() and (option / "profile.yaml").is_file():
                return option / "profile.yaml"
            if option.is_file():
                return option
        raise ConfigError(f"profile file not found: {text}")
    for base in [*bases, *_search_path(search_path)]:
        for suffix in _PROFILE_SUFFIXES:
            option = base / f"{text}{suffix}"
            if option.is_file():
                return option
        nested = base / text / "profile.yaml"
        if nested.is_file():
            return nested
    raise ConfigError(f"profile {text!r} not found (search path: SD_PROFILE_PATH, ./profiles, built-ins)")


def list_profiles(search_path: Iterable[str | Path] = ()) -> list[dict[str, str]]:
    """List profiles available on the search path (first occurrence of a name wins)."""
    seen: dict[str, dict[str, str]] = {}
    for base in _search_path(search_path):
        if not base.is_dir():
            continue
        entries = sorted(base.iterdir())
        for entry in entries:
            if entry.is_file() and entry.suffix in _PROFILE_SUFFIXES:
                name, path = entry.stem, entry
            elif entry.is_dir() and (entry / "profile.yaml").is_file():
                name, path = entry.name, entry / "profile.yaml"
            else:
                continue
            if name in seen:
                continue
            try:
                meta = _read_file(path).get("profile") or {}
            except ConfigError:
                meta = {}
            seen[name] = {
                "name": name,
                "path": str(path),
                "description": str(meta.get("description", "")).strip().splitlines()[0]
                if meta.get("description")
                else "",
            }
    return list(seen.values())


def _read_file(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read profile {path}: {exc}") from exc
    try:
        data = json.loads(text) if path.suffix == ".json" else safe_load(text)
    except (YamlError, json.JSONDecodeError) as exc:
        raise ConfigError(f"invalid profile syntax in {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"profile {path} must be a mapping at the top level")
    return data


def expand_env(value: Any, env: Mapping[str, str], profile_dir: Path | None = None) -> Any:
    """Expand ``${VAR}`` references in all strings of a nested structure."""
    if isinstance(value, str):
        missing: list[str] = []

        def repl(match: re.Match[str]) -> str:
            if match.group(1):  # "$${...}" → literal
                return match.group(0)[1:]
            name, default = match.group(2), match.group(3)
            if name == "PROFILE_DIR" and profile_dir is not None:
                return str(profile_dir)
            if name in env:
                return env[name]
            if default is not None:
                return default
            missing.append(name)
            return ""

        result = _ENV_RE.sub(repl, value)
        if missing:
            raise ConfigError(
                f"environment variable(s) {', '.join(missing)} not set (use ${{VAR:-default}} for optional values)"
            )
        return result
    if isinstance(value, Mapping):
        return {k: expand_env(v, env, profile_dir) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v, env, profile_dir) for v in value]
    return value


def _item_key(item: Any) -> str | None:
    if isinstance(item, Mapping):
        key = item.get("id") or item.get("plugin")
        return str(key) if key is not None else None
    return None


def _merge_lists(base: list[Any], override: list[Any]) -> list[Any]:
    if not all(_item_key(i) for i in base + override) or not override:
        return [copy.deepcopy(i) for i in override if not (isinstance(i, Mapping) and i.get("remove"))]
    result = [copy.deepcopy(i) for i in base]
    index = {_item_key(item): position for position, item in enumerate(result)}
    for item in override:
        key = _item_key(item)
        if key in index:
            position = index[key]
            result[position] = deep_merge(result[position], item)
        else:
            index[key] = len(result)
            result.append(copy.deepcopy(item))
    return [i for i in result if not (isinstance(i, Mapping) and i.get("remove"))]


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Merge *override* into *base* (see module docstring for list semantics)."""
    result: dict[str, Any] = {k: copy.deepcopy(v) for k, v in base.items()}
    for raw_key, value in override.items():
        key = raw_key
        if isinstance(raw_key, str) and raw_key.endswith("+"):
            key = raw_key[:-1]
            existing = result.get(key) or []
            if not isinstance(existing, list) or not isinstance(value, list):
                raise ConfigError(f"'{raw_key}' can only append a list to a list")
            result[key] = existing + copy.deepcopy(value)
            continue
        current = result.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            result[key] = deep_merge(current, value)
        elif isinstance(current, list) and isinstance(value, list):
            result[key] = _merge_lists(current, value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _clean_removed(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _clean_removed(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean_removed(v) for v in value if not (isinstance(v, Mapping) and v.get("remove"))]
    return value


def load_profile_data(
    ref: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    search_path: Iterable[str | Path] = (),
    _relative_to: Path | None = None,
    _depth: int = 0,
    _files: list[Path] | None = None,
) -> tuple[dict[str, Any], list[Path]]:
    """Load a profile file with its ``extends`` chain, without validation."""
    if _depth > MAX_EXTENDS_DEPTH:
        raise ConfigError("profile 'extends' chain is too deep (cycle?)")
    env = os.environ if env is None else env
    files = _files if _files is not None else []
    path = find_profile(ref, relative_to=_relative_to, search_path=search_path).resolve()
    if path in files:
        raise ConfigError(f"profile inheritance cycle at {path}")
    raw = _read_file(path)
    data = expand_env(raw, env, path.parent)
    parents = data.pop("extends", None)
    merged: dict[str, Any] = {}
    parent_refs = [parents] if isinstance(parents, str) else list(parents or [])
    for parent in parent_refs:
        parent_data, _ = load_profile_data(
            parent,
            env=env,
            search_path=search_path,
            _relative_to=path.parent,
            _depth=_depth + 1,
            _files=files,
        )
        merged = deep_merge(merged, parent_data)
    files.append(path)
    return deep_merge(merged, data), files


def _parse_override(text: str) -> tuple[list[str], Any]:
    if "=" not in text:
        raise ConfigError(f"invalid override {text!r}; expected dotted.path=value")
    path, _, raw = text.partition("=")
    keys = [k for k in path.strip().split(".") if k]
    if not keys:
        raise ConfigError(f"invalid override {text!r}")
    try:
        value = safe_load(raw) if raw.strip() else ""
    except YamlError:
        value = raw
    return keys, value


def apply_overrides(data: dict[str, Any], overrides: Sequence[str] | Mapping[str, Any]) -> dict[str, Any]:
    """Apply ``dotted.path=value`` overrides; list items can be addressed by id or index."""
    result = copy.deepcopy(data)
    items = (
        [(k.split("."), v) for k, v in overrides.items()]
        if isinstance(overrides, Mapping)
        else [_parse_override(o) for o in overrides]
    )
    for keys, value in items:
        target: Any = result
        for position, key in enumerate(keys):
            last = position == len(keys) - 1
            if isinstance(target, list):
                found = None
                if key.isdigit() and int(key) < len(target):
                    found = int(key)
                else:
                    for index, item in enumerate(target):
                        if _item_key(item) == key:
                            found = index
                            break
                if found is None:
                    if last:
                        raise ConfigError(f"cannot override list item {key!r}")
                    target.append({"id": key})
                    found = len(target) - 1
                if last:
                    target[found] = value
                else:
                    target = target[found]
                continue
            if not isinstance(target, dict):
                raise ConfigError(f"cannot override {'.'.join(keys)}: {key!r} is not a mapping")
            if last:
                target[key] = value
            else:
                if not isinstance(target.get(key), (dict, list)):
                    target[key] = {}
                target = target[key]
    return result


def load_profile(
    ref: str | Path | None = None,
    *,
    overrides: Sequence[str] | Mapping[str, Any] = (),
    env: Mapping[str, str] | None = None,
    search_path: Iterable[str | Path] = (),
    data: Mapping[str, Any] | None = None,
) -> LoadedProfile:
    """Load, merge, override and validate a profile.

    *ref* may be a profile name, a file path, or ``None`` for the built-in ``default``.
    *data* can supply an in-memory profile instead (``extends`` is honoured).
    """
    files: list[Path] = []
    if data is not None:
        merged = expand_env(dict(data), os.environ if env is None else env)
        parents = merged.pop("extends", None)
        base: dict[str, Any] = {}
        for parent in [parents] if isinstance(parents, str) else list(parents or []):
            parent_data, parent_files = load_profile_data(parent, env=env, search_path=search_path)
            files.extend(parent_files)
            base = deep_merge(base, parent_data)
        merged = deep_merge(base, merged)
    else:
        merged, files = load_profile_data(ref or "default", env=env, search_path=search_path)
    if overrides:
        merged = apply_overrides(merged, overrides)
    merged = _clean_removed(merged)
    merged.pop("extends", None)
    try:
        profile = Profile.model_validate(merged)
    except ValidationError as exc:
        origin = files[-1] if files else "<profile>"
        raise ConfigError(f"invalid profile {origin}:\n{_format_errors(exc)}") from exc
    digest = digest_json(profile.model_dump(mode="json"))
    return LoadedProfile(profile=profile, data=merged, files=files, digest=digest)


def _format_errors(exc: ValidationError) -> str:
    lines = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        lines.append(f"  - {location}: {error['msg']}")
    return "\n".join(lines)


def profile_json_schema() -> dict[str, Any]:
    """JSON Schema of the profile format (for editors and validation)."""
    schema = Profile.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "Source Discovery profile"
    return schema
