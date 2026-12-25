"""Open one remote file of a record and say how much text it holds, with text samples.

* **zip**: the member list (by range requests: no download), the exact size of the text
  members, samples from the largest of them, and the text of one document member
  (PDF, Word …) extrapolated to the archive's other documents;
* **gzip / bzip2 / xz** (``corpus.txt.gz``, ``data.tar.xz`` …): the start of the stream,
  decompressed; its compression ratio extrapolates the text in the whole stream;
* **tar**: the members in the start of the archive;
* **Parquet**: the text columns and their sizes from the footer (no download), a sample
  from the first pages of the largest text column;
* **documents** (PDF, Word, OpenDocument, EPUB, RTF, Excel, PowerPoint): downloaded up to a
  size limit and parsed in a separate process; a long PDF is extrapolated from its first
  pages, and the scanned pages of a PDF without a text layer are read with OCR when it is
  available (some pages, extrapolated), or else reported as such.

Every number that was extrapolated instead of counted is marked (``exact=False``).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from source_discovery.core.languages import language_parts, path_languages
from source_discovery.extract.archives import (
    ZipMember,
    decompress_prefix,
    list_zip,
    read_zip_member,
    stream_kind,
    tar_members,
)
from source_discovery.extract.documents import Extracted, document_kind
from source_discovery.extract.formats import decode_text, file_role, file_text
from source_discovery.extract.parquet import parquet_info, sample_column
from source_discovery.extract.remote import FetchRange, RemoteError, RemoteFile

ExtractFn = Callable[[str, bytes], Awaitable[Extracted]]
_JUNK = ("__MACOSX/", ".DS_Store", "Thumbs.db", "desktop.ini")


@dataclass
class OpenLimits:
    block: int = 1 << 20  # bytes per range request, at least
    max_requests: int = 16  # range requests per file
    max_download: int = 50_000_000  # largest document read whole
    max_member_bytes: int = 4_000_000  # decompressed bytes sampled from one archive member
    max_inner_samples: int = 2  # text samples from inside one archive
    max_stream_input: int = 8_000_000  # compressed bytes read from the start of a stream
    max_output: int = 16_000_000  # decompressed bytes from one stream (decompression bomb guard)
    max_chars: int = 40_000
    min_text_average: float = 20.0  # Parquet: average bytes of a string column's values to count as text
    prefer_languages: tuple[str, ...] = ()  # archive members in these languages are sampled first
    large_file: int = 8_000_000  # a larger file read whole is read while holding one of `slots`
    slots: asyncio.Semaphore | None = None  # limits the large files held in memory at once


@dataclass
class InnerSample:
    name: str  # the member of an archive; empty for the file itself
    text: str
    ocr: bool = False  # read from scanned pages


@dataclass
class OpenedFile:
    """What one file holds."""

    name: str
    url: str
    size: int | None
    kind: str  # zip, gz, bz2, xz, tar, pdf, docx …
    text_bytes: int | None = None  # text (UTF-8 bytes) in the file
    exact: bool = False  # text_bytes was counted, not extrapolated
    scanned_bytes: int = 0  # documents without a text layer (scanned pages) whose text was not read
    ocr_bytes: int = 0  # the part of text_bytes read from scanned pages with OCR
    ocr_pages: int = 0  # scanned pages read
    ocr_confidence: float | None = None  # mean confidence of the words read (0–100)
    ocr_note: str | None = None  # why scanned pages were not read, or not all of them
    unopened_bytes: int = 0  # members that could not be opened (nested archives, other formats)
    members: int | None = None
    rows: int | None = None  # rows of a table (Parquet)
    text_columns: list[str] = field(default_factory=list)
    complete: bool = True  # every member was listed
    bytes_by_role: dict[str, int] = field(default_factory=dict)
    formats: dict[str, int] = field(default_factory=dict)  # extensions of members that hold no text
    unopened_formats: dict[str, int] = field(default_factory=dict)  # extensions of members not opened
    pages: int | None = None
    samples: list[InnerSample] = field(default_factory=list)
    requests: int = 0
    bytes_read: int = 0
    error: str | None = None
    # An archive split into folders or files per language: member bytes per language
    # (``{code: {"bytes", "files", "separate"}}``) out of ``language_bytes`` text-bearing bytes.
    languages: dict[str, dict[str, Any]] = field(default_factory=dict)
    language_bytes: int = 0

    def summary(self) -> dict[str, Any]:
        """The file's findings for an evidence record (no sample text)."""
        data: dict[str, Any] = {
            "file": self.name,
            "kind": self.kind,
            "size": self.size,
            "text_bytes": self.text_bytes,
            "exact": self.exact,
        }
        optional = {
            "scanned_bytes": self.scanned_bytes,
            "ocr_bytes": self.ocr_bytes,
            "ocr_pages": self.ocr_pages,
            "ocr_confidence": self.ocr_confidence,
            "ocr_note": self.ocr_note,
            "unopened_bytes": self.unopened_bytes,
            "members": self.members,
            "rows": self.rows,
            "text_columns": self.text_columns[:5],
            "pages": self.pages,
            "bytes_by_role": self.bytes_by_role,
            "formats": dict(sorted(self.formats.items(), key=lambda item: -item[1])[:5]),
            "unopened_formats": dict(sorted(self.unopened_formats.items(), key=lambda item: -item[1])[:5]),
            "samples": [sample.name or self.name for sample in self.samples],
            "error": self.error,
            "languages": self.languages,
            "language_bytes": self.language_bytes,
        }
        data.update({key: value for key, value in optional.items() if value})
        if not self.complete:
            data["complete"] = False
        data.update({"requests": self.requests, "bytes_read": self.bytes_read})
        return data


