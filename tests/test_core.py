from __future__ import annotations

import datetime as dt

import pytest

from source_discovery.core.dates import parse_any_datetime
from source_discovery.core.hashing import canonical_json, digest_json, manifest_root, sha256_hex
from source_discovery.core.knowledge import KnowledgeBase, product_token
from source_discovery.core.langdetect import detect_language
from source_discovery.core.languages import normalize_language, normalize_languages, to_iso639_3
from source_discovery.core.text import counted, decode_bytes
from source_discovery.core.urls import (
    host_matches,
    ip_is_public,
    normalize_url,
    origin_of,
    path_and_query,
    registrable_domain,
    site_root,
    source_id_for,
)
from source_discovery.core.yamlio import safe_load
from tests.mockweb import TEXT_EN, TEXT_TR


class TestUrls:
    def test_normalize(self) -> None:
        assert normalize_url("HTTP://Example.COM:80/a/./b/../c?b=2&a=1#frag") == "http://example.com/a/c?b=2&a=1"
        assert normalize_url("https://example.org") == "https://example.org/"
        assert normalize_url("https://EXAMPLE.org:443/x/") == "https://example.org/x/"

    def test_idna_and_percent_encoding(self) -> None:
        assert normalize_url("https://bücher.de/ä%7e%2F") == "https://xn--bcher-kva.de/%C3%A4~%2F"

    def test_strips_tracking_parameters(self) -> None:
        assert normalize_url("https://example.org/a?utm_source=x&id=3") == "https://example.org/a?id=3"

    def test_scheme_required_unless_default(self) -> None:
        with pytest.raises(ValueError, match="scheme"):
            normalize_url("example.org")
        assert normalize_url("example.org", default_scheme="https") == "https://example.org/"
        assert normalize_url("example.org:8080/a", default_scheme="https") == "https://example.org:8080/a"
        assert normalize_url("localhost:8080", default_scheme="https") == "https://localhost:8080/"
        # Another scheme is not a host name: "mailto:x@example.org" is not https://example.org/.
        for other in ("mailto:someone@example.org", "javascript:alert(1)", "urn:isbn:0451450523", "http:example.org"):
            with pytest.raises(ValueError, match="unsupported URL scheme"):
                normalize_url(other, default_scheme="https")

    def test_registrable_domain(self) -> None:
        assert registrable_domain("www.mevzuat.gov.tr") == "mevzuat.gov.tr"
        assert registrable_domain("a.b.example.co.uk") == "example.co.uk"
        assert registrable_domain("example.org") == "example.org"

    @pytest.mark.parametrize(
        ("host", "pattern", "expected"),
        [
            ("a.gov.tr", "*.gov.tr", True),
            ("gov.tr", ".gov.tr", True),
            ("xgov.tr", "gov.tr", False),
            ("example.org", "=example.org", True),
            ("www.example.org", "=example.org", False),
        ],
    )
    def test_host_matches(self, host: str, pattern: str, expected: bool) -> None:
        assert host_matches(host, pattern) is expected

    @pytest.mark.parametrize(
        ("address", "public"),
        [
            ("10.0.0.1", False),
            ("93.184.216.34", True),
            ("::1", False),
            ("169.254.169.254", False),
            ("100.64.0.1", False),
            ("127.0.0.1", False),
        ],
    )
    def test_ip_is_public(self, address: str, public: bool) -> None:
        assert ip_is_public(address) is public

    def test_helpers(self) -> None:
        assert site_root("https://example.org/a/b?x=1") == "https://example.org/"
        assert origin_of("https://example.org:8443/a") == "https://example.org:8443"
        assert path_and_query("https://example.org/a?b=1") == "/a?b=1"
        assert source_id_for("https://example.org/") == source_id_for("https://example.org/")
        assert len(source_id_for("https://example.org/")) == 20


class TestHashing:
    def test_canonical_json_is_order_independent(self) -> None:
        assert canonical_json({"b": 1, "a": [1, 2]}) == canonical_json({"a": [1, 2], "b": 1})
        assert digest_json({"b": 1, "a": 2}) == digest_json({"a": 2, "b": 1})

    def test_sha256_and_manifest(self) -> None:
        assert sha256_hex(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        root = manifest_root(["b" * 64, "a" * 64])
        assert root == manifest_root(["a" * 64, "b" * 64])
        assert root != manifest_root(["a" * 64])


class TestYaml:
    def test_yaml12_booleans(self) -> None:
        data = safe_load("a: no\nb: on\nc: yes\nd: true\ne: False\nf: off\n")
        assert data == {"a": "no", "b": "on", "c": "yes", "d": True, "e": False, "f": "off"}


class TestDates:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2024-05-01", dt.datetime(2024, 5, 1, tzinfo=dt.timezone.utc)),
            ("2024-05", dt.datetime(2024, 5, 1, tzinfo=dt.timezone.utc)),
            ("2024-05-01T10:00:00+03:00", dt.datetime(2024, 5, 1, 7, tzinfo=dt.timezone.utc)),
            ("2024-05-01T10:00:00Z", dt.datetime(2024, 5, 1, 10, tzinfo=dt.timezone.utc)),
            ("Tue, 15 Nov 1994 08:12:31 GMT", dt.datetime(1994, 11, 15, 8, 12, 31, tzinfo=dt.timezone.utc)),
            ("20240501123000", dt.datetime(2024, 5, 1, 12, 30, tzinfo=dt.timezone.utc)),
            (2021, dt.datetime(2021, 1, 1, tzinfo=dt.timezone.utc)),
        ],
    )
    def test_parse_any_datetime(self, value: object, expected: dt.datetime) -> None:
        assert parse_any_datetime(value) == expected

    @pytest.mark.parametrize("value", ["", "soon", "2024-13-45", None, {"a": 1}])
    def test_invalid(self, value: object) -> None:
        assert parse_any_datetime(value) is None


