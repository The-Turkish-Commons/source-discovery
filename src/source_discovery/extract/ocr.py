"""Text of scanned pages: PDF pages drawn by Poppler's ``pdftoppm`` and read by Tesseract.

Both are programs of the operating system, not Python packages:

* Debian, Ubuntu: ``apt install poppler-utils tesseract-ocr tesseract-ocr-tur``
* Oracle Linux and other EL systems, from EPEL:
  ``dnf install poppler-utils tesseract tesseract-langpack-tur``

They run as child processes of the extraction worker
(:mod:`source_discovery.extract.worker`), so they share its memory and CPU limits and
are killed with it; the document reaches them through a pipe and never touches the disk.

The main process resolves an :class:`OcrPlan` once (the programs, and the models
installed for the wanted languages) and sends it with each document. :func:`ocr_pdf`
reads a few pages spread over the document; the text of the other pages is
extrapolated from them.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from source_discovery.core.languages import normalize_language, to_iso639_3

if TYPE_CHECKING:
    from source_discovery.config.schema import OcrConfig

# Tesseract models named otherwise than the language's ISO 639-3 code, or one per script.
_MODELS: dict[str, tuple[str, ...]] = {
    "zh": ("chi_sim", "chi_tra"),
    "sr": ("srp", "srp_latn"),
    "az": ("aze", "aze_cyrl"),
    "uz": ("uzb", "uzb_cyrl"),
    "ku": ("kmr",),
    "ota": ("script/Arabic",),  # Ottoman Turkish has no model of its own: the Arabic script's
}
INSTALL_HINT = (
    "install Poppler and Tesseract with the models of the wanted languages (Debian/Ubuntu: "
    "apt install poppler-utils tesseract-ocr tesseract-ocr-tur; Oracle Linux and other EL "
    "systems, from EPEL: dnf install poppler-utils tesseract tesseract-langpack-tur)"
)
_VERSION = re.compile(r"tesseract\s+v?(\d+)\.", re.IGNORECASE)


class OcrError(Exception):
    """A page could not be drawn or read."""


def tesseract_models(language: str) -> tuple[str, ...]:
    """The Tesseract models that read *language* (``tr`` → ``("tur",)``)."""
    canonical = normalize_language(language)
    if canonical is None:
        return ()
    if canonical in _MODELS:
        return _MODELS[canonical]
    code = to_iso639_3(canonical)
    return (code,) if code else ()


@dataclass(frozen=True)
class OcrPlan:
    """How to read scanned pages; sent with each document to the extraction worker."""

    tesseract: str  # path of the tesseract program
    pdftoppm: str  # path of Poppler's pdftoppm
    languages: str  # Tesseract's -l value: "tur", "tur+eng"
    tessdata: str | None = None  # directory of the models, if not Tesseract's own
    dpi: int = 200  # resolution the pages are drawn at
    max_side: int = 5000  # pixels: a larger page is cropped to its top left square
    max_pages: int = 3  # pages read per document, spread over it
    timeout: float = 60.0  # seconds for all the pages of one document
    min_confidence: float = 30.0  # words Tesseract is less sure of (0–100) are left out

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> OcrPlan | None:
        if not isinstance(data, dict):
            return None
        names = {item.name for item in fields(cls)}
        try:
            return cls(**{key: value for key, value in data.items() if key in names})
        except TypeError:
            return None


def ocr_plan(config: OcrConfig, languages: Iterable[str] = ()) -> tuple[OcrPlan | None, str | None]:
    """The plan to read scanned pages in *languages*, or ``None`` and why OCR is not possible.

    ``config.languages`` (Tesseract model names) wins over *languages* (the profile's
    language codes); only installed models are used.
    """
    if not config.enabled:
        return None, "turned off in verification.extraction.ocr"
    tesseract, pdftoppm = shutil.which(config.tesseract), shutil.which(config.pdftoppm)
    if tesseract is None or pdftoppm is None:
        missing = " and ".join(name for name, path in (("tesseract", tesseract), ("pdftoppm", pdftoppm)) if not path)
        return None, f"{missing} not found"
    installed, problem = installed_models(tesseract, config.tessdata)
    if problem:
        return None, problem
    wanted = list(config.languages) or [model for code in languages for model in tesseract_models(code)] or ["eng"]
    wanted = list(dict.fromkeys(wanted))
    usable = [model for model in wanted if model in installed]
    if not usable:
        found = ", ".join(sorted(installed - {"osd"})) or "none"
        return None, f"no Tesseract model for {', '.join(wanted)}; installed: {found}"
    plan = OcrPlan(
        tesseract=tesseract,
        pdftoppm=pdftoppm,
        languages="+".join(usable),
        tessdata=config.tessdata,
        dpi=config.dpi,
        max_side=config.max_side,
        max_pages=config.max_pages,
        timeout=config.timeout,
        min_confidence=config.min_confidence,
    )
    return plan, None


@functools.lru_cache(maxsize=8)
def installed_models(tesseract: str, tessdata: str | None = None) -> tuple[frozenset[str], str | None]:
    """The models Tesseract has (``tur``, ``script/Arabic`` …), or why it cannot be used."""
    try:
        version = subprocess.run([tesseract, "--version"], capture_output=True, timeout=20, check=False)
        command = [tesseract, *(["--tessdata-dir", tessdata] if tessdata else []), "--list-langs"]
        listing = subprocess.run(command, capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return frozenset(), f"tesseract could not be run: {exc}"
    match = _VERSION.search((version.stdout + version.stderr).decode("utf-8", errors="replace"))
    if match and int(match.group(1)) < 4:
        return frozenset(), f"Tesseract {match.group(1)} is too old (version 4 or later is needed)"
    lines = (listing.stdout + listing.stderr).decode("utf-8", errors="replace").splitlines()
    start = next((i + 1 for i, line in enumerate(lines) if line.startswith("List of available languages")), None)
    models = frozenset(line.strip() for line in lines[start:] if line.strip()) if start is not None else frozenset()
    if not models:
        reason = (lines[-1:] or [f"exit {listing.returncode}"])[0].strip()
        return frozenset(), f"tesseract lists no language models ({reason[:200]})"
    return models, None


@dataclass
class OcrResult:
    """What Tesseract read on some pages of a document."""

    text: str = ""
    pages: list[int] = field(default_factory=list)  # the pages read, from 0
    confidence: float | None = None  # mean confidence of the words (0–100), by their length
    dropped: int = 0  # words left out: less sure than the plan's min_confidence
    error: str | None = None


@dataclass
class PageText:
    text: str
    chars: int  # characters of all the words read (kept or not)
    weighted: float  # their confidence times their length
    dropped: int


def read_tsv(tsv: str, min_confidence: float = 0.0) -> PageText:
    """The text of Tesseract's TSV output: words in lines, paragraphs apart."""
    lines: list[str] = []
    words: list[str] = []
    current: tuple[str, ...] | None = None
    chars = dropped = 0
    weighted = 0.0
    for row in tsv.splitlines()[1:]:
        columns = row.split("\t", 11)
        if len(columns) < 12 or columns[0] != "5" or not columns[11].strip():
            continue
        word = columns[11].strip()
        try:
            confidence = float(columns[10])
        except ValueError:
            confidence = -1.0
        if confidence >= 0:
            chars += len(word)
            weighted += confidence * len(word)
            if confidence < min_confidence:
                dropped += 1
                continue
        key = tuple(columns[1:5])  # page, block, paragraph, line
        if key != current:
            if words:
                lines.append(" ".join(words))
            if current is not None and key[:3] != current[:3]:
                lines.append("")  # a new paragraph
            current, words = key, []
        words.append(word)
    if words:
        lines.append(" ".join(words))
    return PageText("\n".join(lines).strip(), chars, weighted, dropped)


