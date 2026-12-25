"""Opening documents and archives: parsers, remote zip reading, compressed streams, isolation."""

from __future__ import annotations

import asyncio
import base64
import bz2
import gzip
import io
import lzma
import random
import subprocess
import sys
import tarfile
import tracemalloc
import zipfile
from typing import Any

import pytest

from source_discovery.extract import (
    RemoteError,
    RemoteFile,
    codecs,
    decompress_prefix,
    extract_document,
    extract_isolated,
    list_zip,
    pdf_supported,
    read_zip_member,
    stream_kind,
    tar_members,
)
from source_discovery.extract.documents import rtf_text
from source_discovery.extract.formats import decode_text
from source_discovery.extract.opener import OpenLimits, container_kind, open_remote
from source_discovery.extract.parquet import parquet_info, sample_column
from tests import docfiles
from tests.docfiles import RangeServer, fake_fetch
from tests.mockweb import TEXT_TR

needs_pypdf = pytest.mark.skipif(not pdf_supported(), reason="pypdf is not installed")


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# -- documents ------------------------------------------------------------------------
@needs_pypdf
def test_pdf_text_and_page_estimate() -> None:
    pages = [f"Sayfa {i}: Kaynak kesif motoru belgeleri okur ve metnini cikarir." for i in range(1, 41)]
    result = extract_document("rapor.pdf", docfiles.pdf(pages), max_chars=10_000, max_pages=10)
    assert result.error is None
    assert result.kind == "pdf"
    assert result.pages == 40
    assert result.pages_read == 10
    assert "Sayfa 1: Kaynak" in result.text
    assert not result.exact
    per_page = len(result.text) / 10
    assert result.total_chars is not None
    assert abs(result.total_chars - per_page * 40) < per_page  # the unread pages are extrapolated


@needs_pypdf
def test_pdf_without_a_text_layer_is_scanned() -> None:
    result = extract_document("tarama.pdf", docfiles.image_pdf(3))
    assert result.error is None
    assert result.no_text_layer
    assert result.pages == 3


def test_office_and_ebook_documents() -> None:
    paragraphs = ["Birinci paragraf: belgeler açılır.", "İkinci paragraf & özel <karakterler>."]
    for name, data in (
        ("rapor.docx", docfiles.docx(paragraphs)),
        ("rapor.odt", docfiles.odt(paragraphs)),
        ("sozluk.xlsx", docfiles.xlsx(paragraphs)),
    ):
        result = extract_document(name, data)
        assert result.error is None, (name, result.error)
        assert "Birinci paragraf: belgeler açılır." in result.text, name
        assert "İkinci paragraf & özel <karakterler>." in result.text, name
        assert result.total_chars == len(result.text)
    book = extract_document("kitap.epub", docfiles.epub(["Bir zamanlar.", "Sonra da."]))
    assert book.pages == 2
    assert "Bir zamanlar." in book.text
    assert "Bölüm 2" in book.text