class TestLanguages:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("tr", "tr"),
            ("TUR", "tr"),
            ("tr-TR", "tr"),
            ("Turkish", "tr"),
            ("Türkçe", "tr"),
            ("eng", "en"),
            ("de_DE", "de"),
            ("", None),
        ],
    )
    def test_normalize_language(self, value: str, expected: str | None) -> None:
        assert normalize_language(value) == expected

    def test_lists_and_639_3(self) -> None:
        assert normalize_languages("tr, en;TR") == ["tr", "en"]
        assert to_iso639_3("tr") == "tur"


class TestLanguageDetection:
    def test_detects_turkish_and_english(self) -> None:
        kb = KnowledgeBase.builtin()
        assert detect_language(TEXT_TR * 3, kb.stopwords, backend="builtin").language == "tr"
        assert detect_language(TEXT_EN * 3, kb.stopwords, backend="builtin").language == "en"

    def test_detects_german_and_scripts(self) -> None:
        kb = KnowledgeBase.builtin()
        german = (
            "Die Stadtbibliothek hat in diesem Frühjahr einen neuen Lesesaal für Kinder und Familien eröffnet. " * 3
        )
        assert detect_language(german, kb.stopwords, backend="builtin").language == "de"
        russian = "Городская библиотека открыла новый читальный зал для детей и семей этой весной. " * 3
        assert detect_language(russian, kb.stopwords, backend="builtin").language == "ru"

    def test_candidates_restrict_result(self) -> None:
        kb = KnowledgeBase.builtin()
        result = detect_language(TEXT_TR * 2, kb.stopwords, backend="builtin", candidates={"en", "de"})
        assert result.language in {"en", "de", None}


class TestKnowledge:
    def test_builtin_agents_and_tokens(self) -> None:
        kb = KnowledgeBase.builtin()
        training = kb.agents.tokens(["training"])
        assert "GPTBot" in training
        assert "CCBot" in training
        assert product_token("GPTBot/1.0 (+https://openai.com)") == "gptbot"
        assert "__usage_ai-training" in kb.agents.policy_tokens

    def test_from_config_extends_licenses_and_stopwords(self) -> None:
        kb = KnowledgeBase.from_config(
            {
                "licenses": [
                    {
                        "licenses": [
                            {
                                "id": "LicenseRef-Test",
                                "name": "Test Licence",
                                "family": "permissive",
                                "aliases": ["test-licence"],
                            }
                        ]
                    }
                ],
                "stopwords": {"tr": ["özelkelime"]},
            }
        )
        definition = kb.licenses.resolve("test-licence")
        assert definition is not None
        assert definition.id == "LicenseRef-Test"
        assert "özelkelime" in kb.stopwords["tr"]
        assert "ve" in kb.stopwords["tr"]


TURKISH = "Türkiye'nin başkenti Ankara'dır. Işık, ağaç, çiçek, öğrenci, şehir, İstanbul, Güneş doğdu."


@pytest.mark.parametrize("encoding", ["utf-8", "cp1254", "iso-8859-9"])
def test_decode_undeclared_turkish(encoding: str) -> None:
    text, _ = decode_bytes(TURKISH.encode(encoding))
    assert text == TURKISH


def test_counted() -> None:
    assert [counted(n, "source") for n in (0, 1, 2)] == ["0 sources", "1 source", "2 sources"]
    assert counted(1, "discoverer error") == "1 discoverer error"
    assert counted(3, "entry", "entries") == "3 entries"


def test_decode_respects_declared_charsets_and_other_languages() -> None:
    text, codec = decode_bytes(TURKISH.encode("cp1254"), "text/html; charset=windows-1252")
    assert codec == "cp1252"  # declared: kept, like a browser does
    assert "baþkenti" in text
    icelandic = "Þetta er íslenska, ég og þú. Það var gott veður í dag."
    assert decode_bytes(icelandic.encode("cp1252")) == (icelandic, "cp1252")
    assert decode_bytes("Café crème, naïve résumé".encode("cp1252"))[0] == "Café crème, naïve résumé"