def spread(pages: int, count: int) -> list[int]:
    """*count* page numbers spread over a document of *pages* pages: the middles of equal parts."""
    count = min(count, pages)
    if count <= 0:
        return []
    return sorted({min(pages - 1, pages * (2 * i + 1) // (2 * count)) for i in range(count)})


def ocr_pdf(data: bytes, pages: int, plan: OcrPlan) -> OcrResult:
    """Read up to ``plan.max_pages`` pages of the PDF *data*, which has *pages* pages."""
    result = OcrResult()
    chosen = spread(pages, plan.max_pages)
    deadline = time.monotonic() + plan.timeout
    # One thread each: the worker reads several documents at once instead.
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    draw = [plan.pdftoppm, "-q", "-gray", "-r", str(plan.dpi), "-x", "0", "-y", "0"]
    draw += ["-W", str(plan.max_side), "-H", str(plan.max_side)]
    read = [plan.tesseract, "stdin", "stdout", "-l", plan.languages, "--dpi", str(plan.dpi)]
    if plan.tessdata:
        read += ["--tessdata-dir", plan.tessdata]
    texts: list[str] = []
    chars, weighted = 0, 0.0
    for number in chosen:
        try:
            page = str(number + 1)
            image = _run([*draw, "-f", page, "-l", page, "-singlefile", "-"], data, deadline, env)
            tsv = _run([*read, "tsv"], image, deadline, env).decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            result.error = (
                f"OCR stopped after {len(result.pages)} of {len(chosen)} pages: {plan.timeout:g} s time limit"
            )
            break
        except OcrError as exc:  # one unreadable page does not spoil the others
            result.error = f"page {number + 1}: {exc}"
            continue
        found = read_tsv(tsv, plan.min_confidence)
        result.pages.append(number)
        texts.append(found.text)
        chars += found.chars
        weighted += found.weighted
        result.dropped += found.dropped
    result.text = "\n\n".join(text for text in texts if text)
    result.confidence = round(weighted / chars, 1) if chars else None
    return result


def _run(command: list[str], data: bytes, deadline: float, env: dict[str, str]) -> bytes:
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    try:
        done = subprocess.run(command, input=data, capture_output=True, timeout=timeout, env=env, check=False)
    except OSError as exc:
        raise OcrError(f"{Path(command[0]).name} could not be run: {exc}") from exc
    if done.returncode != 0 or not done.stdout:
        if done.returncode < 0:
            reason = f"stopped by signal {-done.returncode} (memory or CPU limit)"
        else:
            lines = done.stderr.decode("utf-8", errors="replace").strip().splitlines()
            reason = lines[-1].strip() if lines else f"exit {done.returncode}"
        raise OcrError(f"{Path(command[0]).name}: {reason[:200]}")
    return done.stdout
