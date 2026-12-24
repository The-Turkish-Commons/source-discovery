"""Parsers for machine-readable usage preference signals.

Covered formats (see docs/research.md for references):

* IETF AI Preferences vocabulary (``train-ai=n, search=y``) carried by the
  ``Content-Usage`` HTTP header or ``Content-Usage`` robots.txt rules;
* Cloudflare Content Signals (``Content-Signal: ai-train=no, search=yes``);
* ``noai`` / ``noimageai`` robots meta and ``X-Robots-Tag`` directives;
* TDMRep (W3C Community Group) reservation values.

Preferences are expressed as ``"allow"`` or ``"disallow"``; absent keys are unknown.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from source_discovery.http.structured_fields import (
    Item,
    StructuredFieldError,
    Token,
    parse_dictionary,
)

__all__ = [
    "AIPREF_LABELS",
    "ALLOW",
    "CONTENT_SIGNAL_TO_AIPREF",
    "DISALLOW",
    "combine_preferences",
    "parse_aipref",
    "parse_content_signal",
    "parse_robots_directives",
    "parse_tdm_reservation",
    "parse_x_robots_tag",
]

ALLOW = "allow"
DISALLOW = "disallow"

#: Usage category labels of draft-ietf-aipref-vocab.
AIPREF_LABELS = ("train-ai", "ai-use", "search")

#: Mapping of Content Signals keys to the closest aipref category.
CONTENT_SIGNAL_TO_AIPREF = {"ai-train": "train-ai", "ai-input": "ai-use", "search": "search"}


def parse_aipref(value: str | None, labels: Iterable[str] = AIPREF_LABELS) -> dict[str, str]:
    """Parse an aipref preference string.

    Follows the processing algorithm of the vocabulary draft: the value is parsed as
    an RFC 9651 dictionary (failure → every preference unknown); for each known label a
    Token ``y`` means allow and ``n`` disallow; anything else is unknown. Unknown labels
    and all parameters are ignored.
    """
    if value is None:
        return {}
    try:
        parsed = parse_dictionary(value.strip())
    except StructuredFieldError:
        return {}
    result: dict[str, str] = {}
    for label in labels:
        member = parsed.get(label)
        if isinstance(member, Item) and isinstance(member.value, Token):
            if member.value == "y":
                result[label] = ALLOW
            elif member.value == "n":
                result[label] = DISALLOW
    return result


def combine_preferences(*statements: Mapping[str, str]) -> dict[str, str]:
    """Combine statements: any disallow wins, then any allow, otherwise unknown."""
    combined: dict[str, str] = {}
    for statement in statements:
        for label, preference in statement.items():
            if preference == DISALLOW:
                combined[label] = DISALLOW
            elif preference == ALLOW and combined.get(label) != DISALLOW:
                combined[label] = ALLOW
    return combined


_SIGNAL_PAIR = re.compile(r"\s*([A-Za-z0-9_\-.*]+)\s*=\s*\"?([A-Za-z]+)\"?\s*")


def parse_content_signal(value: str | None) -> dict[str, str]:
    """Parse a Content Signals value (``search=yes, ai-train=no``) leniently."""
    if not value:
        return {}
    result: dict[str, str] = {}
    for part in value.split(","):
        match = _SIGNAL_PAIR.fullmatch(part)
        if not match:
            continue
        key, raw = match.group(1).lower(), match.group(2).lower()
        if raw in ("yes", "y", "true", "allow"):
            result[key] = ALLOW
        elif raw in ("no", "n", "false", "disallow"):
            result[key] = DISALLOW
    return result


def parse_robots_directives(content: str | None) -> set[str]:
    """Split a robots meta ``content`` attribute into lower-case directives."""
    if not content:
        return set()
    return {part.strip().lower() for part in re.split(r"[,\s]+", content) if part.strip()}


def parse_x_robots_tag(values: Iterable[str]) -> dict[str, set[str]]:
    """Parse ``X-Robots-Tag`` header values.

    Returns a mapping of user agent (lower case, ``"*"`` for unscoped directives) to
    the set of directives. ``googlebot: noindex, nofollow`` is scoped to googlebot.
    """
    result: dict[str, set[str]] = {}
    for value in values:
        if not value:
            continue
        agent = "*"
        remainder = value.strip()
        match = re.match(r"^\s*([A-Za-z0-9_\-]+)\s*:\s*(.*)$", remainder)
        if match and match.group(1).lower() not in (
            "unavailable_after",
            "max-snippet",
            "max-image-preview",
            "max-video-preview",
        ):
            agent = match.group(1).lower()
            remainder = match.group(2)
        directives = {d.strip().lower() for d in remainder.split(",") if d.strip()}
        result.setdefault(agent, set()).update(directives)
    return result


def parse_tdm_reservation(value: object) -> int | None:
    """Return 1 (rights reserved), 0 (not reserved) or ``None`` (invalid/absent)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value if value in (0, 1) else None
    text = str(value).strip()
    if text in ("0", "1"):
        return int(text)
    return None
