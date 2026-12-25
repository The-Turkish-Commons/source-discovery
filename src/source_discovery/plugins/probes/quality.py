"""Text quality probe: heuristics in the spirit of Gopher, C4 and FineWeb filters.

The metrics are re-implemented from their published descriptions; thresholds live in
the ``quality`` criterion so that they can be tuned per profile.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, ClassVar

from pydantic import Field

from source_discovery.core.models import EvidenceDraft
from source_discovery.core.plugin import Params
from source_discovery.core.text import normalize_token, words
from source_discovery.verification.base import Probe, ProbeContext

_BULLETS = ("•", "-", "*", "·", "‣", "◦", "▪", "–", "—", "→")
_TERMINAL = (".", "!", "?", '"', "'", "”", "’", "…", ":", "»", ")")
_JS_WARNING = re.compile(
    r"enable javascript|javascript (is )?(required|disabled)|javascript'?i etkinleştir", re.IGNORECASE
)
_LOREM = re.compile(r"lorem ipsum", re.IGNORECASE)
_POLICY = re.compile(r"cookie|çerez|terms of use|kullanım koşulları|privacy policy|gizlilik", re.IGNORECASE)

DEFAULT_THRESHOLDS: dict[str, float] = {
    "min_words": 200,
    "min_mean_word_length": 3.0,
    "max_mean_word_length": 12.0,
    "max_symbol_ratio": 0.1,
    "max_bullet_lines": 0.9,
    "max_ellipsis_lines": 0.3,
    "min_stopword_ratio": 0.05,
    "min_alpha_ratio": 0.8,
    "max_duplicate_lines": 0.3,
    "min_terminal_lines": 0.12,
    "max_short_lines": 0.67,
    "max_link_text_ratio": 0.6,
}


def text_metrics(texts: list[str], stopwords: frozenset[str] | None) -> dict[str, Any]:
    lines = [line.strip() for text in texts for line in text.splitlines() if line.strip()]
    tokens = [t for text in texts for t in text.split()]
    word_list = [w for text in texts for w in words(text)]
    total_words = len(word_list)
    line_count = len(lines) or 1
    token_count = len(tokens) or 1
    counts = Counter(lines)
    duplicate_lines = sum(c for c in counts.values() if c > 1)
    metrics: dict[str, Any] = {
        "words": total_words,
        "lines": len(lines),
        "mean_word_length": round(sum(len(w) for w in word_list) / total_words, 3) if total_words else 0.0,
        "symbol_ratio": round(sum(t.count("#") + t.count("...") + t.count("…") for t in tokens) / token_count, 4),
        "bullet_lines": round(sum(1 for line in lines if line.startswith(_BULLETS)) / line_count, 4),
        "ellipsis_lines": round(sum(1 for line in lines if line.endswith(("...", "…"))) / line_count, 4),
        "alpha_ratio": round(sum(1 for t in tokens if any(ch.isalpha() for ch in t)) / token_count, 4),
        "duplicate_lines": round(duplicate_lines / line_count, 4),
        "terminal_lines": round(sum(1 for line in lines if line.endswith(_TERMINAL)) / line_count, 4),
        "short_lines": round(sum(1 for line in lines if len(line) < 30) / line_count, 4),
        "unique_word_ratio": round(len({normalize_token(w) for w in word_list}) / total_words, 4)
        if total_words
        else 0.0,
        "lorem_ipsum": any(_LOREM.search(t) for t in texts),
        "javascript_warning": any(_JS_WARNING.search(t) for t in texts),
        "curly_brackets": sum(t.count("{") for t in texts),
        "policy_lines": round(sum(1 for line in lines if _POLICY.search(line)) / line_count, 4),
    }
    if stopwords:
        hits = sum(1 for w in word_list if normalize_token(w) in stopwords)
        metrics["stopword_ratio"] = round(hits / total_words, 4) if total_words else 0.0
    else:
        metrics["stopword_ratio"] = None
    return metrics


def evaluate_thresholds(metrics: dict[str, Any], thresholds: dict[str, float]) -> tuple[float, list[str]]:
    """Return a 0–1 score (share of checks passed) and the list of failed checks."""
    checks = {
        "min_words": lambda t: metrics["words"] >= t,
        "min_mean_word_length": lambda t: metrics["mean_word_length"] >= t,
        "max_mean_word_length": lambda t: metrics["mean_word_length"] <= t,
        "max_symbol_ratio": lambda t: metrics["symbol_ratio"] <= t,
        "max_bullet_lines": lambda t: metrics["bullet_lines"] <= t,
        "max_ellipsis_lines": lambda t: metrics["ellipsis_lines"] <= t,
        "min_stopword_ratio": lambda t: metrics.get("stopword_ratio") is None or metrics["stopword_ratio"] >= t,
        "min_alpha_ratio": lambda t: metrics["alpha_ratio"] >= t,
        "max_duplicate_lines": lambda t: metrics["duplicate_lines"] <= t,
        "min_terminal_lines": lambda t: metrics["terminal_lines"] >= t,
        "max_short_lines": lambda t: metrics["short_lines"] <= t,
        "max_link_text_ratio": lambda t: metrics.get("link_text_ratio", 0.0) <= t,
    }
    failed: list[str] = []
    evaluated = 0
    for name, threshold in thresholds.items():
        check = checks.get(name)
        if check is None:
            continue
        evaluated += 1
        if not check(threshold):
            failed.append(name)
    flags = [f for f in ("lorem_ipsum", "javascript_warning") if metrics.get(f)]
    score = (evaluated - len(failed)) / evaluated if evaluated else 0.0
    if flags:
        score *= 0.5
    return round(score, 4), failed + flags


class QualityParams(Params):
    sample_pages: int | None = None
    thresholds: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))


class QualityProbe(Probe):
    """Computes text quality metrics over the landing page and sampled pages."""

    name: ClassVar[str] = "quality"
    provides: ClassVar[str] = "quality"
    version: ClassVar[str] = "1.0.0"
    Params = QualityParams
    params: QualityParams

    async def collect(self, ctx: ProbeContext) -> EvidenceDraft:
        samples = await ctx.samples(self.params.sample_pages)
        language = await ctx.require("language")
        primary = None
        if language is not None and not language.is_error:
            primary = language.data.get("primary")
        stopwords = ctx.knowledge.stopwords.get(primary) if primary else None
        texts = [s.text for s in samples if s.text]
        metrics = text_metrics(texts, stopwords)
        ratios = [s.document.main_link_text_ratio() for s in samples if s.document is not None]
        metrics["link_text_ratio"] = round(sum(ratios) / len(ratios), 4) if ratios else 0.0
        score, failed = evaluate_thresholds(metrics, self.params.thresholds)
        data = {
            "pages": len(samples),
            "scope": ctx.scope,
            "basis": "content" if any(s.kind == "content" for s in samples) else "pages",
            "ocr_samples": sum(1 for s in samples if s.ocr),
            "language": primary,
            "metrics": metrics,
            "failed_checks": failed,
            "score": score if texts else None,
            "render": ctx.render_state(),
        }
        derived = [language.id] if language else []
        return self.draft(
            ctx,
            data,
            artifacts=[s.artifact for s in samples],
            derived_from=derived,
            method="heuristic",
            confidence=min(1.0, metrics["words"] / 500) if texts else 0.0,
        )
