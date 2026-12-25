"""File formats: what a file of a record can say about its text, and its text by format."""

from __future__ import annotations

import csv
import html
import itertools
import json
import re
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from source_discovery.core.text import decode_bytes, strip_tags

# File extensions by what a record's file can say about its text.
TEXT_EXTENSIONS = frozenset(
    {"txt", "text", "csv", "tsv", "tab", "json", "jsonl", "ndjson", "xml", "tei", "html", "htm", "xhtml", "md",
     "markdown", "rst", "srt", "vtt", "conllu", "conll", "tex", "sgml",
     # Linked data: its literals are words, labels and definitions (dictionaries, thesauri, knowledge bases).
     "ttl", "nt", "nq", "n3", "trig", "rdf", "owl", "jsonld"}
)  # fmt: skip
ARCHIVE_EXTENSIONS = frozenset({"zip", "gz", "tgz", "bz2", "tbz2", "xz", "txz", "zst", "7z", "rar", "tar"})
DOCUMENT_EXTENSIONS = frozenset({"pdf", "doc", "docx", "docm", "odt", "rtf", "epub", "ppt", "pptx", "odp"})
# Spreadsheets and tabular data: they may hold text (answers, word lists, Parquet text columns).
TABLE_EXTENSIONS = frozenset(
    {"xlsx", "xls", "ods", "parquet", "arrow", "feather", "avro", "orc", "sqlite", "sqlite3", "db", "sav", "dta",
     "rdata", "rda", "rds"}
)  # fmt: skip
# Documentation, not content: README.md, LICENSE.txt, CITATION.cff …
_META_FILE = re.compile(
    r"^(?:readme|license|licence|copying|citation|changelog|codemeta|metadata|notice|authors)\b", re.IGNORECASE
)
_JSON_STRING = re.compile(r'"((?:[^"\\]|\\.){20,})"')
_JSON_SPACE = re.compile(r"[ \t\n\r]*")
_SPACES = re.compile(r"[ \t]{2,}|\t")  # a run becomes one space; a lone space is left as it is
_BLANK = re.compile(r"\n\s*\n+")
_ASCII_LETTER = re.compile(r"[A-Za-z]")
_MAX_ROWS = 5000  # lines of JSON Lines, items of a JSON array
_MAX_TABLE_ROWS = 100_000  # rows of a CSV file
_WHOLE_JSON = 4_000_000  # characters of a JSON object parsed whole; past that, its string literals


def file_role(name: str) -> str:
    """``text``, ``archive``, ``document``, ``table``, ``meta`` or ``other`` (audio, images, code …)."""
    base = name.rsplit("/", 1)[-1]
    extension = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    if _META_FILE.match(base):
        return "meta"
    if extension in TEXT_EXTENSIONS:
        return "text"
    if extension in ARCHIVE_EXTENSIONS:
        return "archive"
    if extension in DOCUMENT_EXTENSIONS:
        return "document"
    if extension in TABLE_EXTENSIONS:
        return "table"
    return "other"


def file_text(name: str, body: str, *, max_chars: int, complete: bool = True) -> str:
    """The natural-language text of a file, by format (tabular cells, JSON strings, markup-free text).

    Only as much of *body* is read as its first *max_chars* characters of text need: a body
    can be 16 MB of decompressed text, and it is read in the engine's event loop.
    """
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension in ("json", "jsonl", "ndjson"):
        text = row_text(_json_rows(body, whole=extension == "json" and complete), max_chars)
        if not text:  # truncated or malformed JSON: its long string literals
            text = row_text(_json_strings(body[: max_chars * 4]), max_chars)
        return text
    if extension in ("csv", "tsv", "tab"):
        sample = body[:4096]
        delimiter = "\t" if extension in ("tsv", "tab") or sample.count("\t") > sample.count(",") else ","
        if extension == "csv" and sample.count(";") > max(sample.count(","), sample.count("\t")):
            delimiter = ";"
        return _table_text(body, max_chars, delimiter)
    if extension in ("html", "htm", "xhtml"):
        from source_discovery.core.text import HtmlDocument

        return _prefix_text(body, max_chars, lambda part: HtmlDocument(part).main_text(), markup=True)
    if extension in ("ttl", "nt", "nq", "n3", "trig"):
        literals = (_unescape_literal(match.group(1)) for match in _RDF_LITERAL.finditer(body[: max_chars * 20]))
        return "\n".join(lit for lit in literals if any(ch.isalpha() for ch in lit))[:max_chars]
    if extension == "jsonld":
        return file_text("data.json", body, max_chars=max_chars, complete=complete)
    if extension in ("xml", "tei", "sgml", "rdf", "owl"):
        return _prefix_text(body, max_chars, lambda part: _clean(html.unescape(strip_tags(part))), markup=True)
    return _prefix_text(body, max_chars, _clean, markup=False)


def _clean(text: str) -> str:
    return _BLANK.sub("\n\n", _SPACES.sub(" ", text)).strip()


