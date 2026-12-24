"""robots.txt parser and matcher (RFC 9309) with extension records.

Besides ``Allow``/``Disallow`` the parser keeps:

* ``Content-Usage`` rules of the IETF AI preferences attachment draft
  (``Content-Usage: [path] prefs``), matched by longest path like Allow/Disallow;
* Cloudflare ``Content-Signal`` lines (optionally scoped by a path);
* ``Crawl-delay``, ``Sitemap``, RSL ``License`` and any other extension records.

Status handling follows RFC 9309 section 2.3.1: 4xx means no restrictions, 5xx or a
network error means complete disallow.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

from source_discovery.core.knowledge import product_token
from source_discovery.http.signals import (
    DISALLOW,
    combine_preferences,
    parse_aipref,
    parse_content_signal,
)

__all__ = [
    "MAX_ROBOTS_BYTES",
    "PathPreference",
    "RobotsDecision",
    "RobotsFile",
    "RobotsGroup",
    "RobotsRule",
    "parse_robots",
    "robots_url_for",
]

#: RFC 9309 requires parsing at least 500 KiB.
MAX_ROBOTS_BYTES = 512 * 1024

_KEY_ALIASES = {
    "user-agent": "user-agent",
    "useragent": "user-agent",
    "user agent": "user-agent",
    "user_agent": "user-agent",
    "allow": "allow",
    "disallow": "disallow",
    "dissallow": "disallow",
    "dissalow": "disallow",
    "disalow": "disallow",
    "diasllow": "disallow",
    "disallaw": "disallow",
    "sitemap": "sitemap",
    "site-map": "sitemap",
    "crawl-delay": "crawl-delay",
    "crawldelay": "crawl-delay",
    "content-usage": "content-usage",
    "content-signal": "content-signal",
    "content-signals": "content-signal",
    "license": "license",
    "licence": "license",
}

_UNRESERVED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_PCT = re.compile(r"%([0-9A-Fa-f]{2})")


def robots_url_for(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/robots.txt"


def _normalize_path(path: str) -> str:
    """Percent-encode a path or pattern the same way for URLs and rules."""

    def repl(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else "%" + match.group(1).upper()

    path = _PCT.sub(repl, path)
    return quote(path, safe="/?=&;:@!$'()*+,-._~%")


def _matches(path: str, pattern: str) -> bool:
    """Match *path* against a robots pattern with ``*`` and a trailing ``$``.

    Linear-time algorithm equivalent to the reference implementation: keeps the set of
    positions in *path* that match the pattern prefix read so far.
    """
    positions = [0]
    length = len(path)
    for index, char in enumerate(pattern):
        if char == "$" and index == len(pattern) - 1:
            return positions[-1] == length
        if char == "*":
            positions = list(range(positions[0], length + 1))
            continue
        advanced = [p + 1 for p in positions if p < length and path[p] == char]
        if not advanced:
            return False
        positions = advanced
    return True


@dataclass
class RobotsRule:
    allow: bool
    pattern: str
    line: int

    def __str__(self) -> str:
        return f"{'Allow' if self.allow else 'Disallow'}: {self.pattern}"

    def to_dict(self) -> dict[str, Any]:
        return {"allow": self.allow, "pattern": self.pattern, "line": self.line}


@dataclass
class PathPreference:
    """A path-scoped preference line (Content-Usage or Content-Signal)."""

    pattern: str
    raw: str
    line: int
    preferences: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.pattern,
            "raw": self.raw,
            "line": self.line,
            "preferences": dict(self.preferences),
        }


@dataclass
class RobotsGroup:
    agents: list[str]
    line: int
    rules: list[RobotsRule] = field(default_factory=list)
    content_usage: list[PathPreference] = field(default_factory=list)
    content_signals: list[PathPreference] = field(default_factory=list)
    crawl_delay: float | None = None
    extensions: dict[str, list[str]] = field(default_factory=dict)

    @property
    def tokens(self) -> list[str]:
        return [product_token(a) for a in self.agents]


@dataclass
class RobotsDecision:
    allowed: bool
    rule: RobotsRule | None
    matched_agent: str | None
    explicit: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "rule": str(self.rule) if self.rule else None,
            "line": self.rule.line if self.rule else None,
            "matched_agent": self.matched_agent,
            "explicit": self.explicit,
            "reason": self.reason,
        }


def _split_path_value(value: str) -> tuple[str, str]:
    """Split ``[path SP] prefs``: a path is present when the value starts with '/'."""
    value = value.strip()
    if value.startswith("/"):
        path, _, rest = value.partition(" ")
        return path, rest.strip()
    return "/", value


@dataclass
class RobotsFile:
    groups: list[RobotsGroup] = field(default_factory=list)
    sitemaps: list[str] = field(default_factory=list)
    licenses: list[str] = field(default_factory=list)
    extensions: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    mode: str = "parsed"  # parsed | allow_all | disallow_all
    status: int | None = None
    url: str | None = None
    size: int = 0

    # -- constructors -------------------------------------------------------
    @classmethod
    def allow_all(cls, status: int | None = None, reason: str = "", url: str | None = None) -> RobotsFile:
        robots = cls(mode="allow_all", status=status, url=url)
        if reason:
            robots.warnings.append(reason)
        return robots

    @classmethod
    def disallow_all(cls, status: int | None = None, reason: str = "", url: str | None = None) -> RobotsFile:
        robots = cls(mode="disallow_all", status=status, url=url)
        if reason:
            robots.warnings.append(reason)
        return robots

    # -- group selection ----------------------------------------------------
    def groups_for(self, agent: str) -> tuple[list[RobotsGroup], str | None, bool]:
        """Return the groups that apply to *agent*, the matched token and explicitness.

        Matching groups are combined (RFC 9309 2.2.1). Policy tokens starting with
        ``__`` never fall back to the ``*`` group.
        """
        token = product_token(agent)
        specific = [g for g in self.groups if token in g.tokens]
        if specific:
            return specific, token, True
        if token.startswith("__"):
            return [], None, False
        wildcard = [g for g in self.groups if "*" in g.tokens]
        if wildcard:
            return wildcard, "*", False
        return [], None, False

    def has_group_for(self, agent: str) -> bool:
        token = product_token(agent)
        return any(token in g.tokens for g in self.groups)

    # -- matching -----------------------------------------------------------
    def decide(self, agent: str, url_or_path: str) -> RobotsDecision:
        if self.mode == "allow_all":
            return RobotsDecision(True, None, None, False, "robots.txt unavailable: no restrictions")
        if self.mode == "disallow_all":
            return RobotsDecision(False, None, None, False, "robots.txt unreachable: complete disallow")
        path = self._path(url_or_path)
        if path == "/robots.txt":
            return RobotsDecision(True, None, None, False, "/robots.txt is implicitly allowed")
        groups, matched, explicit = self.groups_for(agent)
        if not groups:
            return RobotsDecision(True, None, None, False, "no group applies")
        best: RobotsRule | None = None
        best_length = -1
        for group in groups:
            for rule in group.rules:
                if not rule.pattern:
                    continue
                pattern = _normalize_path(rule.pattern)
                if _matches(path, pattern):
                    length = len(pattern)
                    if length > best_length or (
                        length == best_length and rule.allow and best is not None and not best.allow
                    ):
                        best, best_length = rule, length
        if best is None:
            return RobotsDecision(True, None, matched, explicit, "no rule matches")
        return RobotsDecision(best.allow, best, matched, explicit, f"matched '{best}'")

    def is_allowed(self, agent: str, url_or_path: str) -> bool:
        return self.decide(agent, url_or_path).allowed

    def crawl_delay(self, agent: str) -> float | None:
        groups, _, _ = self.groups_for(agent)
        delays = [g.crawl_delay for g in groups if g.crawl_delay is not None]
        return max(delays) if delays else None

    def _path_preferences(
        self, attribute: str, agent: str, url_or_path: str
    ) -> tuple[dict[str, str], list[PathPreference]]:
        groups, _, _ = self.groups_for(agent)
        path = self._path(url_or_path)
        best_length = -1
        selected: list[PathPreference] = []
        for group in groups:
            for item in getattr(group, attribute):
                pattern = _normalize_path(item.pattern)
                if not _matches(path, pattern):
                    continue
                if len(pattern) > best_length:
                    best_length, selected = len(pattern), [item]
                elif len(pattern) == best_length:
                    selected.append(item)
        # Identical paths with conflicting values: the most restrictive applies.
        return combine_preferences(*(s.preferences for s in selected)), selected

    def content_usage(self, agent: str, url_or_path: str) -> tuple[dict[str, str], list[PathPreference]]:
        """Effective aipref preferences for *agent* at a path (longest path wins)."""
        return self._path_preferences("content_usage", agent, url_or_path)

    def content_signals(self, agent: str, url_or_path: str) -> tuple[dict[str, str], list[PathPreference]]:
        return self._path_preferences("content_signals", agent, url_or_path)

    @staticmethod
    def _path(url_or_path: str) -> str:
        if "://" in url_or_path:
            parts = urlsplit(url_or_path)
            path = parts.path or "/"
            if parts.query:
                path = f"{path}?{parts.query}"
        else:
            path = url_or_path or "/"
        return _normalize_path(path)

    def summary(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "status": self.status,
            "groups": len(self.groups),
            "agents": sorted({t for g in self.groups for t in g.tokens}),
            "sitemaps": list(self.sitemaps),
            "licenses": list(self.licenses),
            "warnings": list(self.warnings[:20]),
        }


def parse_robots(content: bytes | str, *, url: str | None = None, status: int | None = 200) -> RobotsFile:
    """Parse robots.txt content into a :class:`RobotsFile`."""
    if isinstance(content, bytes):
        raw = content[:MAX_ROBOTS_BYTES]
        text = raw.decode("utf-8", errors="replace")
        size = len(content)
    else:
        text = content[:MAX_ROBOTS_BYTES]
        size = len(content.encode("utf-8", errors="replace"))
    text = text.lstrip("\ufeff")
    robots = RobotsFile(status=status, url=url, size=size)
    if size > MAX_ROBOTS_BYTES:
        robots.warnings.append(f"robots.txt larger than {MAX_ROBOTS_BYTES} bytes; tail ignored")

    current: RobotsGroup | None = None
    in_agent_block = False  # consecutive user-agent lines form one group
    for number, raw_line in enumerate(re.split(r"\r\n|\r|\n", text), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if ":" not in line:
            robots.warnings.append(f"line {number}: missing ':'")
            continue
        raw_key, _, value = line.partition(":")
        key = _KEY_ALIASES.get(raw_key.strip().lower())
        value = value.strip()
        if key is None:
            other = raw_key.strip().lower()
            target = current.extensions if current is not None else robots.extensions
            target.setdefault(other, []).append(value)
            continue
        if key == "user-agent":
            if current is None or not in_agent_block:
                current = RobotsGroup(agents=[], line=number)
                robots.groups.append(current)
            current.agents.append(value)
            in_agent_block = True
            continue
        if key == "sitemap":
            if value:
                robots.sitemaps.append(value)
            continue
        if key == "license":
            if value:
                robots.licenses.append(value)
            continue
        # The remaining records are group members.
        if current is None:
            robots.warnings.append(f"line {number}: '{raw_key.strip()}' outside of a group ignored")
            continue
        in_agent_block = False
        if key in ("allow", "disallow"):
            current.rules.append(RobotsRule(allow=key == "allow", pattern=value, line=number))
        elif key == "crawl-delay":
            try:
                delay = float(value)
            except ValueError:
                robots.warnings.append(f"line {number}: invalid crawl-delay {value!r}")
            else:
                if delay >= 0:
                    current.crawl_delay = delay
        elif key == "content-usage":
            path, prefs = _split_path_value(value)
            current.content_usage.append(
                PathPreference(pattern=path, raw=prefs, line=number, preferences=parse_aipref(prefs))
            )
        elif key == "content-signal":
            path, prefs = _split_path_value(value)
            current.content_signals.append(
                PathPreference(pattern=path, raw=prefs, line=number, preferences=parse_content_signal(prefs))
            )
    return robots


def blocked_agents(robots: RobotsFile, agents: Iterable[str], path: str = "/") -> list[str]:
    """Agents that may not fetch *path*."""
    return [agent for agent in agents if not robots.is_allowed(agent, path)]


def disallows_everything(robots: RobotsFile, agent: str) -> bool:
    """True when *agent* is disallowed from the site root (``Disallow: /``)."""
    decision = robots.decide(agent, "/")
    return not decision.allowed


def preference_is_disallow(preferences: dict[str, str], label: str) -> bool:
    return preferences.get(label) == DISALLOW
