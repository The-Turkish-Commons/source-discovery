"""Readability: a probe that measures it and a criterion that judges it.

The probe stores evidence (statistics and a score per formula); the criterion only
reads that evidence, so its thresholds can be changed and re-applied with
``source-discovery rescore`` without fetching anything again.

Formulas (higher is easier to read, roughly 0-100):

* ``flesch`` — Flesch Reading Ease (Flesch, 1948) for English:
  ``206.835 - 1.015 * words/sentences - 84.6 * syllables/words``
* ``atesman`` — Ateşman (1997) for Turkish:
  ``198.825 - 40.175 * syllables/words - 2.610 * words/sentences``
  (every Turkish syllable has exactly one vowel, so syllables are counted exactly).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, ClassVar, Literal

from pydantic import Field
from source_discovery.core.models import CriterionResult, EvidenceDraft, Status
from source_discovery.core.plugin import Params
from source_discovery.core.text import sentences, words
from source_discovery.verification.base import Criterion, CriterionContext, Probe, ProbeContext

__all__ = ["FORMULAS", "ReadabilityCriterion", "ReadabilityProbe", "count_syllables", "text_statistics"]

_TURKISH_VOWELS = set("aeıioöuüâîû")
_ENGLISH_VOWEL_GROUPS = re.compile(r"[aeiouy]+")


def count_syllables(word: str, language: str | None) -> int:
    """Syllables of *word*: exact for Turkish, a vowel-group estimate otherwise."""
    lowered = word.lower()
    if language == "tr":
        return max(1, sum(1 for char in lowered if char in _TURKISH_VOWELS))
    groups = len(_ENGLISH_VOWEL_GROUPS.findall(lowered))
    if lowered.endswith("e") and not lowered.endswith(("le", "ee")) and groups > 1:
        groups -= 1  # silent final e
    return max(1, groups)


def text_statistics(text: str, language: str | None = None) -> dict[str, Any]:
    """Words, sentences and syllables of *text*."""
    sentence_list = sentences(text)
    word_list = words(text)
    syllables = sum(count_syllables(w, language) for w in word_list)
    return {
        "words": len(word_list),
        "sentences": len(sentence_list),
        "syllables": syllables,
        "words_per_sentence": round(len(word_list) / len(sentence_list), 3) if sentence_list else None,
        "syllables_per_word": round(syllables / len(word_list), 3) if word_list else None,
    }


def _flesch(stats: dict[str, Any]) -> float:
    return 206.835 - 1.015 * stats["words_per_sentence"] - 84.6 * stats["syllables_per_word"]


def _atesman(stats: dict[str, Any]) -> float:
    return 198.825 - 40.175 * stats["syllables_per_word"] - 2.610 * stats["words_per_sentence"]


FORMULAS: dict[str, Callable[[dict[str, Any]], float]] = {"flesch": _flesch, "atesman": _atesman}


class ReadabilityProbeParams(Params):
    sample_pages: int | None = Field(default=None, description="Defaults to verification.sample_pages.")
    min_words: int = Field(default=100, ge=1, description="Below this no score is computed.")
    formulas: dict[str, Literal["flesch", "atesman"]] = Field(
        default_factory=lambda: {"en": "flesch", "tr": "atesman"},
        description="Detected language → formula.",
    )
    default_formula: Literal["flesch", "atesman"] | None = Field(
        default=None, description="Formula for other languages (none: no score)."
    )


class ReadabilityProbe(Probe):
    """Computes a readability score of the sampled text for its detected language."""

    name: ClassVar[str] = "readability"
    provides: ClassVar[str] = "readability"
    version: ClassVar[str] = "0.1.0"
    Params = ReadabilityProbeParams
    params: ReadabilityProbeParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        samples = await ctx.samples(self.params.sample_pages)
        language = await ctx.require("language")  # evidence of another probe, collected on demand
        primary = None
        if language is not None and not language.is_error:
            primary = language.data.get("primary")
        formula = self.params.formulas.get(primary or "", self.params.default_formula)
        stats = text_statistics("\n\n".join(s.text for s in samples if s.text), primary)
        score = None
        if formula and stats["words"] >= self.params.min_words and stats["sentences"]:
            score = round(FORMULAS[formula](stats), 2)
        data = {"language": primary, "formula": formula, "score": score, "pages": len(samples), **stats}
        return self.draft(
            ctx,
            data,
            artifacts=[s.artifact for s in samples],
            derived_from=[language.id] if language is not None else [],
            confidence=0.8 if score is not None else 0.3,
            method="derived",
        )


class ReadabilityCriterionParams(Params):
    pass_score: float = Field(default=50.0, description="At or above: pass.")
    fail_score: float = Field(default=30.0, description="Below: fail; in between: warn.")
    on_unknown: Literal["unknown", "warn", "pass", "skipped"] = Field(
        default="unknown", description="Status when no score could be computed."
    )


class ReadabilityCriterion(Criterion):
    """Judges the readability score measured by the ``readability`` probe."""

    name: ClassVar[str] = "readability"
    version: ClassVar[str] = "0.1.0"
    requires: ClassVar[tuple[str, ...]] = ("readability",)
    Params = ReadabilityCriterionParams
    params: ReadabilityCriterionParams

    def evaluate(self, ctx: CriterionContext) -> CriterionResult:
        missing = self.missing(ctx, "readability")
        if missing is not None:
            return missing
        data = ctx.data("readability") or {}
        cite = ctx.ids("readability")
        value = data.get("score")
        if value is None:
            reason = "no formula for this language" if not data.get("formula") else "not enough text"
            return self.result(self.params.on_unknown, confidence=0.3, message=reason, evidence=cite)
        if value >= self.params.pass_score:
            status = Status.PASS
        elif value >= self.params.fail_score:
            status = Status.WARN
        else:
            status = Status.FAIL
        return self.result(
            status,
            score=value / 100.0,
            confidence=0.8,
            message=f"{data['formula']} readability {value:.1f} ({data['words']} words)",
            details={"score": value, "formula": data["formula"], "language": data.get("language")},
            evidence=cite,
        )
