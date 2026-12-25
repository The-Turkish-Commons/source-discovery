"""Scanned pages read with OCR: Tesseract and Poppler's pdftoppm, faked or real."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from source_discovery.config.schema import OcrConfig
from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.langdetect import detect_page_language
from source_discovery.extract import pdf_supported
from source_discovery.extract.documents import Extracted, extract_document
from source_discovery.extract.ocr import OcrPlan, installed_models, ocr_plan, read_tsv, spread, tesseract_models
from source_discovery.extract.opener import OpenedFile, OpenLimits, open_remote
from source_discovery.extract.runner import extract_isolated
from source_discovery.pipeline import Pipeline
from tests import docfiles
from tests.docfiles import RangeServer, fake_fetch
from tests.mockweb import TEXT_TR, MockWeb, html_page, paragraphs, text
from tests.test_records import (
    SMALL_RECORDS,
    only_source,
    records_pipeline,
    refuse_bots,
    run,
    zenodo_record,
    zenodo_site,
)
from tests.test_sites import results_for, robots, site_pipeline, source_of

needs_pypdf = pytest.mark.skipif(not pdf_supported(), reason="pypdf is not installed")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the fake programs are POSIX scripts")

# What the fake Tesseract reads on every page: a title, a paragraph of Turkish, a smudge.
SENTENCES = [sentence.strip() + "." for sentence in TEXT_TR.split(". ") if sentence.strip(". ")]
SMUDGE = "~#~"

FAKE_PDFTOPPM = """#!{python} -I
import os, sys
args = sys.argv[1:]
page = args[args.index("-f") + 1]
sys.stdin.buffer.read()
if os.environ.get("FAKE_OCR_BROKEN_PAGE") == page:
    sys.stderr.write("Syntax Error: broken page\\n")
    sys.exit(1)
sys.stdout.buffer.write(b"P5\\n# page " + page.encode() + b"\\n4 4\\n255\\n" + bytes(16))
"""

FAKE_TESSERACT = """#!{python} -I
import os, re, sys, time
args = sys.argv[1:]
if args == ["--version"]:
    print("tesseract 5.3.4")
    sys.exit(0)
if "--list-langs" in args:
    print('List of available languages in "/fake/tessdata/" (3):')
    print("eng\\nosd\\ntur")
    sys.exit(0)
image = sys.stdin.buffer.read()
page = re.search(rb"# page (\\d+)", image).group(1).decode()
pidfile = os.environ.get("FAKE_OCR_PIDFILE")
if pidfile:
    with open(pidfile, "a") as handle:
        handle.write(str(os.getpid()) + "\\n")
if os.environ.get("FAKE_OCR_SLOW_PAGE") == page:
    time.sleep(60)
rows = ["level\\tpage_num\\tblock_num\\tpar_num\\tline_num\\tword_num\\tleft\\ttop\\twidth\\theight\\tconf\\ttext"]
lines = [(1, [("Sayfa", 95), (page, 90)])]
lines += [(2, [(word, 90) for word in sentence.split()]) for sentence in {sentences!r}]
lines += [(3, [({smudge!r}, 12)])]
for number, (paragraph, words) in enumerate(lines, 1):
    for index, (word, confidence) in enumerate(words, 1):
        rows.append(f"5\\t1\\t1\\t{{paragraph}}\\t{{number}}\\t{{index}}\\t0\\t0\\t10\\t10\\t{{confidence}}\\t{{word}}")
