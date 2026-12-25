"""Text of documents: PDF, Office Open XML, OpenDocument, EPUB and RTF.

The input is untrusted: every reader caps what it decompresses and reads, and any parser
error is returned as :attr:`Extracted.error` instead of raised. Run :func:`extract_document`
through :func:`source_discovery.extract.runner.extract_isolated` to also cap memory and
CPU time (a separate process).

PDF needs the optional ``pypdf`` package (``pip install source-discovery[pdf]``); the
other formats need only the standard library. Scanned pages (a PDF without a text layer)
are read with Tesseract when an :class:`~source_discovery.extract.ocr.OcrPlan` is given.
"""

from __future__ import annotations

import codecs
import html
import io
import logging
import re
import zipfile
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from source_discovery.core.text import strip_tags

if TYPE_CHECKING:
    from source_discovery.extract.ocr import OcrPlan

DOCUMENT_KINDS: dict[str, str] = {
    "pdf": "pdf",
    "docx": "docx",
    "docm": "docx",
    "dotx": "docx",
    "odt": "odt",
    "ott": "odt",
    "ods": "ods",
    "odp": "odp",
    "xlsx": "xlsx",
    "xlsm": "xlsx",
    "pptx": "pptx",
    "epub": "epub",
    "rtf": "rtf",
}

MAX_PART_BYTES = 30_000_000  # decompressed bytes read from one part of a zipped document
_WS = re.compile(r"[ \t\u00a0]{2,}|[\t\u00a0]")  # a lone space is left alone: no piece per word
_BLANK_LINES = re.compile(r"\n\s*\n+")


def document_kind(name: str) -> str | None:
    """The document format of a file name (``pdf``, ``docx`` …), or ``None``."""
    base = name.rsplit("/", 1)[-1]
    extension = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    return DOCUMENT_KINDS.get(extension)


def pdf_supported() -> bool:
    try:
        import pypdf  # noqa: F401
    except ImportError:
        return False
    return True


@dataclass
class Extracted:
    """Text extracted from one document."""

    text: str = ""
    kind: str = ""
    pages: int | None = None  # pages of a PDF, sheets, slides or chapters
    pages_read: int | None = None
    error: str | None = None
    no_text_layer: bool = False  # a PDF whose pages carry (almost) no text: scanned images
    total_chars: int | None = None  # characters of the whole document (estimated from the pages read)
    exact: bool = True  # total_chars was counted, not estimated
    ocr_pages: int = 0  # scanned pages read with OCR: the text is theirs
    ocr_confidence: float | None = None  # mean confidence of the words OCR read (0–100)
    ocr_error: str | None = None  # why scanned pages were not read, or not all of them

    @property
    def needs_ocr(self) -> bool:
        """Scanned pages whose text was not read."""
        return self.no_text_layer and not self.ocr_pages

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Extracted:
        def number(key: str) -> int | None:
            value = data.get(key)
            return int(value) if isinstance(value, int | float) else None

        error, ocr_error, confidence = data.get("error"), data.get("ocr_error"), data.get("ocr_confidence")
        return cls(
            text=str(data.get("text") or ""),
            kind=str(data.get("kind") or ""),
            pages=number("pages"),
            pages_read=number("pages_read"),
            error=str(error) if error else None,
            no_text_layer=bool(data.get("no_text_layer")),
            total_chars=number("total_chars"),
            exact=bool(data.get("exact", True)),
            ocr_pages=number("ocr_pages") or 0,
            ocr_confidence=float(confidence) if isinstance(confidence, int | float) else None,
            ocr_error=str(ocr_error) if ocr_error else None,
        )


def clean(text: str, max_chars: int) -> str:
    text = _WS.sub(" ", text.replace("\r\n", "\n").replace("\r", "\n"))
    return _BLANK_LINES.sub("\n\n", text).strip()[:max_chars]


