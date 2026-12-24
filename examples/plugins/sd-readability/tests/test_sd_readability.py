"""Tests for the example plugins; run with ``pytest`` after ``pip install -e .[test]``."""

from __future__ import annotations

from pathlib import Path

import pytest
from source_discovery.core.models import EvidenceDraft, PriorityResult, Source, Status
from source_discovery.evidence.base import make_evidence
from source_discovery.reporting.base import ReportData, ReportRow
from source_discovery.verification.base import CriterionContext

from sd_readability import ReadabilityCriterion, UrlListReporter, text_statistics
from sd_readability.readability import FORMULAS, count_syllables

TURKISH = (
    "Bu metin kısa cümlelerden oluşur. Okunabilirlik formülü hece sayısını kullanır. "
    "Türkçede her hecede bir ünlü vardır. Bu yüzden heceleri saymak kolaydır."
)


def test_turkish_syllables_are_exact() -> None:
    assert count_syllables("okunabilirlik", "tr") == 6
    assert count_syllables("Türkçe", "tr") == 2
    assert count_syllables("kalem", "tr") == 2


def test_english_syllable_estimate() -> None:
    assert count_syllables("cat", "en") == 1
    assert count_syllables("readable", "en") == 3
    assert count_syllables("make", "en") == 1


def test_statistics_and_formulas() -> None:
    stats = text_statistics(TURKISH, "tr")
    assert stats["sentences"] == 4
    assert stats["words"] == 21
    atesman = FORMULAS["atesman"](stats)
    assert 40 < atesman < 100
    english = text_statistics("The cat sat on the mat. It was a sunny day.", "en")
    assert FORMULAS["flesch"](english) > 90  # very easy text


def make_source() -> Source:
    return Source(id="s1", uri="https://example.org/", host="example.org")


def context(data: dict[str, object] | None) -> CriterionContext:
    evidence = {}
    if data is not None:
        draft = EvidenceDraft(kind="readability", subject="https://example.org/", data=data, method="derived")
        evidence["readability"] = make_evidence(
            draft, source_id="s1", probe="readability", probe_version="0.1.0", run_id=None
        )
    return CriterionContext(source=make_source(), evidence=evidence)


@pytest.mark.parametrize(("score", "status"), [(72.0, Status.PASS), (40.0, Status.WARN), (12.5, Status.FAIL)])
def test_criterion_bands(score: float, status: Status) -> None:
    criterion = ReadabilityCriterion()
    result = criterion.evaluate(context({"score": score, "formula": "atesman", "words": 500}))
    assert result.status == status
    assert result.score == pytest.approx(score / 100)
    assert result.evidence  # cites the readability evidence


def test_criterion_without_evidence_or_score() -> None:
    criterion = ReadabilityCriterion({"on_unknown": "warn"})
    assert criterion.evaluate(context(None)).status == Status.UNKNOWN
    assert criterion.evaluate(context({"score": None, "formula": None, "words": 0})).status == Status.WARN


def test_url_list_reporter(tmp_path: Path) -> None:
    import datetime as dt

    rows = [
        ReportRow(
            source=Source(id="a", uri="https://a.org/", host="a.org"),
            priority=PriorityResult(source_id="a", score=90, tier="A", rank=1),
        ),
        ReportRow(
            source=Source(id="b", uri="https://b.org/", host="b.org"),
            priority=PriorityResult(source_id="b", score=50, tier="C", rank=2),
        ),
        ReportRow(
            source=Source(id="c", uri="https://c.org/", host="c.org"),
            priority=PriorityResult(source_id="c", score=0, excluded=True),
        ),
    ]
    report = ReportData(
        title="t",
        generated_at=dt.datetime.now(dt.timezone.utc),
        version="0",
        profile="p",
        profile_digest="d",
        run=None,
        criteria=[],
        rows=rows,
    )
    (path,) = UrlListReporter().write(report, tmp_path)
    assert path.read_text(encoding="utf-8") == "https://a.org/\nhttps://b.org/\n"
    (path,) = UrlListReporter({"tiers": ["A"], "filename": "a.txt"}).write(report, tmp_path)
    assert path.read_text(encoding="utf-8") == "https://a.org/\n"