def test_large_office_document_is_read_a_piece_at_a_time() -> None:
    # 6 MB of shared strings: read whole, the part took several copies of itself (a 30 MB
    # part made the worker use 340 MB); a piece at a time, the text and length are the same.
    cells = [f"Satır {i}: Türkçe sözlük maddesi, ılık bir sonbahar günü üzüm topladık." for i in range(80_000)]
    data = docfiles.xlsx(cells)
    tracemalloc.start()
    try:
        result = extract_document("sozluk.xlsx", data, max_chars=1000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    whole = "\n".join(cells)
    assert result.error is None
    assert result.text == whole[:1000]
    assert result.total_chars == len(whole)
    assert peak < 25_000_000, peak


def test_spreadsheet_sheets_and_deleted_text() -> None:
    row = "<table:table-row><table:table-cell><text:p>Hücredeki metin</text:p></table:table-cell></table:table-row>"
    sheet = f'<table:table table:name="Sayfa{{}}"><table:table-column/>{row * 3}</table:table>'
    content = f"<office:document-content><office:body><office:spreadsheet>{sheet.format(1)}{sheet.format(2)}"
    ods = docfiles.zipped({"content.xml": content + "</office:spreadsheet></office:body></office:document-content>"})
    result = extract_document("tablo.ods", ods)
    assert result.pages == 2  # rows, columns and cells are not sheets
    assert result.text.count("Hücredeki metin") == 6
    # An empty (self-closing) deleted run removed everything up to the next deleted run.
    body = (
        "<w:p><w:r><w:delText/></w:r><w:r><w:t>Kalan metin.</w:t></w:r></w:p>"
        "<w:p><w:del><w:r><w:delText>Silinen metin.</w:delText></w:r></w:del><w:r><w:t>Son.</w:t></w:r></w:p>"
    )
    docx = docfiles.zipped({"word/document.xml": f"<w:document><w:body>{body}</w:body></w:document>"})
    assert extract_document("rapor.docx", docx).text == "Kalan metin.\nSon."


def test_rtf_text() -> None:
    rtf = (
        rb"{\rtf1\ansi\ansicpg1254{\fonttbl{\f0 Arial;}}{\*\generator Word;}"
        rb"\f0 T\'fcrk\'e7e metin \u351?ehir\par ikinci sat\'fdr}"
    )
    assert rtf_text(rtf) == "Türkçe metin şehir\nikinci satır"
    result = extract_document("notlar.rtf", rtf)
    assert result.text == "Türkçe metin şehir\nikinci satır"


def test_broken_documents_are_errors_not_exceptions() -> None:
    for name in ("bozuk.pdf", "bozuk.docx", "bozuk.epub", "bozuk.xlsx"):
        result = extract_document(name, b"PK\x03\x04 not really a document")
        assert result.error, name
        assert result.text == ""
    assert extract_document("ses.wav", b"RIFF").error == "unsupported document format"


@needs_pypdf
def test_isolated_extraction() -> None:
    data = docfiles.pdf(["Ayri bir surecte okunan metin."])
    result = run(extract_isolated("a.pdf", data, timeout=30))
    assert result.error is None, result.error
    assert "Ayri bir surecte okunan metin." in result.text
    broken = run(extract_isolated("a.pdf", b"%PDF-1.4 garbage", timeout=30))
    assert broken.error
    inline = run(extract_isolated("a.pdf", data, isolate=False))
    assert inline.text == result.text


def test_isolated_extraction_of_a_large_document() -> None:
    # Sent to the worker in pieces: a piece lost or out of order would break the archive.
    document = docfiles.docx(["Büyük belgenin sonunda okunan metin."])
    with zipfile.ZipFile(io.BytesIO(document)) as source:
        members = {name: source.read(name) for name in source.namelist()}
    noise = random.Random(7).randbytes(6_000_000)  # incompressible: the file stays large
    data = docfiles.zipped({"word/media/image1.bin": noise, **members}, compression=zipfile.ZIP_STORED)
    assert len(data) > 6_000_000
    result = run(extract_isolated("rapor.docx", data, timeout=30))
    assert result.error is None, result.error
    assert "Büyük belgenin sonunda okunan metin." in result.text


# -- remote files ---------------------------------------------------------------------
def test_remote_file_reads_ranges_and_caches_blocks() -> None:
    data = bytes(range(256)) * 4096  # 1 MiB
    server = RangeServer(data)
    remote = RemoteFile(fake_fetch(server), "https://files.example/a.bin", block=64 * 1024)  # type: ignore[arg-type]
    assert run(remote.read(100, 10)) == data[100:110]
    assert remote.size == len(data)
    assert run(remote.read(-20, 20)) == data[-20:]
    assert run(remote.read(105, 5)) == data[105:110]  # from the cache
    assert len(server.requests) == 2
    assert all(r and r.startswith("bytes=") for r in server.requests)


def test_remote_file_without_range_support() -> None:
    data = b"x" * 5000
    small = RemoteFile(fake_fetch(RangeServer(data, ranges=False)), "https://f/a", whole_file_limit=10_000)  # type: ignore[arg-type]
    assert run(small.read(4000, 10)) == b"x" * 10
    assert small.size == 5000
    large = RemoteFile(
        fake_fetch(RangeServer(data * 10, ranges=False)), "https://f/b", block=1024, whole_file_limit=10_000
    )  # type: ignore[arg-type]
    with pytest.raises(RemoteError):
        run(large.read(40_000, 10))


def test_remote_file_request_budget() -> None:
    data = bytes(1 << 20)
    remote = RemoteFile(fake_fetch(RangeServer(data)), "https://f/a", block=1024, max_requests=3)  # type: ignore[arg-type]
    for offset in (0, 10_000, 20_000):
        run(remote.read(offset, 10))
    with pytest.raises(RemoteError, match="more than 3 requests"):
        run(remote.read(30_000, 10))


# -- zip ------------------------------------------------------------------------------
@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2])
def test_zip_listing_and_members(compression: int) -> None:
    files = {"derlem/haber1.txt": TEXT_TR * 30, "derlem/haber2.txt": TEXT_TR * 3, "ses/kayit.wav": b"RIFF" * 500}
    data = docfiles.zipped(files, compression)
    remote = RemoteFile(fake_fetch(RangeServer(data)), "https://f/a.zip", block=4096)  # type: ignore[arg-type]
    members, complete = run(list_zip(remote))
    assert complete
    assert {m.name: m.size for m in members} == {
        name: len(content.encode() if isinstance(content, str) else content) for name, content in files.items()
    }
    first = next(m for m in members if m.name == "derlem/haber1.txt")
    content, whole = run(read_zip_member(remote, first, max_output=1_000_000))
    assert whole
    assert content.decode() == TEXT_TR * 30
    part, whole = run(read_zip_member(remote, first, max_output=100))
    assert not whole
    assert len(part) == 100