def extract_document(
    name: str, data: bytes, *, max_chars: int = 40_000, max_pages: int = 30, ocr: OcrPlan | None = None
) -> Extracted:
    """Extract up to *max_chars* of text from the document *data* named *name*.

    With *ocr*, the scanned pages of a PDF without a text layer are read as well.
    """
    kind = document_kind(name) or ""
    try:
        if kind == "pdf":
            return _pdf(data, max_chars, max_pages, ocr)
        if kind in ("docx", "odt", "ods", "odp", "xlsx", "pptx", "epub"):
            return _zipped(kind, data, max_chars)
        if kind == "rtf":
            text = clean(rtf_text(data), 10**9)
            return Extracted(text=text[:max_chars], kind="rtf", total_chars=len(text))
    except Exception as exc:  # untrusted input: a parser failure is a finding, not a crash
        return Extracted(kind=kind, error=f"{type(exc).__name__}: {exc}"[:300])
    return Extracted(kind=kind, error="unsupported document format")


# -- PDF --------------------------------------------------------------------------
_PAGE_TEXT = 40  # characters: a page with less text is taken for a scanned page


def _pdf(data: bytes, max_chars: int, max_pages: int, ocr: OcrPlan | None = None) -> Extracted:
    try:
        from pypdf import PdfReader
    except ImportError:
        return Extracted(kind="pdf", error="PDF support needs the pypdf package (pip install source-discovery[pdf])")
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            return Extracted(kind="pdf", error="encrypted PDF")
    pages = len(reader.pages)
    parts: list[str] = []
    total = read = textless = 0
    for index in range(min(pages, max_pages)):
        try:
            text = reader.pages[index].extract_text() or ""
        except Exception:  # one broken page does not spoil the others
            text = ""
        read += 1
        parts.append(text)
        total += len(text)
        textless += len(text.strip()) < _PAGE_TEXT
        if total >= max_chars:
            break
    text = clean("\n\n".join(parts), 10**9)
    # The pages not read are assumed to hold as much text as the pages read.
    total = len(text) if read >= pages else round(len(text) / read * pages) if read else 0
    result = Extracted(
        text=text[:max_chars],
        kind="pdf",
        pages=pages,
        pages_read=read,
        # A scan: little text on the pages read, or most of them without text (a scan
        # often comes with a cover sheet that has a text layer).
        no_text_layer=read > 0 and (len(text) < _PAGE_TEXT * read or 2 * textless > read),
        total_chars=total,
        exact=read >= pages,
    )
    if result.no_text_layer and ocr is not None:
        _read_scans(result, data, ocr, max_chars)
    return result


def _read_scans(result: Extracted, data: bytes, plan: OcrPlan, max_chars: int) -> None:
    """Read some scanned pages with Tesseract; the others hold as much text as those."""
    from source_discovery.extract.ocr import ocr_pdf

    pages = result.pages or 0
    found = ocr_pdf(data, pages, plan)
    result.ocr_pages, result.ocr_confidence, result.ocr_error = len(found.pages), found.confidence, found.error
    if not found.pages:
        return
    text = clean(found.text, 10**9)
    read = len(found.pages)
    result.text = text[:max_chars]
    result.total_chars = len(text) if read >= pages else round(len(text) / read * pages)
    result.exact = read >= pages


# -- zipped XML (Office Open XML, OpenDocument, EPUB) -----------------------------
_PIECE_CHARS = 1 << 18  # characters of a part's XML converted at a time
_ODS_SHEET = re.compile(r"<table:table[\s/>]")  # not table:table-row, -column or -cell
# Deleted text and field codes; a self-closing tag holds none (and must not reach the next closing one).
_DELETED = re.compile(r"<w:(?:delText|instrText)\b[^>]*(?<!/)>.*?</w:(?:delText|instrText)>", re.DOTALL)


def _read_part(archive: zipfile.ZipFile, name: str) -> str:
    with archive.open(name) as handle:
        data = handle.read(MAX_PART_BYTES)
    return data.decode("utf-8", errors="replace")