sys.stdout.write("\\n".join(rows) + "\\n")
"""


def page_text(page: int) -> str:
    """What the fake programs read on *page* (from 1), with the smudge left out."""
    return f"Sayfa {page}\n\n" + "\n".join(SENTENCES)


@pytest.fixture
def fake_ocr(tmp_path: Path) -> Path:
    """A directory with fake ``tesseract`` and ``pdftoppm`` programs."""
    directory = tmp_path / "bin"
    directory.mkdir()
    for name, script in (("pdftoppm", FAKE_PDFTOPPM), ("tesseract", FAKE_TESSERACT)):
        path = directory / name
        path.write_text(script.format(python=sys.executable, sentences=SENTENCES, smudge=SMUDGE), encoding="utf-8")
        path.chmod(0o755)
    installed_models.cache_clear()
    return directory


def fake_plan(directory: Path, **changes: object) -> OcrPlan:
    plan, reason = ocr_plan(
        OcrConfig(tesseract=str(directory / "tesseract"), pdftoppm=str(directory / "pdftoppm"), **changes), ["tr"]
    )
    assert plan is not None, reason
    return plan


def test_tesseract_models() -> None:
    assert tesseract_models("tr") == ("tur",)
    assert tesseract_models("Türkçe") == ("tur",)
    assert tesseract_models("de") == ("deu",)
    assert tesseract_models("zh") == ("chi_sim", "chi_tra")
    assert tesseract_models("ota") == ("script/Arabic",)
    assert tesseract_models("ku") == ("kmr",)
    assert tesseract_models("klingon") == ()


def test_pages_are_spread_over_the_document() -> None:
    assert spread(1, 3) == [0]
    assert spread(2, 3) == [0, 1]
    assert spread(4, 3) == [0, 2, 3]
    assert spread(64, 3) == [10, 32, 53]
    assert spread(0, 3) == []
    assert spread(5, 0) == []


def test_tesseract_tsv_becomes_lines_and_paragraphs() -> None:
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
    rows = [
        "1\t1\t0\t0\t0\t0\t0\t0\t100\t100\t-1\t",
        "5\t1\t1\t1\t1\t1\t0\t0\t9\t9\t96.5\tEgemenlik",
        "5\t1\t1\t1\t1\t2\t0\t0\t9\t9\t91\tkayıtsız",
        "5\t1\t1\t1\t2\t1\t0\t0\t9\t9\t88\tşartsız",
        "5\t1\t1\t1\t2\t2\t0\t0\t9\t9\t10\t;;",
        "5\t1\t1\t2\t3\t1\t0\t0\t9\t9\t93\tmilletindir.",
        "5\t1\t1\t2\t3\t2\t0\t0\t9\t9\t-1\t ",
    ]
    page = read_tsv("\n".join([header, *rows]), min_confidence=30)
    assert page.text == "Egemenlik kayıtsız\nşartsız\n\nmilletindir."
    assert page.dropped == 1
    assert page.chars == len("Egemenlikkayıtsızşartsız;;milletindir.")
    assert page.weighted == pytest.approx(96.5 * 9 + 91 * 8 + 88 * 7 + 10 * 2 + 93 * 12)
    assert read_tsv("\n".join([header, *rows])).text == "Egemenlik kayıtsız\nşartsız ;;\n\nmilletindir."


@posix_only
def test_what_ocr_can_do(fake_ocr: Path, tmp_path: Path) -> None:
    plan = fake_plan(fake_ocr)
    assert plan.languages == "tur"
    assert plan.tesseract == str(fake_ocr / "tesseract")
    # The models of the profile's languages, only those installed; the configured ones win.
    assert fake_plan(fake_ocr, languages=["eng", "tur", "jpn"]).languages == "eng+tur"
    tools = {"tesseract": str(fake_ocr / "tesseract"), "pdftoppm": str(fake_ocr / "pdftoppm")}
    assert ocr_plan(OcrConfig(**tools), ["ja"]) == (None, "no Tesseract model for jpn; installed: eng, tur")
    assert ocr_plan(OcrConfig(**tools), [])[0] == fake_plan(fake_ocr, languages=["eng"])
    assert ocr_plan(OcrConfig(enabled=False, **tools), ["tr"]) == (None, "turned off in verification.extraction.ocr")
    missing = str(tmp_path / "nowhere" / "tesseract")
    assert ocr_plan(OcrConfig(tesseract=missing, pdftoppm=missing), ["tr"]) == (
        None,
        "tesseract and pdftoppm not found",
    )
    plan_data = plan.to_dict()
    assert OcrPlan.from_dict(plan_data) == plan
    assert OcrPlan.from_dict({**plan_data, "unknown": 1}) == plan
    assert OcrPlan.from_dict(None) is None
    assert OcrPlan.from_dict({"dpi": 300}) is None


@needs_pypdf
@posix_only
def test_scanned_pages_are_read(fake_ocr: Path) -> None:
    scan = docfiles.image_pdf(10)
    without = extract_document("tarama.pdf", scan)
    assert without.needs_ocr
    assert without.text == ""
    result = extract_document("tarama.pdf", scan, ocr=fake_plan(fake_ocr))
    assert result.no_text_layer
    assert not result.needs_ocr
    assert result.ocr_pages == 3
    assert result.error is None
    assert result.ocr_error is None
    # Pages 2, 6 and 9 of 10: the middles of three equal parts.
    expected = "\n\n".join(page_text(page) for page in (2, 6, 9))
    assert result.text == expected
    assert result.total_chars == round(len(expected) / 3 * 10)
    assert not result.exact
    assert result.ocr_confidence == round(sum(_weighted(p) for p in (2, 6, 9)) / sum(_chars(p) for p in (2, 6, 9)), 1)
    assert Extracted.from_dict(result.to_dict()) == result
    # A document with a text layer is not read with OCR.
    report = docfiles.pdf(["Bu tutanak, görüşmelerin tam metnidir ve kamuya açıktır."] * 2)
    assert extract_document("tutanak.pdf", report, ocr=fake_plan(fake_ocr)).ocr_pages == 0


# The cover sheet an archive adds to a scan: a text layer on the first page only.
COVER = [
    "Bu belge, kutuphanemizdeki basili nushadan taranarak dijital ortama aktarilmistir.",
    "Kaynak gosterilerek bilimsel ve egitsel amaclarla serbestce kullanilabilir.",
    "Taranan sayfalar ozgun baskinin goruntuleridir; metin katmani icermezler.",
    "Belgenin kunyesi: Dergi, cilt 1, sayi 1, sayfa 1-10, yayin yili 1943.",
    "Arsiv numarasi, tarama tarihi ve teknik bilgiler katalog kaydinda yer alir.",
    "Sorulariniz icin arsiv biriminin iletisim adresine yazabilirsiniz.",
]


@needs_pypdf
@posix_only
def test_scan_with_a_cover_sheet_is_read(fake_ocr: Path) -> None:
    scan = docfiles.image_pdf(10, cover=COVER)
    assert len("".join(COVER)) > 40 * 10  # more text than a scan's, on one page
    without = extract_document("dergi.pdf", scan)
    assert without.no_text_layer
    assert without.needs_ocr
    result = extract_document("dergi.pdf", scan, ocr=fake_plan(fake_ocr))
    assert result.ocr_pages == 3
    assert result.text == "\n\n".join(page_text(page) for page in (2, 6, 9))
    # A document with some pages without text (blank pages, plates) is not a scan.
    book = docfiles.pdf(["Bu kitap, Türkçenin söz varlığını örneklerle anlatan bir derlemedir. " * 3] * 6 + [""] * 4)
    assert not extract_document("kitap.pdf", book, ocr=fake_plan(fake_ocr)).no_text_layer


def test_ocr_confidence_of_an_archive_is_weighted_by_pages() -> None:
    from source_discovery.extract.opener import _note_ocr

    opened = OpenedFile(name="taramalar.zip", url="https://example.org/taramalar.zip", size=1000, kind="zip")
    _note_ocr(opened, Extracted(kind="pdf", no_text_layer=True, ocr_pages=3, ocr_confidence=90.0), 3000)
    _note_ocr(opened, Extracted(kind="pdf", no_text_layer=True, ocr_pages=1, ocr_confidence=50.0), 1000)
    assert opened.ocr_pages == 4
    assert opened.ocr_bytes == 4000
    assert opened.ocr_confidence == 80.0


def _words(page: int) -> list[tuple[str, float]]:
    words = [("Sayfa", 95.0), (str(page), 90.0), (SMUDGE, 12.0)]
    return words + [(word, 90.0) for sentence in SENTENCES for word in sentence.split()]


def _weighted(page: int) -> float:
    return sum(len(word) * confidence for word, confidence in _words(page))


def _chars(page: int) -> int:
    return sum(len(word) for word, _confidence in _words(page))


@needs_pypdf
@posix_only
def test_one_unreadable_page_does_not_spoil_the_others(fake_ocr: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_OCR_BROKEN_PAGE", "6")
    result = extract_document("tarama.pdf", docfiles.image_pdf(10), ocr=fake_plan(fake_ocr))
    assert result.ocr_pages == 2
    assert result.ocr_error == "page 6: pdftoppm: Syntax Error: broken page"
    assert "Sayfa 2" in result.text
    assert "Sayfa 9" in result.text


@needs_pypdf
@posix_only
def test_ocr_stops_at_its_time_limit(fake_ocr: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_OCR_SLOW_PAGE", "6")
    started = time.monotonic()
    result = extract_document("tarama.pdf", docfiles.image_pdf(10), ocr=fake_plan(fake_ocr, timeout=2))
    assert time.monotonic() - started < 20
    assert result.ocr_pages == 1
    assert result.ocr_error == "OCR stopped after 1 of 3 pages: 2 s time limit"
    assert result.text == page_text(2)
    assert result.total_chars == len(page_text(2)) * 10


@needs_pypdf
@posix_only
def test_scanned_pages_are_read_in_the_worker(fake_ocr: Path) -> None:
    result = asyncio.run(extract_isolated("tarama.pdf", docfiles.image_pdf(4), ocr=fake_plan(fake_ocr)))
    assert result.error is None
    assert result.ocr_pages == 3
    assert result.text.startswith(page_text(1))


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[-1].split()[0] not in ("Z", "X")


@needs_pypdf
@posix_only
@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_cancelled_extraction_kills_the_ocr_programs(
    fake_ocr: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pidfile = tmp_path / "pids"
    monkeypatch.setenv("FAKE_OCR_PIDFILE", str(pidfile))
    monkeypatch.setenv("FAKE_OCR_SLOW_PAGE", "1")

    async def scenario() -> int:
        task = asyncio.ensure_future(extract_isolated("tarama.pdf", docfiles.image_pdf(1), ocr=fake_plan(fake_ocr)))
        for _ in range(200):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            await asyncio.sleep(0.05)
        pid = int(pidfile.read_text().split()[0])
        assert _alive(pid)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return pid

    pid = asyncio.run(scenario())
    for _ in range(100):
        if not _alive(pid):
            break
        time.sleep(0.05)
    assert not _alive(pid)


def _open_archive(extracted: Extracted) -> OpenedFile:
    """Open a zip of two scanned PDFs whose extraction gives *extracted*."""

    async def extract(_name: str, _body: bytes) -> Extracted:
        return extracted

    archive = docfiles.zipped({"tarama/cilt1.pdf": b"%PDF" + bytes(9_000), "tarama/cilt2.pdf": b"%PDF" + bytes(9_000)})
    return asyncio.run(
        open_remote(
            "tarama.zip",
            "https://kayit.example.org/tarama.zip",
            len(archive),
            fetch=fake_fetch(RangeServer(archive)),  # type: ignore[arg-type]
            extract=extract,
            limits=OpenLimits(),
        )
    )


def test_text_read_by_ocr_is_counted_in_archives() -> None:
    read = Extracted(text="Sayfa 1\n\n" + TEXT_TR, kind="pdf", pages=10, no_text_layer=True, ocr_pages=3)
    read.total_chars, read.exact, read.ocr_confidence = 4_000, False, 88.5
    opened = _open_archive(read)
    assert opened.error is None
    assert (opened.ocr_pages, opened.ocr_confidence, opened.scanned_bytes) == (3, 88.5, 0)
    # One document read, extrapolated by size to the archive's other document.
    one = round(4_000 * len(read.text.encode()) / len(read.text))
    assert opened.text_bytes == opened.ocr_bytes == 2 * one
    assert opened.samples[0].ocr
    assert opened.summary()["ocr_bytes"] == 2 * one
    unread = Extracted(kind="pdf", pages=10, no_text_layer=True, ocr_error="tesseract and pdftoppm not found")
    opened = _open_archive(unread)
    assert opened.scanned_bytes == 2 * 9_004
    assert (opened.text_bytes, opened.ocr_bytes) == (0, 0)
    assert opened.summary()["ocr_note"] == "tesseract and pdftoppm not found"


def _scanned_record(web: MockWeb, record_id: int, scan: bytes) -> None:
    record = zenodo_record(record_id, [("tarama.pdf", len(scan))])
    zenodo_site(web, record, {"tarama.pdf": scan})
    found = {"hits": {"hits": [record]}}
    web.add(
        "zenodo.org",
        "/api/records",
        refuse_bots(
            lambda r: httpx.Response(200, json=found if r.url.params["page"] == "1" else {"hits": {"hits": []}})
        ),
    )


@needs_pypdf
@posix_only
def test_record_of_scanned_documents(make_pipeline: Callable[..., Pipeline], web: MockWeb, fake_ocr: Path) -> None:
    scan = docfiles.image_pdf(10)
    _scanned_record(web, 60, scan)
    tools = [
        "verification.extraction.ocr.enabled=true",
        f"verification.extraction.ocr.tesseract={fake_ocr / 'tesseract'}",
        f"verification.extraction.ocr.pdftoppm={fake_ocr / 'pdftoppm'}",
    ]
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish", [*SMALL_RECORDS, *tools])
    run(pipeline)
    source = only_source(pipeline, "https://zenodo.org/records/60")
    results = pipeline.catalog.results(source.id)
    volume = results["volume"]
    text = "\n\n".join(page_text(page) for page in (2, 6, 9))
    text_bytes = round(round(len(text) / 3 * 10) * len(text.encode()) / len(text))
    assert volume.details["value"] == text_bytes
    assert volume.details["ocr_bytes"] == text_bytes
    assert volume.details["ocr"]["pages"] == 3
    assert volume.details["ocr"]["languages"] == "tur"
    confidence = volume.details["ocr"]["confidence"]
    assert f"; {text_bytes:,} read from scanned pages by OCR, mean confidence {confidence:.0f}%)" in volume.message
    assert results["language"].status.value == "pass", results["language"].message
    language = pipeline.store.latest(source.id, ["language"])["language"].data
    assert language["ocr_samples"] == 1
    assert language["per_page"][0]["ocr"] is True
    assert language["primary"] == "tr"


@needs_pypdf
@posix_only
def test_record_of_scanned_documents_without_ocr(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, tmp_path: Path
) -> None:
    scan = docfiles.image_pdf(4)
    _scanned_record(web, 61, scan)
    missing = tmp_path / "nowhere"
    tools = [
        "verification.extraction.ocr.enabled=true",
        f"verification.extraction.ocr.tesseract={missing / 'tesseract'}",
        f"verification.extraction.ocr.pdftoppm={missing / 'pdftoppm'}",
    ]
    pipeline = records_pipeline(make_pipeline, "zenodo_turkish", [*SMALL_RECORDS, *tools])
    run(pipeline)
    volume = pipeline.catalog.results(only_source(pipeline, "https://zenodo.org/records/61").id)["volume"]
    assert volume.status.value == "unknown"
    assert volume.message == (
        f"no text layer: {len(scan):,} bytes of scanned documents (text needs OCR: tesseract and pdftoppm not found)"
    )
    assert volume.details["ocr"] == {"note": "tesseract and pdftoppm not found"}


@needs_pypdf
@posix_only
def test_scanned_document_linked_from_a_site(
    make_pipeline: Callable[..., Pipeline], web: MockWeb, fake_ocr: Path
) -> None:
    host = "arsiv.example.tr"
    robots(web, host)
    body = paragraphs("Arşivimizdeki eski sayılar taranmış belgelerdir. ", 2)
    body += '<p><a href="/sayilar/1943-1.pdf">1943 yılı ilk sayı (PDF)</a></p>'
    web.add(host, "/", text(html_page("Arşiv", body, lang="tr")))
    web.add(host, "/sayilar/1943-1.pdf", RangeServer(docfiles.image_pdf(5)))
    tools = [
        "verification.extraction.ocr.enabled=true",
        f"verification.extraction.ocr.tesseract={fake_ocr / 'tesseract'}",
        f"verification.extraction.ocr.pdftoppm={fake_ocr / 'pdftoppm'}",
    ]
    pipeline = site_pipeline(make_pipeline, f"https://{host}/", extra=tools)
    results_for(pipeline, f"https://{host}/")
    language = pipeline.store.latest(source_of(pipeline, f"https://{host}/").id)["language"].data
    (document,) = [page for page in language["per_page"] if page["url"].endswith(".pdf")]
    assert document["ocr"] is True
    assert document["language"] == "tr"
    assert language["ocr_samples"] == 1


# -- the real programs ------------------------------------------------------------------
def _real_plan() -> OcrPlan | None:
    installed_models.cache_clear()
    plan, _reason = ocr_plan(OcrConfig(), ["tr"])
    return plan


real_ocr = pytest.mark.skipif(
    not pdf_supported() or _real_plan() is None,
    reason="needs pypdf, pdftoppm and Tesseract with its Turkish model (tesseract-ocr-tur)",
)

CONSTITUTION = [
    "TÜRKİYE CUMHURİYETİ ANAYASASI",
    "Egemenlik, kayıtsız şartsız Milletindir.",
    "Türk Milleti, egemenliğini, Anayasanın koyduğu esaslara göre,",
    "yetkili organları eliyle kullanır.",
    "Egemenliğin kullanılması, hiçbir surette hiçbir kişiye,",
    "zümreye veya sınıfa bırakılamaz.",
    "Hiçbir kimse veya organ kaynağını Anayasadan almayan",
    "bir Devlet yetkisi kullanamaz.",
]


@real_ocr
def test_real_scan_is_read_in_turkish(tmp_path: Path) -> None:
    plan = _real_plan()
    assert plan is not None
    # Draw a text PDF as a 200 dpi gray image, then wrap the image alone in a PDF: a scan.
    drawn = subprocess.run(
        [plan.pdftoppm, "-q", "-gray", "-r", "200", "-f", "1", "-l", "1", "-singlefile", "-"],
        input=docfiles.pdf(["\n".join(CONSTITUTION)], size=14),
        capture_output=True,
        check=True,
    ).stdout
    header = re.match(rb"P5\s+(\d+)\s+(\d+)\s+255\s", drawn)
    assert header is not None
    width, height = int(header.group(1)), int(header.group(2))
    scan = docfiles.scanned_pdf([(width, height, drawn[header.end() : header.end() + width * height])])
    assert extract_document("anayasa.pdf", scan).needs_ocr
    result = asyncio.run(extract_isolated("anayasa.pdf", scan, ocr=plan))
    assert result.error is None, result.error
    assert result.ocr_pages == 1
    assert result.ocr_confidence is not None
    assert result.ocr_confidence > 80
    for phrase in ("kayıtsız şartsız", "egemenliğini", "hiçbir kişiye", "Devlet yetkisi"):
        assert phrase in result.text, result.text
    detection = detect_page_language(result.text, KnowledgeBase.builtin().stopwords)
    assert detection.language == "tr"
    assert os.environ.get("OMP_THREAD_LIMIT") != "1"  # set for the OCR programs only
