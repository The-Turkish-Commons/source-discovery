"""Language code normalisation (ISO 639-1 / 639-2 / 639-3, BCP 47 tags, names)."""

from __future__ import annotations

import re

from source_discovery.core.text import normalize_token

# iso639-1, iso639-3, alternative codes (639-2/B etc.), names (English + endonym)
_TABLE: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("af", "afr", (), ("afrikaans",)),
    ("am", "amh", (), ("amharic", "አማርኛ")),
    ("ar", "ara", ("arb",), ("arabic", "العربية")),
    ("az", "aze", ("azj", "azb"), ("azerbaijani", "azərbaycanca", "azərbaycan dili")),
    ("be", "bel", (), ("belarusian", "беларуская")),
    ("bg", "bul", (), ("bulgarian", "български")),
    ("bn", "ben", (), ("bengali", "bangla", "বাংলা")),
    ("bs", "bos", (), ("bosnian", "bosanski")),
    ("ca", "cat", (), ("catalan", "català")),
    ("cs", "ces", ("cze",), ("czech", "čeština")),
    ("cy", "cym", ("wel",), ("welsh", "cymraeg")),
    ("da", "dan", (), ("danish", "dansk")),
    ("de", "deu", ("ger",), ("german", "deutsch")),
    ("el", "ell", ("gre",), ("greek", "ελληνικά")),
    ("en", "eng", (), ("english",)),
    ("eo", "epo", (), ("esperanto",)),
    ("es", "spa", (), ("spanish", "español", "castellano")),
    ("et", "est", ("ekk",), ("estonian", "eesti")),
    ("eu", "eus", ("baq",), ("basque", "euskara")),
    ("fa", "fas", ("per", "pes"), ("persian", "farsi", "فارسی")),
    ("fi", "fin", (), ("finnish", "suomi")),
    ("fr", "fra", ("fre",), ("french", "français")),
    ("ga", "gle", (), ("irish", "gaeilge")),
    ("gl", "glg", (), ("galician", "galego")),
    ("he", "heb", ("iw",), ("hebrew", "עברית")),
    ("hi", "hin", (), ("hindi", "हिन्दी")),
    ("hr", "hrv", (), ("croatian", "hrvatski")),
    ("hu", "hun", (), ("hungarian", "magyar")),
    ("hy", "hye", ("arm",), ("armenian", "հայերեն")),
    ("id", "ind", ("in",), ("indonesian", "bahasa indonesia")),
    ("is", "isl", ("ice",), ("icelandic", "íslenska")),
    ("it", "ita", (), ("italian", "italiano")),
    ("ja", "jpn", (), ("japanese", "日本語")),
    ("ka", "kat", ("geo",), ("georgian", "ქართული")),
    ("kk", "kaz", (), ("kazakh", "қазақ тілі", "qazaq")),
    ("km", "khm", (), ("khmer",)),
    ("ko", "kor", (), ("korean", "한국어")),
    ("ku", "kur", ("kmr", "ckb"), ("kurdish", "kurdî", "kurmancî")),
    ("ky", "kir", (), ("kyrgyz", "kirghiz", "кыргызча")),
    ("la", "lat", (), ("latin", "latina")),
    ("lt", "lit", (), ("lithuanian", "lietuvių")),
    ("lv", "lav", ("lvs",), ("latvian", "latviešu")),
    ("mk", "mkd", ("mac",), ("macedonian", "македонски")),
    ("mn", "mon", ("khk",), ("mongolian", "монгол")),
    ("ms", "msa", ("may", "zsm"), ("malay", "bahasa melayu")),
    ("mt", "mlt", (), ("maltese", "malti")),
    ("nl", "nld", ("dut",), ("dutch", "nederlands")),
    ("no", "nor", ("nob", "nno", "nb", "nn"), ("norwegian", "norsk")),
    ("pl", "pol", (), ("polish", "polski")),
    ("ps", "pus", (), ("pashto", "پښتو")),
    ("pt", "por", (), ("portuguese", "português")),
    ("ro", "ron", ("rum", "mo"), ("romanian", "română")),
    ("ru", "rus", (), ("russian", "русский")),
    ("sk", "slk", ("slo",), ("slovak", "slovenčina")),
    ("sl", "slv", (), ("slovenian", "slovene", "slovenščina")),
    ("sq", "sqi", ("alb",), ("albanian", "shqip")),
    ("sr", "srp", (), ("serbian", "српски", "srpski")),
    ("sv", "swe", (), ("swedish", "svenska")),
    ("sw", "swa", ("swh",), ("swahili", "kiswahili")),
    ("ta", "tam", (), ("tamil", "தமிழ்")),
    ("tg", "tgk", (), ("tajik", "тоҷикӣ")),
    ("th", "tha", (), ("thai", "ไทย")),
    ("tk", "tuk", (), ("turkmen", "türkmençe", "türkmen dili")),
    ("tr", "tur", (), ("turkish", "türkçe", "turkce")),
    ("tt", "tat", (), ("tatar", "татарча")),
    ("ug", "uig", (), ("uyghur", "uighur", "ئۇيغۇرچە")),
    ("uk", "ukr", (), ("ukrainian", "українська")),
    ("ur", "urd", (), ("urdu", "اردو")),
    ("uz", "uzb", ("uzn",), ("uzbek", "oʻzbekcha", "o'zbekcha")),
    ("vi", "vie", (), ("vietnamese", "tiếng việt")),
    ("zh", "zho", ("chi", "cmn"), ("chinese", "中文", "汉语", "漢語")),
)