def test_zip64_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 1)  # forces the zip64 end records
    data = docfiles.zipped({f"dosya{i}.txt": f"metin {i}" for i in range(3)})
    assert b"PK\x06\x06" in data
    remote = RemoteFile(fake_fetch(RangeServer(data)), "https://f/a.zip")  # type: ignore[arg-type]
    members, complete = run(list_zip(remote))
    assert complete
    assert [m.name for m in members] == ["dosya0.txt", "dosya1.txt", "dosya2.txt"]


def test_not_a_zip() -> None:
    remote = RemoteFile(fake_fetch(RangeServer(b"not a zip at all" * 100)), "https://f/a.zip")  # type: ignore[arg-type]
    with pytest.raises(RemoteError, match="not a zip"):
        run(list_zip(remote))


# -- compressed streams and tar -------------------------------------------------------
def test_stream_kinds_and_prefixes() -> None:
    assert stream_kind("corpus.jsonl.gz") == ("gz", "corpus.jsonl")
    assert stream_kind("veri.tgz") == ("gz", "veri.tar")
    assert stream_kind("veri.tar.xz") == ("xz", "veri.tar")
    assert stream_kind("veri.zip") is None
    assert stream_kind("derlem.jsonl.zst") == ("zst", "derlem.jsonl")
    text = (TEXT_TR * 200).encode()
    for kind, compress in (("gz", gzip.compress), ("bz2", bz2.compress), ("xz", lzma.compress)):
        output, _consumed = decompress_prefix(compress(text), kind, 10**8)
        assert output == text, kind
        partial, _ = decompress_prefix(compress(text), kind, 1000)
        assert partial == text[:1000], kind


def test_decompression_bomb_is_capped() -> None:
    bomb = gzip.compress(bytes(200_000_000))  # 200 MB of zeros in about 200 KB
    output, _consumed = decompress_prefix(bomb, "gz", 1_000_000)
    assert len(output) == 1_000_000


def test_tar_members() -> None:
    out = io.BytesIO()
    for tar_format in (tarfile.PAX_FORMAT, tarfile.GNU_FORMAT):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w", format=tar_format) as archive:
            for name, content in (("a/metin.txt", TEXT_TR.encode()), ("a/" + "uzun" * 40 + ".txt", b"long name")):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        members = tar_members(out.getvalue())
        assert [(m[0], m[2]) for m in members] == [
            ("a/metin.txt", len(TEXT_TR.encode())),
            ("a/" + "uzun" * 40 + ".txt", 9),
        ], tar_format