def _prefix_text(body: str, max_chars: int, convert: Callable[[str], str], *, markup: bool) -> str:
    """``convert(body)[:max_chars]``, converting only as much of *body* as that takes.

    The part converted grows from the start of *body* until its text is long enough; with
    *markup* it ends after a tag, so no tag or entity is cut in two. Cleaned text (tags
    stripped or not) of such a part is the start of the whole body's, so the result is the
    same. Converting all of a 16 MB body for 40,000 characters took 150 MB and 2 s.
    """
    size = max(max_chars * 4, 1 << 16)
    while True:
        whole = size >= len(body)
        part = body if whole else body[:size]
        if markup and not whole:
            part = part[: part.rfind(">") + 1]
        text = convert(part)
        if whole or len(text) >= max_chars:
            return text[:max_chars]
        size *= 4


def _lines(body: str) -> Iterator[str]:
    """The lines of *body* with their ends, one at a time: a list of them all, or a
    ``StringIO`` (four bytes a character), took several times the body's memory."""
    start, size = 0, len(body)
    while start < size:
        end = body.find("\n", start)
        end = size if end < 0 else end + 1
        yield body[start:end]
        start = end


def _table_text(body: str, max_chars: int, delimiter: str) -> str:
    """The long cells of a CSV file, else all its cells with letters in them."""
    long_cells: list[str] = []
    all_cells: list[str] = []
    chars = 0  # in all_cells: adding them up again for each row took 20 s for 60,000 short rows
    try:
        for row in itertools.islice(csv.reader(_lines(body), delimiter=delimiter), _MAX_TABLE_ROWS):
            for cell in row:
                cell = cell.strip()
                if _ASCII_LETTER.search(cell) if cell.isascii() else any(ch.isalpha() for ch in cell):
                    all_cells.append(cell)
                    chars += len(cell)
                    if len(cell) >= 20 and not cell.startswith(("http://", "https://")):
                        long_cells.append(cell)
            if chars > max_chars * 2:
                break
    except csv.Error:
        pass
    text = "\n".join(long_cells)
    return (text if len(text) >= 200 else " ".join(all_cells))[:max_chars]


def _json_rows(body: str, *, whole: bool) -> Iterator[Any]:
    """The rows of a JSON file, decoded as they are read: the items of a top-level array,
    a JSON object (if not too large), or the lines of JSON Lines and of a file cut short."""
    if whole:
        start = _JSON_SPACE.match(body).end()  # type: ignore[union-attr]  # always matches
        if body.startswith("[", start):
            yield from itertools.islice(_array_items(body, start), _MAX_ROWS)
        elif len(body) <= _WHOLE_JSON:
            try:
                yield json.loads(body)
            except ValueError:
                return
        return
    for line in itertools.islice(_lines(body), _MAX_ROWS):
        try:
            yield json.loads(line)
        except ValueError:
            continue


def _array_items(body: str, start: int) -> Iterator[Any]:
    """The items of the JSON array at *start*, one at a time; they end at the first error."""
    decoder = json.JSONDecoder()
    index = _JSON_SPACE.match(body, start + 1).end()  # type: ignore[union-attr]
    while index < len(body) and body[index] != "]":
        try:
            item, index = decoder.raw_decode(body, index)
        except ValueError:
            return
        yield item
        index = _JSON_SPACE.match(body, index).end()  # type: ignore[union-attr]
        if not body.startswith(",", index):
            return
        index = _JSON_SPACE.match(body, index + 1).end()  # type: ignore[union-attr]


def _json_strings(body: str) -> Iterator[str]:
    for match in _JSON_STRING.finditer(body):
        try:
            yield json.loads(f'"{match.group(1)}"')
        except ValueError:
            continue


_RDF_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"(?:@[A-Za-z]+(?:-[A-Za-z0-9]+)*|\^\^)?')


def _unescape_literal(value: str) -> str:
    try:
        return str(json.loads(f'"{value}"'))
    except ValueError:
        return value


def row_text(rows: Iterable[Any], max_chars: int, min_length: int = 20) -> str:
    """Join the string values of dataset rows (dicts) into one text sample."""
    parts: list[str] = []
    total = 0

    def collect(value: Any) -> None:
        nonlocal total
        if total >= max_chars:
            return
        if isinstance(value, str):
            value = value.strip()
            if len(value) >= min_length and not value.startswith(("http://", "https://", "data:")):
                parts.append(value)
                total += len(value) + 2
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value[:50]:
                collect(item)

    for row in rows:
        collect(row.get("row", row) if isinstance(row, dict) else row)
        if total >= max_chars:
            break
    return "\n\n".join(parts)[:max_chars]


def decode_text(data: bytes, *, complete: bool = True) -> str:
    """Text of the bytes of a file (BOM, UTF-8, else windows-1254/1252); *data* may be cut short."""
    if not complete:
        # A prefix may end inside a multi-byte UTF-8 character: drop the partial character.
        for cut in range(1, 4):
            if len(data) > cut and (data[-cut] & 0xC0) == 0xC0:
                data = data[:-cut]
                break
    return decode_bytes(data)[0]