_LOOKUP: dict[str, str] = {}
_TO_639_3: dict[str, str] = {}
for _one, _three, _alts, _names in _TABLE:
    _TO_639_3[_one] = _three
    for _key in (_one, _three, *_alts, *_names):
        _LOOKUP[normalize_token(_key)] = _one

# Historical / special codes that have no ISO 639-1 equivalent.
_SPECIAL = {"ota": "ota", "ottoman turkish": "ota", "osmanlıca": "ota", "osmanlica": "ota"}


def normalize_language(value: object) -> str | None:
    """Return a canonical language code (ISO 639-1 when it exists, else 639-3).

    Accepts ISO 639-1/2/3 codes in any case, BCP 47 tags (``tr-TR``, ``az-Latn``),
    English names and endonyms. Unknown values that look like a code are returned
    lower-cased; anything else yields ``None``.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    key = normalize_token(text)
    if key in _SPECIAL:
        return _SPECIAL[key]
    if key in _LOOKUP:
        return _LOOKUP[key]
    primary = re.split(r"[-_]", key, maxsplit=1)[0]
    if primary in _SPECIAL:
        return _SPECIAL[primary]
    if primary in _LOOKUP:
        return _LOOKUP[primary]
    if re.fullmatch(r"[a-z]{2,3}", primary):
        return primary
    return None


_SCRIPT = re.compile(r"[A-Z][a-z]{3}")  # ISO 15924 script subtags: Latn, Arab, Cyrl …


def known_language(value: object) -> str | None:
    """Like :func:`normalize_language`, but only for codes and names in the built-in table."""
    if value is None:
        return None
    key = normalize_token(str(value).strip())
    if key in _SPECIAL:
        return _SPECIAL[key]
    return _LOOKUP.get(key)


def config_languages(name: str) -> list[str]:
    """Languages of a dataset configuration named after them, else ``[]``.

    ``tr``, ``tur_Latn``, ``20231101.tr`` → ``[tr]``; ``en-tr`` → ``[en, tr]``; ``default``,
    ``pretrain`` or ``en.noblocklist`` → ``[]`` (every part must be a language, a script
    subtag or a number).
    """
    languages: list[str] = []
    for token in re.split(r"[._\-\s/]+", name.strip()):
        if not token or token.isdigit() or _SCRIPT.fullmatch(token):
            continue
        code = known_language(token)
        if code is None:
            return []
        if code not in languages:
            languages.append(code)
    return languages


def to_iso639_3(code: str) -> str | None:
    """Convert a canonical code to ISO 639-3 (``tr`` → ``tur``)."""
    canonical = normalize_language(code)
    if canonical is None:
        return None
    return _TO_639_3.get(canonical, canonical if len(canonical) == 3 else None)


def normalize_languages(values: object) -> list[str]:
    """Normalise a scalar or list of language values, keeping order, dropping duplicates."""
    if values is None:
        return []
    items = values if isinstance(values, (list, tuple, set)) else re.split(r"[,;|]", str(values))
    result: list[str] = []
    for item in items:
        code = normalize_language(item)
        if code and code not in result:
            result.append(code)
    return result