# -- opening whole files --------------------------------------------------------------
async def _inline(name: str, data: bytes) -> Any:
    return extract_document(name, data)


def opened(name: str, data: bytes, **limits: Any) -> Any:
    server = RangeServer(data)
    result = run(
        open_remote(
            name,
            f"https://files.example/{name}",
            len(data),
            fetch=fake_fetch(server),  # type: ignore[arg-type]
            extract=_inline,
            limits=OpenLimits(**limits),
        )
    )
    return result, server


def test_large_files_are_read_whole_one_slot_at_a_time() -> None:
    documents = {f"rapor{i}.docx": docfiles.docx([f"Belge {i} metni."]) for i in range(3)}
    held: set[str] = set()  # files between their first request and the end of their parsing
    most = 0

    def fetcher(name: str, data: bytes) -> Any:
        inner = fake_fetch(RangeServer(data))

        async def fetch(url: str, headers: Any, max_bytes: int) -> Any:
            nonlocal most
            held.add(name)
            most = max(most, len(held))
            await asyncio.sleep(0.01)  # the download takes a while
            return await inner(url, headers, max_bytes)  # type: ignore[operator]

        return fetch

    async def extract(name: str, data: bytes) -> Any:
        await asyncio.sleep(0.01)
        held.discard(name)
        return extract_document(name, data)

    async def scenario(slots: int | None, large_file: int) -> int:
        nonlocal most
        most = 0
        limits = OpenLimits(large_file=large_file, slots=asyncio.Semaphore(slots) if slots else None)
        results = await asyncio.gather(
            *(
                open_remote(
                    name,
                    f"https://files.example/{name}",
                    len(data),
                    fetch=fetcher(name, data),
                    extract=extract,
                    limits=limits,
                )
                for name, data in documents.items()
            )
        )
        assert [r.error for r in results] == [None, None, None]
        return most

    assert run(scenario(slots=1, large_file=100)) == 1
    assert run(scenario(slots=None, large_file=100)) == 3  # without slots they are all held at once
    assert run(scenario(slots=1, large_file=8_000_000)) == 3  # small files need no slot


def test_document_of_unknown_size_takes_a_slot_only_when_large() -> None:
    document = docfiles.docx(["Sayfada bağlantısı verilen belge."])

    async def scenario(large_file: int, max_download: int) -> tuple[Any, bool]:
        slots = asyncio.Semaphore(1)
        held = False

        async def extract(name: str, data: bytes) -> Any:
            nonlocal held
            held = slots.locked()
            return extract_document(name, data)

        limits = OpenLimits(large_file=large_file, max_download=max_download, slots=slots)
        result = await open_remote(
            "belge.docx",
            "https://files.example/belge.docx",
            None,  # the size is not known beforehand: a document linked from a page
            fetch=fake_fetch(RangeServer(document)),  # type: ignore[arg-type]
            extract=extract,
            limits=limits,
        )
        return result, held

    result, held = run(scenario(large_file=len(document), max_download=50_000_000))
    assert result.error is None
    assert held is False  # its size was learnt first: small enough to need no slot
    result, held = run(scenario(large_file=len(document) - 1, max_download=50_000_000))
    assert result.error is None
    assert held is True
    result, _held = run(scenario(large_file=100, max_download=100))
    assert result.error == f"not downloaded: {len(document):,} bytes, more than the limit of 100"
    assert result.unopened_bytes == len(document)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the OOM score is a Linux setting")
def test_extraction_worker_is_the_first_to_go_when_memory_runs_out() -> None:
    code = (
        "from source_discovery.extract.worker import _expendable; _expendable(); "
        "print(open('/proc/self/oom_score_adj').read())"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60)
    assert done.stdout.strip() == "1000"


