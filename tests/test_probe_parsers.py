from __future__ import annotations

import gzip
import re
import tracemalloc
import zlib

import pytest

from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.sitemaps import gunzip, read_sitemap
from source_discovery.plugins.probes.ai_txt import parse_ai_txt
from source_discovery.plugins.probes.privacy import PAYMENT_CARD_PATTERN, iban_valid, luhn_valid, mask, tckn_valid
from source_discovery.plugins.probes.quality import DEFAULT_THRESHOLDS, evaluate_thresholds, text_metrics
from source_discovery.plugins.probes.rsl import effective_usage, parse_rsl
from source_discovery.plugins.probes.tdmrep import match_tdmrep_rules
from source_discovery.plugins.probes.volume import parse_sitemap
from tests.mockweb import TEXT_EN

XML_BOMB = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>&lol2;</loc></url></urlset>"""


class TestTdmRep:
    RULES = [
        {"location": "/open/*", "tdm-reservation": 0},
        {"location": "/*", "tdm-reservation": 1, "tdm-policy": "https://example.org/policy.json"},
    ]

    def test_first_matching_rule_wins(self) -> None:
        assert match_tdmrep_rules(self.RULES, "/open/page")["tdm-reservation"] == 0
        assert match_tdmrep_rules(self.RULES, "/other")["tdm-reservation"] == 1

    def test_invalid_rules_are_ignored(self) -> None:
        assert match_tdmrep_rules(["x", {"location": ""}, {"no": "location"}], "/") is None


class TestRsl:
    DOCUMENT = b"""<rsl xmlns="https://rslstandard.org/rsl">
      <content url="https://example.org/">
        <license>
          <permits type="usage">search ai-index</permits>
          <prohibits type="usage">ai-train</prohibits>
          <payment type="attribution"/>
        </license>
      </content>
    </rsl>"""

    def test_parse_and_effective_usage(self) -> None:
        entries = parse_rsl(self.DOCUMENT)
        assert entries[0]["content_url"] == "https://example.org/"
        usage = effective_usage(entries[0])
        assert usage["ai_train"] == "prohibited"
        assert usage["search"] == "permitted"
        assert usage["ai_index"] == "permitted"
        # a non-empty permit list implicitly excludes unlisted usages
        assert usage["ai_input"] == "prohibited"
        assert entries[0]["payment"] == ["attribution"]

    def test_all_token(self) -> None:
        entries = parse_rsl(b"<license><permits type='usage'>all</permits></license>")
        assert set(effective_usage(entries[0]).values()) == {"permitted"}

    def test_entities_are_rejected(self) -> None:
        with pytest.raises(Exception, match=r"(?i)entit"):
            parse_rsl(XML_BOMB)


class TestAiTxt:
    def test_parse(self) -> None:
        parsed = parse_ai_txt("# Spawning ai.txt\nUser-Agent: *\nDisallow: *.txt\nDisallow: *.jpg\nAllow: *.md\n")
        assert parsed["text_disallowed"] is True
        assert parsed["images_disallowed"] is True
        assert parsed["disallow_all"] is False

    def test_disallow_all(self) -> None:
        assert parse_ai_txt("User-Agent: *\nDisallow: /\n")["disallow_all"] is True

    def test_allow_overrides_text(self) -> None:
        assert parse_ai_txt("User-Agent: *\nDisallow: *.txt\nAllow: *.txt\n")["text_disallowed"] is False
        partial = parse_ai_txt("User-Agent: *\nDisallow: /\nAllow: *.md\n")
        assert partial["text_disallowed"] is True
        assert "*.md" not in partial["text_disallowed_patterns"]


class TestSitemaps:
    def test_urlset_and_index(self) -> None:
        kind, locations, lastmods = parse_sitemap(
            b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            b"<url><loc> https://example.org/a </loc><lastmod>2026-01-02</lastmod></url>"
            b"<url><loc>https://example.org/b</loc></url></urlset>"
        )
        assert kind == "urlset"
        assert locations == ["https://example.org/a", "https://example.org/b"]
        assert lastmods == ["2026-01-02"]
        kind, locations, _ = parse_sitemap(
            b"<sitemapindex><sitemap><loc>https://example.org/s1.xml</loc></sitemap></sitemapindex>"
        )
        assert kind == "sitemapindex"
        assert locations == ["https://example.org/s1.xml"]

    def test_gzip_is_bounded(self) -> None:
        compressed = gzip.compress(b"a" * 1_000_000)
        assert len(gunzip(compressed, 1000)) == 1000

    def test_entities_are_rejected(self) -> None:
        with pytest.raises(Exception, match=r"(?i)entit"):
            parse_sitemap(XML_BOMB)

    def test_sitemap_cut_short_keeps_its_entries(self) -> None:
        # A sitemap larger than the limit, or whose download was cut, was "unparseable": the
        # XML of its first 20 MB does not end. Read as it is parsed, it keeps its entries
        # before the cut, and no tree is built (a tree of 20 MB took about 120 MB).
        entries = "".join(
            f"<url><loc>https://ornek.gov.tr/tr/haber/{i}</loc>"
            f'<xhtml:link rel="alternate" hreflang="tr" href="https://ornek.gov.tr/tr/haber/{i}"/>'
            f'<xhtml:link rel="alternate" hreflang="en" href="https://ornek.gov.tr/en/news/{i}"/></url>'
            for i in range(40_000)
        )
        xml = (
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">'
            + entries
            + "</urlset>"
        ).encode()
        tracemalloc.start()
        try:
            whole = read_sitemap(xml)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert (whole.kind, len(whole.locations), whole.complete) == ("urlset", 40_000, True)
        assert set(whole.languages) == {"tr"}
        assert peak < 30_000_000  # the tree took 60 MB
        cut = read_sitemap(xml[: len(xml) // 2], complete=False)
        assert cut.complete is False
        assert 18_000 < len(cut.locations) < 22_000  # about half
        assert cut.locations == whole.locations[: len(cut.locations)]
        with pytest.raises(Exception, match=r"(?i)unclosed|no element"):
            read_sitemap(xml[: len(xml) // 2])  # a sitemap said to be whole is not
        # Compressed: read up to the limit, decompressed a piece at a time.
        compressed = gzip.compress(xml)
        assert read_sitemap(compressed).locations == whole.locations
        partly = read_sitemap(compressed, limit=len(xml) // 4)
        assert partly.complete is False
        assert partly.locations == whole.locations[: len(partly.locations)]
        assert 9_000 < len(partly.locations) < 11_000  # about a quarter
        cut_stream = read_sitemap(compressed[: len(compressed) // 2], complete=False)
        assert cut_stream.complete is False
        assert cut_stream.locations
        # A damaged stream, entities and markup that is not XML still raise.
        with pytest.raises(zlib.error):
            read_sitemap(b"\x1f\x8b\x08\x00" + b"bozuk" * 20)
        with pytest.raises(Exception, match=r"(?i)entit"):
            read_sitemap(XML_BOMB, complete=False)
        with pytest.raises(Exception, match=r"(?i)mismatched"):
            read_sitemap(b"<html><body><p>Bulunamadi<br></body></html>", complete=False)


class TestPrivacyValidators:
    @pytest.mark.parametrize(
        ("value", "valid"), [("4111 1111 1111 1111", True), ("4111 1111 1111 1112", False), ("1234", False)]
    )
    def test_luhn(self, value: str, valid: bool) -> None:
        assert luhn_valid(value) is valid

    @pytest.mark.parametrize(
        ("value", "valid"),
        [
            ("GB82 WEST 1234 5698 7654 32", True),
            ("TR33 0006 1005 1978 6457 8413 26", True),
            ("GB82 WEST 1234 5698 7654 33", False),
            ("XX00", False),
        ],
    )
    def test_iban(self, value: str, valid: bool) -> None:
        assert iban_valid(value) is valid

    @pytest.mark.parametrize(
        ("value", "valid"), [("10000000146", True), ("10000000147", False), ("01234567890", False), ("123", False)]
    )
    def test_tckn(self, value: str, valid: bool) -> None:
        assert tckn_valid(value) is valid

    @pytest.mark.parametrize(
        ("text", "found"),
        [
            ("Kart: 4111 1111 1111 1111.", True),
            ("4111-1111-1111-1111", True),
            ("5500000000000004", True),
            ("Amex 3782 822463 10005", True),
            ("4111 1111-1111 1111", False),  # inconsistent separators
            ("4111 1111 1111 1111 22", False),  # part of a longer number
            ("row 1234567890123452", False),  # no issuer prefix (Luhn-valid)
            ("id a4111111111111111", False),  # inside a token
            ("1453201511283036612", False),  # 19-digit identifier
        ],
    )
    def test_payment_card_pattern(self, text: str, found: bool) -> None:
        matches = [m.group(0) for m in re.finditer(PAYMENT_CARD_PATTERN, text) if luhn_valid(m.group(0))]
        assert bool(matches) is found

    def test_mask(self) -> None:
        assert mask("jane.doe@example.org") == "j**e.d*e@e*****e.o*g"
        assert "1111" not in mask("4111 1111 1111 1111")


class TestQualityMetrics:
    def test_good_text_passes(self) -> None:
        kb = KnowledgeBase.builtin()
        text = (
            "\n".join(TEXT_EN for _ in range(1))
            + "\n"
            + "\n".join(
                f"Line {i} describes the archive in a complete sentence about item number {i}." for i in range(40)
            )
        )
        metrics = text_metrics([text], kb.stopwords.get("en"))
        score, failed = evaluate_thresholds(metrics, DEFAULT_THRESHOLDS)
        assert metrics["words"] > 200
        assert failed == []
        assert score == 1.0

    def test_boilerplate_fails(self) -> None:
        text = "\n".join(["Home", "Login", "Menu", "lorem ipsum", "Home", "Login"] * 10)
        metrics = text_metrics([text], None)
        score, failed = evaluate_thresholds(metrics, DEFAULT_THRESHOLDS)
        assert "min_words" in failed
        assert "lorem_ipsum" in failed
        assert score < 0.5
        assert metrics["stopword_ratio"] is None
