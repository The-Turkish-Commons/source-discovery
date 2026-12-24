"""Dependency-free language identification.

The built-in detector combines Unicode script statistics with stop-word frequencies
(the lists in ``data/stopwords.yaml``, extendable through profiles) and a few
distinctive letters. It is meant for page-level decisions ("is this site mostly
Turkish?"), not for short strings. When ``py3langid`` is installed it can be used
instead (``backend="py3langid"`` or ``"auto"``).
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from source_discovery.core.languages import normalize_language
from source_discovery.core.text import normalize_token, words

__all__ = ["Detection", "detect_language", "detect_page_language", "line_shares", "prose_text"]

# Scripts that identify a single language well enough.
_SCRIPT_LANGUAGE = {
    "GREEK": "el",
    "HEBREW": "he",
    "HANGUL": "ko",
    "HIRAGANA": "ja",
    "KATAKANA": "ja",
    "THAI": "th",
    "GEORGIAN": "ka",
    "ARMENIAN": "hy",
    "BENGALI": "bn",
    "TAMIL": "ta",
    "TELUGU": "te",
    "GUJARATI": "gu",
    "GURMUKHI": "pa",
    "KANNADA": "kn",
    "MALAYALAM": "ml",
    "SINHALA": "si",
    "KHMER": "km",
    "LAO": "lo",
    "MYANMAR": "my",
    "ETHIOPIC": "am",
    "TIBETAN": "bo",
    "DEVANAGARI": "hi",
    "CJK": "zh",
}

# Distinctive letters: (language, letters, weight per occurrence ratio).
_DISTINCTIVE: dict[str, tuple[str, ...]] = {
    "tr": ("ğ", "ı", "ş", "İ"),
    "az": ("ə", "Ə"),
    "de": ("ß",),
    "pl": ("ł", "ą", "ę", "ś", "ź", "ż", "ć", "ń"),
    "es": ("ñ", "¿", "¡"),
    "pt": ("ã", "õ"),
    "fr": ("œ", "è", "ê", "à"),
    "ro": ("ș", "ț", "ă"),
    "cs": ("ř", "ě", "ů"),
    "uk": ("ї", "є", "ґ"),
    "kk": ("ә", "ғ", "қ", "ң", "ө", "ұ", "һ"),
    "sr": ("ђ", "ћ", "џ", "љ", "њ", "ј"),
    "fa": ("پ", "چ", "ژ", "گ"),
    "ur": ("ٹ", "ڈ", "ڑ", "ں", "ے"),
    "sv": ("å",),
    "is": ("ð", "þ"),
    "vi": ("ơ", "ư", "đ"),
}


@dataclass
class Detection:
    language: str | None
    confidence: float
    scores: dict[str, float]
    method: str

    def to_dict(self) -> dict[str, object]:
        return {
            "language": self.language,
            "confidence": round(self.confidence, 3),
            "scores": {k: round(v, 4) for k, v in sorted(self.scores.items(), key=lambda kv: -kv[1])[:5]},
            "method": self.method,
        }


def _script_of(char: str) -> str | None:
    if not char.isalpha():
        return None
    try:
        name = unicodedata.name(char)
    except ValueError:
        return None
    if name.startswith("CJK"):
        return "CJK"
    return name.split(" ", 1)[0]


def _builtin(text: str, stopwords: Mapping[str, frozenset[str]], candidates: set[str] | None) -> Detection:
    sample = text[:50_000]
    scripts: Counter[str] = Counter()
    for char in sample:
        script = _script_of(char)
        if script:
            scripts[script] += 1
    letters = sum(scripts.values())
    if letters == 0:
        return Detection(None, 0.0, {}, "builtin")
    dominant, dominant_count = scripts.most_common(1)[0]
    share = dominant_count / letters
    if dominant in ("HIRAGANA", "KATAKANA") or (
        dominant == "CJK" and (scripts["HIRAGANA"] + scripts["KATAKANA"]) > 0.05 * letters
    ):
        return Detection("ja", min(1.0, share + 0.2), {"ja": share}, "builtin:script")
    if dominant in _SCRIPT_LANGUAGE and dominant not in ("DEVANAGARI",):
        language = _SCRIPT_LANGUAGE[dominant]
        return Detection(language, share, {language: share}, "builtin:script")

    tokens = [normalize_token(w) for w in words(sample)]
    if not tokens:
        return Detection(None, 0.0, {}, "builtin")
    counts = Counter(tokens)
    total = len(tokens)
    lowered = sample.lower()
    scores: dict[str, float] = {}
    for language, vocabulary in stopwords.items():
        if candidates and language not in candidates:
            continue
        hits = sum(counts[w] for w in vocabulary if w in counts)
        score = hits / total
        letters_bonus = 0.0
        for letter in _DISTINCTIVE.get(language, ()):
            occurrences = lowered.count(letter.lower())
            if occurrences:
                letters_bonus += min(0.05, occurrences / max(1, letters) * 2)
        scores[language] = score + letters_bonus
    # Script-specific defaults when stop words are unavailable.
    if dominant == "CYRILLIC" and not any(scores.get(k, 0) > 0.05 for k in ("ru", "uk", "bg", "sr", "kk")):
        for language in ("uk", "kk", "sr"):
            if any(ch in lowered for ch in _DISTINCTIVE.get(language, ())):
                scores[language] = scores.get(language, 0.0) + 0.2
        scores.setdefault("ru", 0.05)
    if dominant == "ARABIC":
        for language in ("fa", "ur"):
            if any(ch in sample for ch in _DISTINCTIVE[language]):
                scores[language] = scores.get(language, 0.0) + 0.15
        scores.setdefault("ar", 0.05)
    if dominant == "DEVANAGARI":
        scores["hi"] = max(scores.get("hi", 0.0), 0.3)
    if not scores:
        return Detection(None, 0.0, {}, "builtin")
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    best, best_score = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0.0
    if best_score < 0.02:
        return Detection(None, 0.0, scores, "builtin")
    margin = (best_score - second) / best_score if best_score else 0.0
    confidence = max(0.0, min(1.0, 0.5 * margin + min(0.5, best_score * 1.5)))
    if total < 30:
        confidence *= total / 30
    return Detection(best, confidence, scores, "builtin")


_SEPARATOR_TOKENS = frozenset({"•", "·", "|", "∙", "◦", "▪", "►", "»", "«", "/", "–", "—", "-", ","})


def prose_text(text: str, *, min_chars: int = 100) -> str:
    """*text* without the lines that list names or letters in many languages and scripts.

    Portal pages (a wiki's main page, a dictionary's list of languages) consist largely of
    such lists — "Deutsch (Almanca) • 中文 (Çince) • …", "Аа Бб Вв …" — which a language
    identifier reads as some third language. Falls back to the whole text when too little
    remains.
    """
    kept: list[str] = []
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        separators = sum(1 for word in words if word in _SEPARATOR_TOKENS)
        if separators >= 2 and separators * 6 >= len(words):
            continue  # a list of names
        if len(words) >= 4 and sum(len(word) for word in words) / len(words) < 3:
            continue  # an alphabet
        kept.append(line)
    prose = "\n".join(kept)
    return prose if len(prose) >= min_chars else text


_IDENTIFIERS: dict[frozenset[str] | None, Any] = {}


def _py3langid_identifier(candidates: set[str] | None) -> Any:
    """A cached py3langid identifier with normalised probabilities (optionally restricted)."""
    key = frozenset(candidates) if candidates else None
    if key in _IDENTIFIERS:
        return _IDENTIFIERS[key]
    from py3langid.langid import MODEL_FILE, LanguageIdentifier

    # py3langid >= 0.4 offers from_model_file; older releases from_pickled_model.
    factory = getattr(LanguageIdentifier, "from_model_file", None) or getattr(
        LanguageIdentifier, "from_pickled_model", None
    )
    identifier = factory(MODEL_FILE, norm_probs=True) if factory is not None else None
    if identifier is not None and key:
        supported = sorted(code for code in key if code in identifier.nb_classes)
        if supported:
            identifier.set_languages(supported)
        else:
            identifier = None
    _IDENTIFIERS[key] = identifier
    return identifier


def _py3langid(text: str, candidates: set[str] | None) -> Detection | None:
    try:
        import py3langid  # noqa: F401
    except ImportError:
        return None
    identifier = _py3langid_identifier(candidates)
    if identifier is None:
        return None
    language, probability = identifier.classify(text[:50_000])
    code = normalize_language(str(language))
    probability = max(0.0, min(1.0, float(probability)))
    return Detection(code, probability, {code or str(language): probability}, "py3langid")


def detect_language(
    text: str,
    stopwords: Mapping[str, frozenset[str]],
    *,
    backend: str = "auto",
    candidates: set[str] | None = None,
) -> Detection:
    """Identify the language of *text*."""
    if not text or not text.strip():
        return Detection(None, 0.0, {}, backend)
    if backend in ("auto", "py3langid"):
        detection = _py3langid(text, candidates)
        if detection is not None:
            return detection
        if backend == "py3langid":
            raise ImportError("py3langid is not installed (pip install 'source-discovery[lang]')")
    return _builtin(text, stopwords, candidates)


def line_shares(
    text: str,
    stopwords: Mapping[str, frozenset[str]],
    *,
    backend: str = "auto",
    candidates: set[str] | None = None,
    min_chars: int = 10,
    max_lines: int = 400,
) -> dict[str, float]:
    """Share of *text* in each language, detecting line by line (weighted by length)."""
    weights: dict[str, float] = {}
    lines = [line.strip() for line in text.splitlines() if len(line.strip()) >= min_chars][:max_lines]
    for line in lines:
        detection = detect_language(line, stopwords, backend=backend, candidates=candidates)
        if detection.language:
            weights[detection.language] = weights.get(detection.language, 0.0) + len(line) * max(
                detection.confidence, 0.1
            )
    total = sum(weights.values())
    return {lang: weight / total for lang, weight in weights.items()} if total else {}


def detect_page_language(
    text: str,
    stopwords: Mapping[str, frozenset[str]],
    *,
    backend: str = "auto",
    candidates: set[str] | None = None,
) -> Detection:
    """The language of a page, guarding against "third language" answers on mixed pages.

    A page that mixes languages (a dictionary entry with a translation table, an article
    full of foreign names) can be identified as a third language that hardly occurs in it
    (Turkish Wiktionary as Crimean Tatar). When line-by-line detection finds that language
    on less than a fifth of the text and another one on at least two fifths, the latter is
    the page's language.
    """
    whole = detect_language(text, stopwords, backend=backend, candidates=candidates)
    if not whole.language:
        return whole
    shares = line_shares(text, stopwords, backend=backend, candidates=candidates)
    if not shares:
        return whole
    top, top_share = max(shares.items(), key=lambda item: item[1])
    if top != whole.language and shares.get(whole.language, 0.0) < 0.2 and top_share >= 0.4:
        return Detection(top, round(top_share, 4), dict(shares), f"{whole.method}+lines")
    return whole