def _part_pieces(archive: zipfile.ZipFile, name: str, paragraphs: tuple[str, ...]) -> Iterator[str]:
    """The XML of a part (its first ``MAX_PART_BYTES``, as ``_read_part``), a piece at a time.

    A piece ends after a paragraph, so no element that ``_xml_text`` converts is cut in two;
    the pieces' texts make the text of the whole part. A part read whole took several copies
    of itself: a spreadsheet's 30 MB of shared strings made the worker use 340 MB.
    """
    ends = [f"</{tag}>" for tag in paragraphs]
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    left = MAX_PART_BYTES
    pending = ""
    with archive.open(name) as handle:
        while left > 0:
            block = handle.read(min(_PIECE_CHARS, left))
            if not block:
                break
            left -= len(block)
            pending += decoder.decode(block)
            if len(pending) >= _PIECE_CHARS:
                cut = max((at + len(end) for end in ends if (at := pending.rfind(end)) >= 0), default=0)
                if cut:  # else one long paragraph: it is read on
                    yield pending[:cut]
                    pending = pending[cut:]
    pending += decoder.decode(b"", final=True)
    if pending:
        yield pending


class _Text:
    """A document's text added piece by piece and cleaned as ``clean()`` would clean it whole.

    Only its first ``keep`` characters are kept; ``length`` counts all. The whitespace at the
    end of a piece waits for the next one, so no run of it is cleaned in two halves.
    """

    def __init__(self, keep: int) -> None:
        self.keep = keep
        self.length = 0
        self._kept: list[str] = []
        self._kept_chars = 0
        self._pending = ""
        self._started = False

    def add(self, text: str) -> None:
        text = self._pending + text
        head = text.rstrip()
        self._pending = text[len(head) :]
        if not self._started:
            head = head.lstrip()
            self._started = bool(head)
        if not head:
            return
        out = _BLANK_LINES.sub("\n\n", _WS.sub(" ", head.replace("\r\n", "\n").replace("\r", "\n")))
        self.length += len(out)
        if self._kept_chars < self.keep:
            out = out[: self.keep - self._kept_chars]
            self._kept.append(out)
            self._kept_chars += len(out)

    @property
    def text(self) -> str:
        return "".join(self._kept)


def _xml_text(xml: str, paragraphs: tuple[str, ...], breaks: tuple[str, ...], spaces: tuple[str, ...]) -> str:
    xml = _DELETED.sub("", xml)
    for tag in paragraphs:
        xml = xml.replace(f"</{tag}>", "\n")
    for tag in breaks:
        xml = re.sub(rf"<{tag}\b[^>]*/>", "\n", xml)
    for tag in spaces:
        xml = re.sub(rf"<{tag}\b[^>]*/>", " ", xml)
    return html.unescape(strip_tags(xml, ""))


def _natural(name: str) -> list[Any]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def _zipped(kind: str, data: bytes, max_chars: int) -> Extracted:
    text = _Text(max_chars)
    count = None
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()

        def read(part: str, paragraphs: tuple[str, ...], breaks: tuple[str, ...], spaces: tuple[str, ...]) -> None:
            text.add("\n\n")
            for piece in _part_pieces(archive, part, paragraphs):
                text.add(_xml_text(piece, paragraphs, breaks, spaces))

        if kind == "docx":
            notes = sorted((n for n in names if re.fullmatch(r"word/(?:footnotes|endnotes)\.xml", n)), key=_natural)
            for part in ["word/document.xml", *notes]:
                if part in names:
                    read(part, ("w:p",), ("w:br", "w:cr"), ("w:tab",))
        elif kind in ("odt", "ods", "odp"):
            if "content.xml" in names:
                sheets = 0
                text.add("\n\n")
                for piece in _part_pieces(archive, "content.xml", ("text:p", "text:h")):
                    sheets += len(_ODS_SHEET.findall(piece))
                    text.add(_xml_text(piece, ("text:p", "text:h"), ("text:line-break",), ("text:tab", "text:s")))
                count = (sheets or None) if kind == "ods" else None
        elif kind == "xlsx":
            sheet_parts = [n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)]
            count = len(sheet_parts) or None
            if "xl/sharedStrings.xml" in names:
                read("xl/sharedStrings.xml", ("si",), (), ())
            for sheet in sorted(sheet_parts, key=_natural)[:20]:  # strings typed into cells directly
                text.add("\n\n")
                for piece in _part_pieces(archive, sheet, ("row",)):
                    inline = re.findall(r"<is>(.*?)</is>", piece, flags=re.DOTALL)
                    if inline:
                        text.add(_xml_text("</si>".join(inline) + "</si>", ("si",), (), ()))
        elif kind == "pptx":
            slides = sorted((n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=_natural)
            count = len(slides) or None
            for slide in slides:
                read(slide, ("a:p",), ("a:br",), ("a:tab",))
        elif kind == "epub":
            from source_discovery.core.text import HtmlDocument

            chapters = sorted((n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))), key=_natural)
            count = len(chapters) or None
            for chapter in chapters:
                text.add("\n\n")
                text.add(HtmlDocument(_read_part(archive, chapter)).visible_text())
    return Extracted(text=text.text, kind=kind, pages=count, total_chars=text.length)