def test_open_zip_counts_text_members_without_downloading() -> None:
    big = base64.b64encode(random.Random(7).randbytes(750_000))  # 1 MB that does not compress much
    row = '{"metin": "' + TEXT_TR + '"}\n'
    data = docfiles.zipped({"derlem/a.txt": big, "derlem/b.jsonl": row, "README.md": "x"})
    result, server = opened("derlem.zip", data, max_member_bytes=50_000, block=16_384)
    assert result.error is None
    assert result.kind == "zip"
    assert result.members == 3
    assert result.text_bytes == len(big) + len(row.encode())
    assert result.exact
    assert [s.name for s in result.samples] == ["derlem/a.txt", "derlem/b.jsonl"]
    assert result.bytes_read < len(data) / 3  # the 1 MB member was sampled, not downloaded
    assert all(r and r.startswith("bytes=") for r in server.requests)


@needs_pypdf
def test_open_zip_of_pdfs_extrapolates_from_one() -> None:
    page = "Kaynak kesif motoru PDF belgelerinin metnini cikarir ve olcer."
    documents = {f"tutanak{i}.pdf": docfiles.pdf([page] * (5 + i)) for i in range(4)}
    result, _ = opened("tutanaklar.zip", docfiles.zipped(documents, zipfile.ZIP_STORED))
    assert result.error is None
    assert result.samples
    assert result.samples[0].name == "tutanak3.pdf"  # the largest document is read
    assert result.text_bytes
    assert result.text_bytes > len(page) * 20
    assert not result.exact


def test_open_zip_of_recordings_holds_no_text() -> None:
    data = docfiles.zipped({f"kayit{i}.wav": b"RIFF" * 1000 for i in range(5)})
    result, _ = opened("kayitlar.zip", data)
    assert result.text_bytes == 0
    assert result.formats == {"wav": 5}
    assert not result.unopened_bytes


