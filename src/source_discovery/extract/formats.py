"""File formats: what a file of a record can say about its text, and its text by format."""

from __future__ import annotations

import csv
import html
import io
import json
import re
from typing import Any

from source_discovery.core.text import decode_bytes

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
_TAG = re.compile(r"<[^>]+>")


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
    """The natural-language text of a file, by format (tabular cells, JSON strings, markup-free text)."""
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension in ("json", "jsonl", "ndjson"):
        rows: list[Any] = []
        if extension == "json" and complete:
            try:
                rows = [json.loads(body)]
            except ValueError:
                rows = []
        else:
            for line in body.splitlines()[:5000]:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        text = row_text(rows, max_chars)
        if not text:  # truncated or malformed JSON: its long string literals
            strings = []
            for match in _JSON_STRING.finditer(body[: max_chars * 4]):
                try:
                    strings.append(json.loads(f'"{match.group(1)}"'))
                except ValueError:
                    continue
            text = row_text(strings, max_chars)
        return text
    if extension in ("csv", "tsv", "tab"):
        sample = body[:4096]
        delimiter = "\t" if extension in ("tsv", "tab") or sample.count("\t") > sample.count(",") else ","
        if extension == "csv" and sample.count(";") > max(sample.count(","), sample.count("\t")):
            delimiter = ";"
        reader = csv.reader(io.StringIO(body), delimiter=delimiter)
        long_cells: list[str] = []
        all_cells: list[str] = []
        try:
            for row in reader:
                for cell in row:
                    cell = cell.strip()
                    if any(ch.isalpha() for ch in cell):
                        all_cells.append(cell)
                        if len(cell) >= 20 and not cell.startswith(("http://", "https://")):
                            long_cells.append(cell)
                if sum(map(len, all_cells)) > max_chars * 2:
                    break
        except csv.Error:
            pass
        text = "\n".join(long_cells)
        return (text if len(text) >= 200 else " ".join(all_cells))[:max_chars]
    if extension in ("html", "htm", "xhtml"):
        from source_discovery.core.text import HtmlDocument

        return HtmlDocument(body).main_text()[:max_chars]
    if extension in ("ttl", "nt", "nq", "n3", "trig"):
        literals = (_unescape_literal(match.group(1)) for match in _RDF_LITERAL.finditer(body[: max_chars * 20]))
        return "\n".join(lit for lit in literals if any(ch.isalpha() for ch in lit))[:max_chars]
    if extension in ("xml", "tei", "sgml", "rdf", "owl"):
        text = html.unescape(_TAG.sub(" ", body))
    elif extension == "jsonld":
        return file_text("data.json", body, max_chars=max_chars, complete=complete)
    else:
        text = body
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()[:max_chars]


_RDF_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"(?:@[A-Za-z]+(?:-[A-Za-z0-9]+)*|\^\^)?')


def _unescape_literal(value: str) -> str:
    try:
        return str(json.loads(f'"{value}"'))
    except ValueError:
        return value


def row_text(rows: list[Any], max_chars: int, min_length: int = 20) -> str:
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