# -- RTF --------------------------------------------------------------------------
_RTF_TOKEN = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|([^\\{}]+)", re.DOTALL)
_RTF_IGNORED = frozenset(
    {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "themedata", "colorschememapping",
     "datastore", "latentstyles", "listtable", "listoverridetable", "rsidtbl", "generator", "xmlnstbl",
     "header", "footer", "headerl", "headerr", "footerl", "footerr", "fldinst", "filetbl", "revtbl"}
)  # fmt: skip


def rtf_text(data: bytes, max_bytes: int = 20_000_000) -> str:
    """Plain text of an RTF document (code page from ``\\ansicpg``, ``\\u`` escapes)."""
    raw = data[:max_bytes].decode("latin-1")
    match = re.search(r"\\ansicpg(\d+)", raw[:2000])
    codec = f"cp{match.group(1)}" if match else "cp1252"
    try:
        "".encode(codec)
    except LookupError:
        codec = "cp1252"
    out: list[str] = []
    pending = bytearray()
    stack: list[tuple[bool, int]] = []
    ignore, uc, skip = False, 1, 0
    first_in_group = False

    def flush() -> None:
        if pending:
            out.append(pending.decode(codec, errors="replace"))
            pending.clear()

    for word, arg, hexcode, symbol, brace, text in _RTF_TOKEN.findall(raw):
        if brace == "{":
            flush()
            stack.append((ignore, uc))
            first_in_group = True
            continue
        if brace == "}":
            flush()
            ignore, uc = stack.pop() if stack else (False, 1)
            first_in_group = False
            continue
        starts_group, first_in_group = first_in_group, False
        if symbol:
            if symbol == "*" and starts_group:
                ignore = True
            elif symbol in "\\{}" and not ignore:
                flush()
                out.append(symbol)
            elif symbol == "~" and not ignore:
                out.append("\u00a0")
            continue
        if hexcode:
            if skip:
                skip -= 1
            elif not ignore:
                pending.append(int(hexcode, 16))
            continue
        if word:
            if word in _RTF_IGNORED and starts_group:
                ignore = True
            elif word == "uc" and arg:
                uc = int(arg)
            elif word == "u" and arg and not ignore:
                flush()
                code = int(arg)
                out.append(chr(code + 65536 if code < 0 else code))
                skip = uc
            elif word in ("par", "line", "sect", "page") and not ignore:
                flush()
                out.append("\n")
            elif word in ("tab", "cell") and not ignore:
                flush()
                out.append("\t")
            continue
        if text:
            if skip:
                consumed = min(skip, len(text))
                text, skip = text[consumed:], skip - consumed
            if text and not ignore:
                flush()
                out.append(text.replace("\r", "").replace("\n", ""))
    flush()
    return "".join(out)