def test_open_compressed_jsonl_stream() -> None:
    rows = "".join(f'{{"id": {i}, "metin": "{TEXT_TR.strip()}"}}\n' for i in range(3000)).encode()
    data = gzip.compress(rows)
    whole, _ = opened("haberler.jsonl.gz", data)
    assert whole.exact
    assert whole.text_bytes == len(rows)
    assert TEXT_TR.strip()[:40] in whole.samples[0].text
    part, _ = opened("haberler.jsonl.gz", data, max_stream_input=len(data) // 4)
    assert not part.exact
    assert part.text_bytes is not None
    assert 0.5 * len(rows) < part.text_bytes < 1.5 * len(rows)  # extrapolated by the compression ratio


def test_open_tar_gz_with_text_and_audio() -> None:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for name, content in (("veri/metin.txt", (TEXT_TR * 50).encode()), ("veri/ses.wav", b"RIFF" * 5000)):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    result, _ = opened("veri.tar.gz", out.getvalue())
    assert result.error is None
    assert result.kind == "gz"
    assert result.text_bytes == len((TEXT_TR * 50).encode())
    assert result.formats == {"wav": 1}
    assert result.samples[0].name == "veri/metin.txt"


def test_open_document_over_the_download_limit() -> None:
    result, server = opened("kitap.docx", docfiles.docx(["metin"]), max_download=100)
    assert result.text_bytes is None
    assert result.unopened_bytes == result.size
    assert "more than the limit" in (result.error or "")
    assert server.requests == []


def test_container_kinds() -> None:
    assert container_kind("a/b/derlem.zip") == "zip"
    assert container_kind("derlem.tar") == "tar"
    assert container_kind("derlem.tar.bz2") == "bz2"
    assert container_kind("rapor.PDF") == "pdf"
    assert container_kind("tablo.xlsx") == "xlsx"
    assert container_kind("veri.parquet") == "parquet"
    assert container_kind("arsiv.7z") is None


def test_decode_text_of_a_prefix() -> None:
    data = "Türkçe şehir".encode()
    assert decode_text(data[:-1], complete=False) == "Türkçe şehi"
    assert decode_text(data[:2], complete=False) == "T"
    assert decode_text("Türkçe ığüşöç".encode("cp1254")) == "Türkçe ığüşöç"


# -- codecs and Parquet ---------------------------------------------------------------
def test_snappy_and_lz4_blocks() -> None:
    snappy_block = bytes([9, 0x08]) + b"abc" + bytes([0x09, 0x03])  # "abc", then copy 6 bytes from 3 back
    assert codecs.snappy(snappy_block, 100) == b"abcabcabc"
    assert codecs.snappy(docfiles.snappy_literals(b"x" * 100_000), 200_000) == b"x" * 100_000
    with pytest.raises(codecs.CodecError):
        codecs.snappy(docfiles.snappy_literals(b"x" * 1000), 100)  # declares more than the limit
    assert codecs.snappy(docfiles.snappy_literals(b"y" * 1000)[:500], 100, partial=True) == b"y" * 100
    lz4 = bytes([0x32]) + b"abc" + bytes([3, 0, 0x10]) + b"x"
    assert codecs.lz4_block(lz4, 100) == b"abcabcabcx"
    assert codecs.parquet_decompress(7, lz4, 100) == b"abcabcabcx"
    with pytest.raises(codecs.CodecError, match="not supported"):
        codecs.parquet_decompress(3, b"", 10)  # LZO


TEXTS = [
    f"Satır {i}: Meclis tutanaklarından uzun bir Türkçe konuşma metni örneği burada yer alıyor." for i in range(300)
]


@pytest.mark.parametrize("codec", ["uncompressed", "snappy", "gzip"])
@pytest.mark.parametrize("dictionary", [False, True])
def test_parquet_footer_and_samples(codec: str, dictionary: bool) -> None:
    data = docfiles.parquet(TEXTS, codec=codec, dictionary=dictionary, size_statistics=dictionary)
    remote = RemoteFile(fake_fetch(RangeServer(data)), "https://f/a.parquet")  # type: ignore[arg-type]
    info = run(parquet_info(remote))
    assert info.rows == 300
    assert info.created_by == "source-discovery tests"
    (text,) = info.text_columns()
    assert text.path == "text"
    assert text.exact is dictionary  # exact only with SizeStatistics
    expected = sum(len(t.encode()) for t in TEXTS)
    assert text.value_bytes == expected if dictionary else abs(text.value_bytes - expected) < 100
    values = run(sample_column(remote, text, max_input=10**6, max_output=10**6, max_chars=10**6))
    assert values == TEXTS


def test_open_parquet_reads_the_footer_and_one_page() -> None:
    texts = [f"{i}: " + TEXT_TR for i in range(3000)]
    data = docfiles.parquet(texts, codec="snappy")
    result, _server = opened("tutanaklar.parquet", data, block=16_384, max_chars=5_000)
    assert result.error is None
    assert result.kind == "parquet"
    assert result.rows == 3000
    assert result.text_columns == ["text"]
    assert abs(result.text_bytes - sum(len(t.encode()) for t in texts)) < 100
    assert result.samples[0].name == "text"
    assert result.samples[0].text.startswith("0: " + TEXT_TR.strip()[:30])
    assert len(result.samples[0].text) <= 5_000
    assert result.bytes_read < len(data)


@pytest.mark.skipif(not codecs.zstd_available(), reason="zstd is not available")
def test_parquet_page_larger_than_what_is_read() -> None:
    import zstandard

    texts = [f"{i}: " + TEXT_TR for i in range(5000)]
    page = bytes(_levels(len(texts))) + b"".join(len(t.encode()).to_bytes(4, "little") + t.encode() for t in texts)
    compressed = zstandard.ZstdCompressor().compress(page)
    assert codecs.zstd(compressed, len(page)) == page
    start = codecs.parquet_decompress(6, compressed[: len(compressed) // 3], 50_000, partial=True)
    assert page.startswith(start)
    assert len(start) == 50_000


def _levels(count: int) -> bytes:
    rle = docfiles._varint(count << 1) + b"\x01"
    return len(rle).to_bytes(4, "little") + rle


@pytest.mark.skipif(not codecs.zstd_available(), reason="zstd is not available")
def test_open_zstd_stream() -> None:
    import zstandard

    rows = "".join(f'{{"metin": "{TEXT_TR.strip()}"}}\n' for i in range(2000)).encode()
    result, _ = opened("derlem.jsonl.zst", zstandard.ZstdCompressor().compress(rows))
    assert result.error is None
    assert result.text_bytes == len(rows)
    assert result.exact
