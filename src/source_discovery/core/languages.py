"""Language code normalisation (ISO 639-1 / 639-2 / 639-3, BCP 47 tags, names)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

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


def tag_language(tag: object) -> str | None:
    """The language of a BCP 47 tag (``tr-TR``, ``az-Latn-AZ``, ``en_us``) in the built-in table."""
    if tag is None:
        return None
    text = str(tag).strip()
    return known_language(text) or known_language(re.split(r"[-_]", text, maxsplit=1)[0])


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


# Words of file and directory names that say nothing about the language of the content.
_NAME_NOISE = frozenset(
    {
        "data",
        "dataset",
        "datasets",
        "corpus",
        "corpora",
        "train",
        "training",
        "test",
        "testing",
        "dev",
        "valid",
        "validation",
        "val",
        "split",
        "splits",
        "part",
        "parts",
        "shard",
        "shards",
        "chunk",
        "chunks",
        "sample",
        "samples",
        "full",
        "all",
        "clean",
        "cleaned",
        "raw",
        "dedup",
        "filtered",
        "text",
        "texts",
        "txt",
        "doc",
        "docs",
        "document",
        "documents",
        "sentence",
        "sentences",
        "para",
        "paragraphs",
        "article",
        "articles",
        "of",
        "and",
        "pages",
        "wiki",
        "wikipedia",
        "web",
        "crawl",
        "common",
        "meta",
        "metadata",
        "json",
        "jsonl",
        "ndjson",
        "csv",
        "tsv",
        "parquet",
        "arrow",
        "xml",
        "tfrecord",
        "gz",
        "bz2",
        "xz",
        "zst",
        "zstd",
        "zip",
        "tar",
        "tgz",
        "final",
        "latest",
        "version",
        "release",
        "subset",
        "default",
        "monolingual",
        "multilingual",
        "mono",
        "lang",
        "language",
        "languages",
    }
)
_NAME_EXTENSIONS = frozenset(
    {
        "txt",
        "text",
        "json",
        "jsonl",
        "ndjson",
        "csv",
        "tsv",
        "parquet",
        "arrow",
        "xml",
        "html",
        "htm",
        "md",
        "gz",
        "bz2",
        "xz",
        "zst",
        "zstd",
        "lz4",
        "zip",
        "tar",
        "tgz",
        "tbz2",
        "txz",
        "7z",
        "rar",
        "tfrecord",
        "ttl",
        "nt",
        "nq",
        "n3",
        "trig",
        "rdf",
        "owl",
        "jsonld",
        "conllu",
        "conll",
        "pdf",
        "docx",
        "odt",
        "epub",
        "rtf",
        "xlsx",
        "ods",
        "srt",
        "vtt",
        "sqlite",
        "db",
        "h5",
        "pkl",
        "npy",
        "npz",
        "bin",
        "vec",
        "mat",
    }
)


def _strip_extensions(name: str) -> str:
    while "." in name:
        stem, extension = name.rsplit(".", 1)
        if extension.lower() not in _NAME_EXTENSIONS or not stem:
            break
        name = stem
    return name


def name_languages(name: str) -> list[str]:
    """Languages a file or directory name stands for, else ``[]``.

    ``tr``, ``turkish/``, ``data/tr/``, ``tr-00000-of-01119.jsonl``, ``wikipedia.tr.jsonl``,
    ``c4-tr.tfrecord-00000-of-01024.json.gz`` → ``[tr]``; ``en-tr.tsv`` → ``[en, tr]``;
    ``readme.md``, ``scripts/`` or ``news_2023.csv`` → ``[]``: every word of the name must be a
    language, a script subtag, a number, a shard label or a generic word such as ``train``.
    Only two- and three-letter codes and language names count, so that ``is`` or ``it`` in a
    longer name are languages only when nothing else in the name contradicts it.
    """
    base = _strip_extensions(name.strip().rstrip("/").rsplit("/", 1)[-1])
    languages: list[str] = []
    for token in re.split(r"[._\-\s]+", base):
        lowered = token.lower()
        if not token or any(ch.isdigit() for ch in token) or _SCRIPT.fullmatch(token):
            continue
        if lowered in _NAME_NOISE:
            continue
        code = known_language(lowered)
        if code is None:
            return []
        if code not in languages:
            languages.append(code)
    return languages


_NAME_SEPARATOR = re.compile(r"[._\-\s]")


def sibling_languages(names: list[str]) -> dict[str, list[str]]:
    """Languages of each of a directory's entries, reading what distinguishes them.

    The prefix and suffix that names with the same extensions share (cut at word
    boundaries) are set aside first: ``dbnary_tr.ttl.bz2`` and ``dbnary_en.ttl.bz2`` differ
    only by ``tr`` and ``en``. Languages in the shared part count too (``x.en-tr.tsv`` and
    ``x.de-tr.tsv`` are ``[en, tr]`` and ``[de, tr]``).
    """
    bases = {name: name.strip().rstrip("/").rsplit("/", 1)[-1] for name in names}
    groups: dict[str, list[str]] = {}
    for name, base in bases.items():
        groups.setdefault(base[len(_strip_extensions(base)) :].lower(), []).append(name)
    found: dict[str, list[str]] = {}
    for members in groups.values():
        prefix = suffix = ""
        if len(members) >= 2:
            values = [bases[name] for name in members]
            prefix = _common_prefix(values)
            prefix = prefix[: max((m.end() for m in _NAME_SEPARATOR.finditer(prefix)), default=0)]
            suffix = _common_prefix([value[len(prefix) :][::-1] for value in values])[::-1]
            first = _NAME_SEPARATOR.search(suffix)
            suffix = suffix[first.start() :] if first else ""
        shared = [*name_languages(prefix), *name_languages(suffix)] if prefix or suffix else []
        for name in members:
            base = bases[name]
            middle = base[len(prefix) : len(base) - len(suffix)]
            languages = (name_languages(middle) if middle else []) or name_languages(base)
            found[name] = list(dict.fromkeys([*languages, *shared]))
    return found


def _common_prefix(values: list[str]) -> str:
    first, last = min(values), max(values)
    size = 0
    while size < min(len(first), len(last)) and first[size] == last[size]:
        size += 1
    return first[:size]


def language_parts(
    entries: list[tuple[str, int]],
    languages: dict[str, list[str]] | None = None,
    *,
    min_share: float = 0.5,
    by_count: bool = False,
) -> dict[str, dict[str, Any]]:
    """Sizes per language of a record split into files or directories named after languages.

    *entries* are ``(name, size)``; *languages* maps names to their languages (by default
    :func:`sibling_languages`). Returns ``{language: {"bytes", "files", "separate"}}`` when
    at least two languages are named and the named entries hold at least *min_share* of the
    bytes (or of the entries, when no size is known or *by_count*: folders have no size),
    else ``{}``. A file in two languages (a parallel corpus) counts half for each; only
    entries in one language are listed as ``separate`` parts.
    """
    if languages is None:
        languages = sibling_languages([name for name, _size in entries])
    parts: dict[str, dict[str, Any]] = {}
    total = sum(max(0, size) for _name, size in entries)
    named_bytes = named_entries = 0
    for name, size in entries:
        found = languages.get(name) or []
        if not found:
            continue
        named_entries += 1
        named_bytes += max(0, size)
        for code in found:
            part = parts.setdefault(code, {"bytes": 0, "files": 0, "separate": []})
            part["bytes"] += round(max(0, size) / len(found))
            part["files"] += 1
            if len(found) == 1 and len(part["separate"]) < 10:
                part["separate"].append(name)
    if len(parts) < 2:
        return {}
    if by_count or not total:
        if named_entries < min_share * len(entries):
            return {}
    elif named_bytes < min_share * total:
        return {}
    return parts


def path_languages(paths: list[str]) -> dict[str, list[str]]:
    """Languages of the files of an archive or repository, by their folders and names.

    ``corpus/tr/news.txt`` and ``corpus/en/news.txt`` are in Turkish and English; so are
    ``dialogs/TR_bank.json`` and ``dialogs/EN_bank.json``. Each folder's entries are read
    together (:func:`sibling_languages`); the deepest folder or name that is a language wins.
    """
    children: dict[str, set[str]] = {}
    split = {path: [part for part in path.split("/") if part] for path in paths}
    for parts in split.values():
        for depth, part in enumerate(parts):
            parent = "/".join(parts[:depth])
            children.setdefault(parent, set()).add(part + ("/" if depth < len(parts) - 1 else ""))
    named: dict[tuple[str, str], list[str]] = {}
    for parent, names in children.items():
        for name, languages in sibling_languages(sorted(names)).items():
            if languages:
                named[(parent, name)] = languages
    found: dict[str, list[str]] = {}
    for path, parts in split.items():
        codes: list[str] = []
        for depth, part in enumerate(parts):
            entry = (("/".join(parts[:depth])), part + ("/" if depth < len(parts) - 1 else ""))
            codes = named.get(entry) or codes
        found[path] = codes
    return found


_LANGUAGE_SEGMENT = re.compile(r"^/([A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?)(?:/|$)")


def path_language(url: str) -> str | None:
    """The language of a URL's first path segment (``/tr/…``, ``/en-us/…``), if it names one."""
    match = _LANGUAGE_SEGMENT.match(urlsplit(url).path)
    return tag_language(match.group(1)) if match else None