def container_kind(name: str) -> str | None:
    """How :func:`open_remote` can open a file named *name*, or ``None``."""
    base = name.rsplit("/", 1)[-1].lower()
    if base.endswith(".zip"):
        return "zip"
    if base.endswith(".parquet"):
        return "parquet"
    if base.endswith(".tar"):
        return "tar"
    stream = stream_kind(base)
    if stream:
        return stream[0]
    return document_kind(base)


def _extension(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else "(none)"


def _utf8_bytes(extracted: Extracted) -> int:
    chars = extracted.total_chars if extracted.total_chars is not None else len(extracted.text)
    if not extracted.text:
        return 0
    return round(chars * len(extracted.text.encode("utf-8")) / len(extracted.text))


def _note_ocr(opened: OpenedFile, extracted: Extracted, text_bytes: int) -> None:
    """Record what OCR read (*text_bytes* of the file's text), or why it did not."""
    if extracted.ocr_pages:
        if extracted.ocr_confidence is not None:  # the mean of the documents read, by their pages
            before = opened.ocr_pages if opened.ocr_confidence is not None else 0
            weighted = (opened.ocr_confidence or 0.0) * before + extracted.ocr_confidence * extracted.ocr_pages
            opened.ocr_confidence = round(weighted / (before + extracted.ocr_pages), 1)
        opened.ocr_bytes += text_bytes
        opened.ocr_pages += extracted.ocr_pages
    if extracted.ocr_error:
        opened.ocr_note = extracted.ocr_error


async def open_remote(
    name: str,
    url: str,
    size: int | None,
    *,
    fetch: FetchRange,
    extract: ExtractFn,
    limits: OpenLimits | None = None,
) -> OpenedFile:
    """Open the remote file *name* at *url*; never raises for a bad or unreadable file."""
    limits = limits or OpenLimits()
    kind = container_kind(name) or ""
    opened = OpenedFile(name=name, url=url, size=size, kind=kind)
    remote = RemoteFile(
        fetch, url, size, block=limits.block, max_requests=limits.max_requests, whole_file_limit=limits.max_download
    )
    try:
        if kind == "zip":
            await _open_zip(opened, remote, extract, limits)
        elif kind in ("gz", "bz2", "xz", "zst"):
            await _open_stream(opened, remote, extract, limits)
        elif kind == "parquet":
            await _open_parquet(opened, remote, limits)
        elif kind == "tar":
            data = await remote.read(0, limits.max_output)
            whole = remote.size is not None and len(data) >= remote.size
            await _open_tar(opened, data, remote.size, whole, extract, limits)
        elif kind:
            await _open_document(opened, remote, extract, limits)
        else:
            opened.error = "not an archive or document"
    except RemoteError as exc:
        opened.error = str(exc)
    except Exception as exc:  # untrusted input: report, never crash the verification
        opened.error = f"{type(exc).__name__}: {exc}"[:300]
    if opened.size is None:
        opened.size = remote.size
    opened.requests, opened.bytes_read = remote.requests, remote.bytes_read
    if opened.error and opened.text_bytes is None:
        opened.unopened_bytes = max(opened.unopened_bytes, opened.size or 0)
        opened.unopened_formats.setdefault(_extension(name), 1)
    return opened


def _count(counts: dict[str, int], name: str) -> None:
    extension = _extension(name)
    counts[extension] = counts.get(extension, 0) + 1


# -- zip ------------------------------------------------------------------------------
async def _open_zip(opened: OpenedFile, remote: RemoteFile, extract: ExtractFn, limits: OpenLimits) -> None:
    members, complete = await list_zip(remote)
    files = [m for m in members if not m.is_dir and not any(part in m.name for part in _JUNK)]
    opened.members, opened.complete = len(files), complete
    by_role: dict[str, list[ZipMember]] = {}
    for member in files:
        role = file_role(member.name)
        by_role.setdefault(role, []).append(member)
        opened.bytes_by_role[role] = opened.bytes_by_role.get(role, 0) + member.size
        if role == "other":
            _count(opened.formats, member.name)
    text_bytes = opened.bytes_by_role.get("text", 0)
    exact = complete
    # Members in the wanted languages first (an archive with a folder per language), then the largest.
    bearing = [m for role in ("text", "document", "table") for m in by_role.get(role, [])]
    named = path_languages([m.name for m in bearing])
    opened.languages = language_parts([(m.name, m.size) for m in bearing], named)
    opened.language_bytes = sum(m.size for m in bearing) if opened.languages else 0
    wanted = set(limits.prefer_languages)
    preferred = {name for name, codes in named.items() if opened.languages and wanted.intersection(codes)}
    order = {name: (name not in preferred) for name in named}
    for member in sorted(by_role.get("text", []), key=lambda m: (order.get(m.name, True), -m.size))[
        : limits.max_inner_samples
    ]:
        try:
            data, whole = await read_zip_member(remote, member, max_output=limits.max_member_bytes)
        except RemoteError as exc:
            opened.error = f"{member.name}: {exc}"
            continue
        text = file_text(member.name, decode_text(data, complete=whole), max_chars=limits.max_chars, complete=whole)
        if text.strip():
            opened.samples.append(InnerSample(member.name, text))
    # Documents and spreadsheets in the archive: read one, extrapolate to the others by size.
    readable = [
        m for role in ("document", "table") for m in by_role.get(role, []) if document_kind(m.name) and not m.encrypted
    ]
    unreadable = [m for role in ("document", "table", "archive") for m in by_role.get(role, []) if m not in readable]
    unopened = sum(m.size for m in unreadable)
    for member in unreadable:
        _count(opened.unopened_formats, member.name)
    if readable:
        documents = sum(m.size for m in readable)
        fits = [m for m in readable if m.size <= limits.max_download and m.compressed <= limits.max_download]
        extracted: Extracted | None = None
        chosen = min(fits, key=lambda m: (order.get(m.name, True), -m.size)) if fits else None
        if chosen is not None:
            try:
                async with _large_file_slot(limits, chosen.size):
                    data, whole = await read_zip_member(remote, chosen, max_output=chosen.size)
                    extracted = await extract(chosen.name, data) if whole else None
            except RemoteError as exc:
                opened.error = f"{chosen.name}: {exc}"
        if chosen is None or extracted is None or extracted.error or not chosen.size:
            unopened += documents
            for member in readable:
                _count(opened.unopened_formats, member.name)
        elif extracted.needs_ocr:
            opened.scanned_bytes += documents
            _note_ocr(opened, extracted, 0)
        else:
            share = _utf8_bytes(extracted) / chosen.size
            text_bytes += round(share * documents)
            _note_ocr(opened, extracted, round(share * documents))
            exact = exact and len(readable) == 1 and extracted.exact
            if extracted.text.strip() and len(opened.samples) < limits.max_inner_samples:
                opened.samples.append(InnerSample(chosen.name, extracted.text, ocr=bool(extracted.ocr_pages)))
    opened.text_bytes, opened.exact, opened.unopened_bytes = text_bytes, exact, unopened


# -- compressed streams -------------------------------------------------------------
async def _open_stream(opened: OpenedFile, remote: RemoteFile, extract: ExtractFn, limits: OpenLimits) -> None:
    kind, inner = stream_kind(opened.name) or (opened.kind, opened.name)
    data = await remote.read(0, limits.max_stream_input)
    size = remote.size
    output, consumed = decompress_prefix(data, kind, limits.max_output)
    whole = size is not None and consumed >= size and len(output) < limits.max_output
    # The whole stream decompressed, by the ratio of its start.
    total = len(output) if whole or not consumed or size is None else round(size * len(output) / consumed)
    if inner.lower().endswith(".tar") or output[257:262] == b"ustar":
        await _open_tar(opened, output, total, whole, extract, limits)
        return
    role = file_role(inner)
    opened.members = 1
    opened.bytes_by_role[role] = total
    if role in ("text", "meta"):
        text = file_text(inner, decode_text(output, complete=whole), max_chars=limits.max_chars, complete=whole)
        if text.strip():
            opened.samples.append(InnerSample(inner, text))
        opened.text_bytes, opened.exact = total, whole
    elif role in ("document", "table") and document_kind(inner) and whole:
        _document_result(opened, await extract(inner, output), len(output), inner)
    elif role in ("document", "table", "archive"):
        opened.unopened_bytes = size or 0
        opened.text_bytes = 0
        _count(opened.unopened_formats, inner)
    else:
        opened.formats[_extension(inner)] = 1
        opened.text_bytes, opened.exact = 0, True


# -- tar ------------------------------------------------------------------------------
async def _open_tar(
    opened: OpenedFile, data: bytes, total: int | None, whole: bool, extract: ExtractFn, limits: OpenLimits
) -> None:
    members = [m for m in tar_members(data) if not any(part in m[0] for part in _JUNK)]
    opened.members, opened.complete = len(members), whole
    if not members:
        raise RemoteError("no tar members found")
    for name, _content, declared in members:
        role = file_role(name)
        opened.bytes_by_role[role] = opened.bytes_by_role.get(role, 0) + declared
        if role == "other":
            _count(opened.formats, name)
        elif role in ("archive", "document", "table") and not document_kind(name):
            _count(opened.unopened_formats, name)
    seen = sum(declared for _name, _content, declared in members) or 1
    text_seen = opened.bytes_by_role.get("text", 0)
    texts = sorted((m for m in members if file_role(m[0]) == "text" and m[1]), key=lambda m: -len(m[1]))
    for name, content, declared in texts[: limits.max_inner_samples]:
        complete = len(content) >= declared
        text = file_text(name, decode_text(content, complete=complete), max_chars=limits.max_chars, complete=complete)
        if text.strip():
            opened.samples.append(InnerSample(name, text))
    documents = [
        m for m in members if file_role(m[0]) in ("document", "table") and document_kind(m[0]) and len(m[1]) >= m[2]
    ]
    document_text = 0
    document_bytes = sum(m[2] for m in members if file_role(m[0]) in ("document", "table"))
    if documents:
        name, content, declared = max(documents, key=lambda m: m[2])
        extracted = await extract(name, content)
        if extracted.needs_ocr:
            opened.scanned_bytes = document_bytes
            _note_ocr(opened, extracted, 0)
        elif not extracted.error and declared:
            document_text = round(_utf8_bytes(extracted) / declared * document_bytes)
            _note_ocr(opened, extracted, document_text)
            if extracted.text.strip() and len(opened.samples) < limits.max_inner_samples:
                opened.samples.append(InnerSample(name, extracted.text, ocr=bool(extracted.ocr_pages)))
    elif document_bytes:
        opened.unopened_bytes += document_bytes
        for name, _content, _declared in members:
            if file_role(name) in ("document", "table"):
                _count(opened.unopened_formats, name)
    if whole:
        opened.text_bytes, opened.exact = text_seen + document_text, not document_text
    else:
        # The members seen stand for the whole archive.
        share = (text_seen + document_text) / seen
        opened.text_bytes, opened.exact = round(share * (total or seen)), False
        opened.unopened_bytes = round(opened.unopened_bytes / seen * (total or seen))
        opened.scanned_bytes = round(opened.scanned_bytes / seen * (total or seen))
        opened.ocr_bytes = round(opened.ocr_bytes / seen * (total or seen))


# -- Parquet --------------------------------------------------------------------------
async def _open_parquet(opened: OpenedFile, remote: RemoteFile, limits: OpenLimits) -> None:
    info = await parquet_info(remote)
    texts = info.text_columns(limits.min_text_average)
    opened.rows, opened.members = info.rows, len(info.columns)
    opened.text_columns = [column.path for column in texts]
    opened.text_bytes = sum(column.value_bytes for column in texts)
    opened.exact = all(column.exact for column in texts)
    opened.bytes_by_role = {
        "text": opened.text_bytes,
        "other": sum(column.uncompressed for column in info.columns if column not in texts),
    }
    if texts:
        try:
            values = await sample_column(
                remote,
                texts[0],
                max_input=limits.max_stream_input,
                max_output=limits.max_output,
                max_chars=limits.max_chars,
            )
        except RemoteError as exc:
            opened.error = f"{texts[0].path}: {exc}"
            values = []
        text = "\n\n".join(value.strip() for value in values if value.strip())[: limits.max_chars]
        if text:
            opened.samples.append(InnerSample(texts[0].path, text))
        elif not opened.error:
            codec = texts[0].codec
            from source_discovery.extract.codecs import PARQUET_CODECS

            opened.error = f"no sample read from {texts[0].path} ({PARQUET_CODECS.get(codec, codec)} pages)"


# -- documents ------------------------------------------------------------------------
def _large_file_slot(limits: OpenLimits, size: int | None) -> contextlib.AbstractAsyncContextManager[None]:
    """What to hold while a file of *size* bytes (``None``: not known yet) is read whole and parsed."""
    if limits.slots is None or (size is not None and size <= limits.large_file):
        return contextlib.nullcontext()
    return limits.slots


async def _open_document(opened: OpenedFile, remote: RemoteFile, extract: ExtractFn, limits: OpenLimits) -> None:
    if opened.size is None:  # a linked document: its first block (read anyway, and kept) tells
        opened.size = await remote.ensure_size()
    size = opened.size
    if size > limits.max_download:
        opened.unopened_bytes = size
        opened.error = f"not downloaded: {size:,} bytes, more than the limit of {limits.max_download:,}"
        _count(opened.unopened_formats, opened.name)
        return
    async with _large_file_slot(limits, size):
        data = await remote.download(limits.max_download)
        extracted, length = await extract(opened.name, data), len(data)
    _document_result(opened, extracted, length, "")


def _document_result(opened: OpenedFile, extracted: Extracted, size: int, inner: str) -> None:
    opened.pages = extracted.pages
    if extracted.error:
        opened.error = extracted.error
        opened.unopened_bytes = size
        _count(opened.unopened_formats, inner or opened.name)
        return
    if extracted.needs_ocr:
        opened.scanned_bytes = size
        opened.text_bytes, opened.exact = 0, False
        _note_ocr(opened, extracted, 0)
        return
    opened.text_bytes, opened.exact = _utf8_bytes(extracted), extracted.exact
    _note_ocr(opened, extracted, opened.text_bytes)
    if extracted.text.strip():
        opened.samples.append(InnerSample(inner, extracted.text, ocr=bool(extracted.ocr_pages)))
