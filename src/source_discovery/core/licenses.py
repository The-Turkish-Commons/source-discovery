"""Licence knowledge base: identifiers, families, attributes and detection patterns.

The knowledge base is *data*: the built-in YAML file can be extended or overridden
by profiles (``data.licenses``). Detection helpers map URLs, identifiers and free
text to licence definitions; deciding whether a licence is acceptable is left to
criteria and rules.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = ["LicenseDef", "LicenseKB", "TextMatch"]

ATTRIBUTE_KEYS = (
    "attribution",
    "share_alike",
    "commercial_use",
    "derivatives",
    "redistribution",
    "open_definition",
    "osi_approved",
    "covers_contents",  # false: a database licence, which leaves the works collected in it to their authors
)

_CC_URL = re.compile(
    r"creativecommons\.org/(?:licenses|licences|publicdomain)/"
    r"(?P<code>[a-z+\-]+)/(?P<version>\d(?:\.\d)?)(?:/(?P<jur>[a-z]{2}(?:-[a-z]{2})?))?",
    re.IGNORECASE,
)
_CC_SHORT = re.compile(
    r"(?<![\w\-/])CC[\s\-]?(?P<code>BY(?:[\s\-](?:NC|ND|SA)){0,2}|0)"
    r"(?:[\s\-]?(?P<version>[1-4]\.[05]))?(?![\w\-])"
)


@dataclass
class LicenseDef:
    """Definition of one licence (or licence-like statement)."""

    id: str
    name: str
    family: str = "unknown"
    attributes: dict[str, bool | None] = field(default_factory=dict)
    urls: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)
    notes: str = ""
    review: bool = False
    openness: float | None = None
    spdx: bool = True

    def attribute(self, key: str) -> bool | None:
        return self.attributes.get(key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "family": self.family,
            "attributes": dict(self.attributes),
            "review": self.review,
            "spdx": self.spdx,
        }


@dataclass
class TextMatch:
    """A licence statement found in text."""

    license: LicenseDef
    start: int
    end: int
    matched: str
    method: str


def fold(text: str) -> str:
    """Lower-case *text* and remove diacritics (``Atıf`` → ``atif``, ``Paylaş`` → ``paylas``).

    Licence statements are often written without them (``Tum haklari saklidir``).
    """
    decomposed = unicodedata.normalize("NFKD", text.lower().replace("ı", "i"))
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _tolerant(word: str) -> str:
    """A regex for *word* that also matches it written without diacritics."""
    parts = []
    for char in word:
        if char.isspace():
            parts.append(r"[\s\-]?")
            continue
        base = fold(char)
        parts.append(f"[{re.escape(char)}{re.escape(base)}]" if base and base != char.lower() else re.escape(char))
    return "".join(parts)


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):  # patterns grouped by language
        items: list[str] = []
        for group in value.values():
            items.extend(_as_list(group))
        return items
    return [str(v) for v in value]


def _strip_scheme(url: str) -> str:
    url = url.strip().lower()
    url = re.sub(r"^[a-z]+://", "", url)
    url = url.removeprefix("www.")
    return url.rstrip("/")


class LicenseKB:
    """In-memory licence knowledge base."""

    def __init__(self) -> None:
        self.licenses: dict[str, LicenseDef] = {}
        self.families: dict[str, dict[str, Any]] = {}
        self._alias_index: dict[str, str] = {}
        self._url_index: list[tuple[str, str]] = []
        self._pattern_index: list[tuple[re.Pattern[str], str]] = []
        self._cc_variants: dict[str, dict[str, Any]] = {}
        self._cc_names: dict[str, dict[str, list[str]]] = {}
        self._cc_long: re.Pattern[str] | None = None
        self._cc_word_map: dict[str, str] = {}
        self._dirty = True

    # -- construction --------------------------------------------------------
    @classmethod
    def from_data(cls, *documents: Mapping[str, Any]) -> LicenseKB:
        kb = cls()
        for document in documents:
            kb.extend(document)
        return kb

    def extend(self, document: Mapping[str, Any]) -> None:
        """Merge a knowledge-base document (same structure as ``licenses.yaml``)."""
        for name, spec in (document.get("families") or {}).items():
            self.families.setdefault(name, {}).update(spec or {})
        cc = document.get("creative_commons") or {}
        if cc:
            self._extend_cc(cc)
        for entry in document.get("licenses") or []:
            self._add_or_update(entry)
        self._dirty = True

    def _extend_cc(self, cc: Mapping[str, Any]) -> None:
        for code, spec in (cc.get("variants") or {}).items():
            self._cc_variants.setdefault(code.lower(), {}).update(spec or {})
        for lang, names in (cc.get("names") or {}).items():
            target = self._cc_names.setdefault(lang, {})
            for element, words in (names or {}).items():
                bucket = target.setdefault(element, [])
                for word in _as_list(words):
                    if word not in bucket:
                        bucket.append(word)
        versions = [str(v) for v in cc.get("versions") or []]
        for code, spec in self._cc_variants.items():
            label = code.upper()
            family = spec.get("family", "unknown")
            attributes = dict(spec.get("attributes") or {})
            long_name = spec.get("name", f"Creative Commons {label}")
            for version in versions:
                self._add_or_update(
                    {
                        "id": f"CC-{label}-{version}",
                        "name": f"{long_name} {version}",
                        "family": family,
                        "attributes": attributes,
                        "urls": [f"creativecommons.org/licenses/{code}/{version}"],
                        "aliases": [
                            f"CC {label} {version}",
                            f"CC-{label} {version}",
                            f"cc-{code}-{version}",
                            f"CC {label.replace('-', ' ')} {version}",
                        ],
                    }
                )
            self._add_or_update(
                {
                    "id": f"LicenseRef-CC-{label}",
                    "name": f"{long_name} (version unspecified)",
                    "family": family,
                    "attributes": attributes,
                    "aliases": [f"CC {label}", f"CC-{label}", f"cc-{code}", label],
                    "spdx": False,
                }
            )

    def _add_or_update(self, entry: Mapping[str, Any]) -> None:
        license_id = str(entry["id"])
        existing = self.get(license_id)
        if existing is None:
            definition = LicenseDef(
                id=license_id,
                name=str(entry.get("name", license_id)),
                family=str(entry.get("family", "unknown")),
                attributes={k: entry.get("attributes", {}).get(k) for k in entry.get("attributes", {})},
                urls=[_strip_scheme(u) for u in _as_list(entry.get("urls"))],
                aliases=_as_list(entry.get("aliases")),
                patterns=_as_list(entry.get("patterns")),
                notes=str(entry.get("notes", "")),
                review=bool(entry.get("review", False)),
                openness=entry.get("openness"),
                spdx=bool(entry.get("spdx", not license_id.startswith("LicenseRef-"))),
            )
            self.licenses[license_id] = definition
            return
        if "name" in entry:
            existing.name = str(entry["name"])
        if "family" in entry:
            existing.family = str(entry["family"])
        existing.attributes.update(entry.get("attributes") or {})
        for url in _as_list(entry.get("urls")):
            stripped = _strip_scheme(url)
            if stripped not in existing.urls:
                existing.urls.append(stripped)
        for key in ("aliases", "patterns"):
            bucket = getattr(existing, key)
            for item in _as_list(entry.get(key)):
                if item not in bucket:
                    bucket.append(item)
        if "notes" in entry:
            existing.notes = str(entry["notes"])
        if "review" in entry:
            existing.review = bool(entry["review"])
        if "openness" in entry:
            existing.openness = entry["openness"]

    def _rebuild(self) -> None:
        if not self._dirty:
            return
        self._alias_index = {}
        self._url_index = []
        self._pattern_index = []
        for definition in self.licenses.values():
            self._alias_index[definition.id.lower()] = definition.id
            for alias in definition.aliases:
                self._alias_index.setdefault(self._alias_key(alias), definition.id)
            for url in definition.urls:
                self._url_index.append((url, definition.id))
            for pattern in definition.patterns:
                try:
                    compiled = re.compile(pattern, re.IGNORECASE)
                except re.error:
                    continue
                self._pattern_index.append((compiled, definition.id))
        # Longest URL prefix first so that ".../by-sa/4.0" beats ".../by".
        self._url_index.sort(key=lambda item: len(item[0]), reverse=True)
        self._build_cc_long()
        self._dirty = False

    @staticmethod
    def _alias_key(value: str) -> str:
        return re.sub(r"[\s_]+", " ", value.strip().lower())

    @staticmethod
    def _compact(value: str) -> str:
        return re.sub(r"[\s\-–_,]+", "", fold(value.strip()))

    def _build_cc_long(self) -> None:
        word_map: dict[str, str] = {}
        prefixes: list[str] = []
        for names in self._cc_names.values():
            for element, words in names.items():
                for word in words:
                    if element == "cc":
                        prefixes.append(re.escape(word).replace(r"\ ", r"\s+"))
                    else:
                        word_map[self._compact(word)] = element
        self._cc_word_map = word_map
        if not word_map:
            self._cc_long = None
            return
        words_alt = "|".join(sorted((_tolerant(w) for w in self._all_cc_words()), key=len, reverse=True))
        prefix_alt = "|".join(sorted(set(prefixes or ["Creative Commons"]), key=len, reverse=True))
        self._cc_long = re.compile(
            rf"(?:{prefix_alt})[\s\-–]*(?P<els>(?:(?:{words_alt})(?:[\s\-–,]+|(?=\d)|$))+)"
            rf"(?:(?P<version>[1-4]\.[05]))?",
            re.IGNORECASE,
        )

    def _all_cc_words(self) -> list[str]:
        words: list[str] = []
        for names in self._cc_names.values():
            for element, items in names.items():
                if element != "cc":
                    words.extend(items)
        return words

    # -- lookup --------------------------------------------------------------
    def get(self, license_id: str | None) -> LicenseDef | None:
        if not license_id:
            return None
        found = self.licenses.get(license_id)
        if found is not None:
            return found
        lowered = license_id.lower()
        for key, definition in self.licenses.items():
            if key.lower() == lowered:
                return definition
        return None

    def family(self, name: str) -> dict[str, Any]:
        return self.families.get(name, {})

    def openness(self, definition: LicenseDef | None) -> float:
        if definition is None:
            return float(self.families.get("unknown", {}).get("openness", 0.0))
        if definition.openness is not None:
            return float(definition.openness)
        return float(self.families.get(definition.family, {}).get("openness", 0.0))

    def cc_from_code(self, code: str, version: str | None, jurisdiction: str | None = None) -> LicenseDef | None:
        code = code.lower().replace(" ", "-")
        if code in ("zero", "0", "cc0"):
            return self.get("CC0-1.0")
        if code == "mark":
            return self.get("CC-PDM-1.0")
        if code == "by-nd-nc":
            code = "by-nc-nd"
        label = code.upper()
        if version:
            if len(version) == 1:
                version = f"{version}.0"
            if jurisdiction:
                ported = self.get(f"CC-{label}-{version}-{jurisdiction.upper()}")
                if ported is not None:
                    return ported
            found = self.get(f"CC-{label}-{version}")
            if found is not None:
                return found
        return self.get(f"LicenseRef-CC-{label}")

    def match_url(self, url: str | None) -> LicenseDef | None:
        """Map a licence URL (deed, legal code, translation) to a definition."""
        if not url:
            return None
        self._rebuild()
        match = _CC_URL.search(url)
        if match:
            return self.cc_from_code(match.group("code"), match.group("version"), match.group("jur"))
        stripped = _strip_scheme(url)
        for prefix, license_id in self._url_index:
            if stripped == prefix or stripped.startswith((prefix + "/", prefix + ".")):
                return self.licenses[license_id]
        return None

    def resolve(self, value: Any) -> LicenseDef | None:
        """Resolve an identifier, alias, URL or short name (``CC BY-SA 4.0``)."""
        if value is None:
            return None
        if isinstance(value, Mapping):
            for key in ("id", "spdx", "license_id", "url", "name", "title", "type"):
                if value.get(key):
                    found = self.resolve(value[key])
                    if found is not None:
                        return found
            return None
        text = str(value).strip()
        if not text:
            return None
        self._rebuild()
        if "://" in text or text.lower().startswith(("www.", "creativecommons.org")):
            return self.match_url(text)
        direct = self.get(text) or self.get(self._alias_index.get(self._alias_key(text), ""))
        if direct is not None:
            return direct
        cc = re.fullmatch(
            r"(?:cc|creative[\s\-]?commons)[\s\-_]*(?P<code>by(?:[\s\-_]*(?:nc|nd|sa)){0,2}|0|zero)"
            r"(?:[\s\-_]*(?P<version>[1-4](?:\.[05])?))?",
            text,
            re.IGNORECASE,
        )
        if cc:
            code = re.sub(r"[\s_]+", "-", cc.group("code").lower())
            code = re.sub(r"-+", "-", code)
            return self.cc_from_code(code, cc.group("version"))
        matches = self.match_text(text)
        if len({m.license.id for m in matches}) == 1:
            return matches[0].license
        return None

    def match_text(self, text: str) -> list[TextMatch]:
        """Find licence statements in free text."""
        if not text:
            return []
        self._rebuild()
        results: list[TextMatch] = []
        occupied: list[tuple[int, int]] = []

        def add(definition: LicenseDef | None, match: re.Match[str], method: str) -> None:
            if definition is None:
                return
            start, end = match.span()
            if any(s <= start < e or s < end <= e for s, e in occupied):
                return
            occupied.append((start, end))
            results.append(TextMatch(definition, start, end, match.group(0).strip(), method))

        if self._cc_long is not None:
            for match in self._cc_long.finditer(text):
                if match.group(0).rstrip()[-1:] in "-–" and text[match.end() : match.end() + 1].isalpha():
                    continue  # "Atıf-Benzer…": an element we do not know follows; do not guess
                definition = self._cc_from_long(match.group("els"), match.group("version"))
                add(definition, match, "cc-name")
        for match in _CC_SHORT.finditer(text):
            code = re.sub(r"[\s\-]+", "-", match.group("code").lower())
            add(self.cc_from_code(code, match.group("version")), match, "cc-code")
        for compiled, license_id in self._pattern_index:
            for match in compiled.finditer(text):
                add(self.licenses[license_id], match, "pattern")
        results.sort(key=lambda m: m.start)
        return results

    def _cc_from_long(self, elements_text: str, version: str | None) -> LicenseDef | None:
        # Element names may contain spaces or hyphens ("Share Alike", "Aynı Lisansla
        # Paylaş"), so compare on a compacted form, longest names first.
        remaining = self._compact(elements_text)
        elements: list[str] = []
        for word, element in sorted(self._cc_word_map.items(), key=lambda kv: -len(kv[0])):
            if word and word in remaining:
                remaining = remaining.replace(word, "|")
                if element not in elements:
                    elements.append(element)
        if "zero" in elements:
            return self.get("CC0-1.0")
        if "mark" in elements:
            return self.get("CC-PDM-1.0")
        if "by" not in elements:
            return None
        code = "by" + "".join(f"-{e}" for e in ("nc", "nd", "sa") if e in elements)
        if code == "by-nd-sa":
            return None
        return self.cc_from_code(code, version)

    def ids(self) -> list[str]:
        return sorted(self.licenses)

    def describe(self, license_ids: Iterable[str]) -> list[dict[str, Any]]:
        return [d.to_dict() for d in (self.get(i) for i in license_ids) if d is not None]
