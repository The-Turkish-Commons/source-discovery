"""Small documents and archives built in memory for the extraction tests."""

from __future__ import annotations

import io
import re
import zipfile
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

# Turkish letters missing from WinAnsiEncoding, on byte codes it leaves to /Differences.
_TURKISH_CODES = {"ş": (0x80, "scedilla"), "Ş": (0x81, "Scedilla"), "ğ": (0x82, "gbreve")}
_TURKISH_CODES |= {"Ğ": (0x83, "Gbreve"), "ı": (0x84, "dotlessi"), "İ": (0x85, "Idotaccent")}


def _pdf_string(line: str) -> bytes:
    encoded = bytearray()
    for char in line:
        code = _TURKISH_CODES.get(char)
        encoded += bytes([code[0]]) if code else char.encode("cp1252", errors="replace")
    return bytes(encoded).replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def pdf(pages: list[str], *, size: int = 11) -> bytes:
    """A minimal PDF with one Helvetica text line per line of each page (Turkish letters too)."""
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(len(pages)))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    font = 3 + 2 * len(pages)
    for i, text in enumerate(pages):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 {font} 0 R >> >> "
            f"/Contents {4 + 2 * i} 0 R >>".encode()
        )
        ops = [b"BT", b"/F1 %d Tf" % size, b"%d TL" % round(size * 1.2), b"40 760 Td"]
        ops += [b"(" + _pdf_string(line) + b") Tj T*" for line in text.split("\n")]
        ops.append(b"ET")
        stream = b"\n".join(ops)
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    differences = " ".join(f"{code} /{name}" for code, name in _TURKISH_CODES.values())
    objects.append(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding << /Type /Encoding "
        b"/BaseEncoding /WinAnsiEncoding /Differences [%s] >> >>" % differences.encode()
    )
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def image_pdf(pages: int, *, cover: list[str] | None = None) -> bytes:
    """A PDF whose pages draw only a rectangle: like scanned pages, no text layer.

    With *cover*, the first page holds these lines of text instead, like the cover sheet
    a journal or an archive adds to a scan.
    """
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(pages))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode())
    font = 3 + 2 * pages
    for i in range(pages):
        resources = f" /Resources << /Font << /F1 {font} 0 R >> >>" if cover and i == 0 else ""
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]{resources} /Contents {4 + 2 * i} 0 R >>".encode()
        )
        if cover and i == 0:
            shown = b" ".join(b"(" + _pdf_string(line) + b") '" for line in cover)
            stream = b"BT /F1 11 Tf 72 720 Td 14 TL " + shown + b" ET"
        else:
            stream = b"0.5 g 50 50 500 700 re f"
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    if cover:
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def scanned_pdf(images: list[tuple[int, int, bytes]], dpi: int = 200) -> bytes:
    """A PDF of page images (``(width, height, 8-bit gray pixels)``) and no text layer: a scan."""
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids = []
    for width, height, pixels in images:
        number = len(objects) + 1
        kids.append(f"{number} 0 R")
        page_width, page_height = width * 72 / dpi, height * 72 / dpi
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width:.2f} {page_height:.2f}] "
            f"/Resources << /XObject << /Im0 {number + 1} 0 R >> >> /Contents {number + 2} 0 R >>".encode()
        )
        image = zlib.compress(pixels, 6)
        objects.append(
            f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace /DeviceGray "
            f"/BitsPerComponent 8 /Filter /FlateDecode /Length {len(image)} >>\nstream\n".encode()
            + image
            + b"\nendstream"
        )
        content = f"q {page_width:.2f} 0 0 {page_height:.2f} 0 0 cm /Im0 Do Q".encode()
        objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def zipped(files: Mapping[str, bytes | str], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for name, content in files.items():
            archive.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return out.getvalue()


def docx(paragraphs: list[str]) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{_xml(text)}</w:t></w:r></w:p>" for text in paragraphs)
    document = (
        '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
        f'wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>'
    )
    return zipped({"[Content_Types].xml": "<Types/>", "word/document.xml": document})


def odt(paragraphs: list[str]) -> bytes:
    body = "".join(f"<text:p>{_xml(text)}</text:p>" for text in paragraphs)
    content = (
        '<?xml version="1.0" encoding="UTF-8"?><office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        f"<office:body><office:text>{body}</office:text></office:body></office:document-content>"
    )
    return zipped({"mimetype": "application/vnd.oasis.opendocument.text", "content.xml": content})


def xlsx(cells: list[str]) -> bytes:
    strings = "".join(f"<si><t>{_xml(text)}</t></si>" for text in cells)
    shared = f'<?xml version="1.0" encoding="UTF-8"?><sst count="{len(cells)}">{strings}</sst>'
    sheet = '<?xml version="1.0" encoding="UTF-8"?><worksheet><sheetData/></worksheet>'
    return zipped({"xl/sharedStrings.xml": shared, "xl/worksheets/sheet1.xml": sheet})


def epub(chapters: list[str]) -> bytes:
    files: dict[str, str] = {"mimetype": "application/epub+zip"}
    for i, text in enumerate(chapters, 1):
        files[f"OEBPS/chapter{i}.xhtml"] = f"<html><body><h1>Bölüm {i}</h1><p>{_xml(text)}</p></body></html>"
    return zipped(files)


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@dataclass
class RangeServer:
    """Serves bytes like a file server, with or without range support; counts the requests."""

    data: bytes
    ranges: bool = True
    requests: list[str | None] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        wanted = request.headers.get("range")
        self.requests.append(wanted)
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", wanted or "")
        if not self.ranges or not match:
            return httpx.Response(200, content=self.data, headers={"content-type": "application/octet-stream"})
        start = int(match.group(1))
        end = min(int(match.group(2)) if match.group(2) else len(self.data) - 1, len(self.data) - 1)
        if start >= len(self.data):
            return httpx.Response(416, headers={"content-range": f"bytes */{len(self.data)}"})
        return httpx.Response(
            206,
            content=self.data[start : end + 1],
            headers={
                "content-type": "application/octet-stream",
                "content-range": f"bytes {start}-{end}/{len(self.data)}",
            },
        )


@dataclass
class FakeResponse:
    status: int
    content: bytes
    error: str | None = None
    truncated: bool = False
    headers: dict[str, str] = field(default_factory=dict)

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


def fake_fetch(server: RangeServer) -> Callable[..., object]:
    """A fetch function for :class:`RemoteFile` that calls *server* directly."""

    async def fetch(url: str, headers: Mapping[str, str], max_bytes: int) -> FakeResponse:
        request = httpx.Request("GET", url, headers=dict(headers))
        response = server(request)
        content = response.content
        truncated = len(content) > max_bytes
        return FakeResponse(
            response.status_code,
            content[:max_bytes],
            truncated=truncated,
            headers={k.lower(): v for k, v in response.headers.items()},
        )

    return fetch


# -- Parquet (a minimal writer: one row group, PLAIN or dictionary pages) ----------------------
def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _zigzag(value: int) -> bytes:
    return _varint((value << 1) ^ (value >> 63))


I32, I64, BINARY, LIST, STRUCT = 5, 6, 8, 9, 12


def thrift_struct(fields: list[tuple[int, int, Any]]) -> bytes:
    """Thrift compact encoding of ``[(field id, type, value)]``; structs are field lists, lists are ``(type, items)``."""
    out = bytearray()
    last = 0
    for field_id, kind, value in fields:
        delta = field_id - last
        out += bytes([(delta << 4) | kind]) if 0 < delta <= 15 else bytes([kind]) + _zigzag(field_id)
        out += _thrift_value(kind, value)
        last = field_id
    out.append(0)
    return bytes(out)


def _thrift_value(kind: int, value: Any) -> bytes:
    if kind in (I32, I64):
        return _zigzag(value)
    if kind == BINARY:
        data = value.encode() if isinstance(value, str) else value
        return _varint(len(data)) + data
    if kind == STRUCT:
        return thrift_struct(value)
    if kind == LIST:
        element, items = value
        header = (
            bytes([(len(items) << 4) | element]) if len(items) < 15 else bytes([0xF0 | element]) + _varint(len(items))
        )
        return header + b"".join(_thrift_value(element, item) for item in items)
    raise ValueError(kind)


def snappy_literals(data: bytes) -> bytes:
    """A valid Snappy block made of literals only."""
    out = bytearray(_varint(len(data)))
    for start in range(0, len(data), 65536):
        chunk = data[start : start + 65536]
        if len(chunk) <= 60:
            out.append((len(chunk) - 1) << 2)
        else:
            out.append(61 << 2)
            out += (len(chunk) - 1).to_bytes(2, "little")
        out += chunk
    return bytes(out)


def parquet(
    texts: list[str], *, codec: str = "snappy", dictionary: bool = False, size_statistics: bool = False
) -> bytes:
    """A Parquet file with an optional UTF8 column ``text`` and a required INT32 column ``n``."""
    compress = {
        "uncompressed": (0, lambda data: data),
        "snappy": (1, snappy_literals),
        "gzip": (2, lambda data: __import__("gzip").compress(data)),
    }
    code, function = compress[codec]
    plain = b"".join(len(value.encode()).to_bytes(4, "little") + value.encode() for value in texts)
    levels = bytes(_varint(len(texts) << 1)) + b"\x01"  # one RLE run: every value is defined
    out = bytearray(b"PAR1")
    chunk_start = len(out)
    uncompressed = 0
    dictionary_offset = None
    if dictionary:
        dictionary_offset = len(out)
        body = function(plain)
        header = thrift_struct(
            [(1, I32, 2), (2, I32, len(plain)), (3, I32, len(body)), (7, STRUCT, [(1, I32, len(texts)), (2, I32, 0)])]
        )
        out += header + body
        uncompressed += len(header) + len(plain)
        indices = b"\x08" + _varint(len(texts) << 1) + b"\x00"  # bit width 8, an RLE run of index 0
        payload = len(levels).to_bytes(4, "little") + levels + indices
        encoding = 8
    else:
        payload = len(levels).to_bytes(4, "little") + levels + plain
        encoding = 0
    data_offset = len(out)
    body = function(payload)
    header = thrift_struct(
        [
            (1, I32, 0),
            (2, I32, len(payload)),
            (3, I32, len(body)),
            (5, STRUCT, [(1, I32, len(texts)), (2, I32, encoding), (3, I32, 3), (4, I32, 3)]),
        ]
    )
    out += header + body
    uncompressed += len(header) + len(payload)
    text_size = len(out) - chunk_start
    numbers_offset = len(out)
    numbers = b"".join(i.to_bytes(4, "little") for i in range(len(texts)))
    header = thrift_struct(
        [
            (1, I32, 0),
            (2, I32, len(numbers)),
            (3, I32, len(numbers)),
            (5, STRUCT, [(1, I32, len(texts)), (2, I32, 0), (3, I32, 3), (4, I32, 3)]),
        ]
    )
    out += header + numbers
    numbers_size = len(out) - numbers_offset
    text_meta: list[tuple[int, int, Any]] = [
        (1, I32, 6),
        (2, LIST, (I32, [0, 3] if not dictionary else [8, 3])),
        (3, LIST, (BINARY, ["text"])),
        (4, I32, code),
        (5, I64, len(texts)),
        (6, I64, uncompressed),
        (7, I64, text_size),
        (9, I64, data_offset),
    ]
    if dictionary_offset is not None:
        text_meta.append((11, I64, dictionary_offset))
    if size_statistics:
        text_meta.append((16, STRUCT, [(1, I64, sum(len(t.encode()) for t in texts))]))
    number_meta: list[tuple[int, int, Any]] = [
        (1, I32, 1),
        (2, LIST, (I32, [0])),
        (3, LIST, (BINARY, ["n"])),
        (4, I32, 0),
        (5, I64, len(texts)),
        (6, I64, numbers_size),
        (7, I64, numbers_size),
        (9, I64, numbers_offset),
    ]
    footer = thrift_struct(
        [
            (1, I32, 1),
            (
                2,
                LIST,
                (
                    STRUCT,
                    [
                        [(4, BINARY, "schema"), (5, I32, 2)],
                        [(1, I32, 6), (3, I32, 1), (4, BINARY, "text"), (6, I32, 0)],
                        [(1, I32, 1), (3, I32, 0), (4, BINARY, "n")],
                    ],
                ),
            ),
            (3, I64, len(texts)),
            (
                4,
                LIST,
                (
                    STRUCT,
                    [
                        [
                            (
                                1,
                                LIST,
                                (
                                    STRUCT,
                                    [
                                        [(2, I64, chunk_start), (3, STRUCT, text_meta)],
                                        [(2, I64, numbers_offset), (3, STRUCT, number_meta)],
                                    ],
                                ),
                            ),
                            (2, I64, len(out)),
                            (3, I64, len(texts)),
                        ]
                    ],
                ),
            ),
            (6, BINARY, "source-discovery tests"),
        ]
    )
    out += footer + len(footer).to_bytes(4, "little") + b"PAR1"
    return bytes(out)
