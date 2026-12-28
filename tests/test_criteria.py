from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from source_discovery.core.errors import ConfigError, PluginError
from source_discovery.core.models import Status
from source_discovery.core.plugin import PluginKind
from tests.helpers import criterion_ctx, evaluate, license_entry, plugin, result, source

PAGE_OK = {
    "status": 200,
    "ok": True,
    "is_html": True,
    "elapsed_ms": 120,
    "redirected_offsite": False,
    "blocked_by_robots": False,
}


class TestAvailability:
    def test_ok(self) -> None:
        assert evaluate("availability", page=PAGE_OK).status == Status.PASS

    def test_http_error(self) -> None:
        outcome = evaluate("availability", page={**PAGE_OK, "status": 404, "ok": False})
        assert outcome.status == Status.FAIL

    def test_blocked_by_robots(self) -> None:
        outcome = evaluate(
            "availability",
            page={**PAGE_OK, "status": None, "ok": False, "blocked_by_robots": True, "error": "blocked by robots.txt"},
        )
        assert outcome.status in (Status.FAIL, Status.UNKNOWN, Status.WARN)

    def test_missing_evidence_is_unknown(self) -> None:
        assert evaluate("availability").status == Status.UNKNOWN

    @pytest.mark.parametrize(
        "page",
        [
            {"status": 0, "ok": False, "error": "timeout: read", "error_kind": "timeout"},
            {"status": 0, "ok": False, "error": "connection failed: reset", "error_kind": "connect"},
            {
                "status": 0,
                "ok": False,
                "error": "not fetched: robots.txt returned HTTP 503",
                "error_kind": "robots_unavailable",
            },
            {"status": 503, "ok": False, "error": None, "error_kind": None},
            {"status": 429, "ok": False, "error": None, "error_kind": None},
        ],
    )
    def test_transient_failures_are_unknown(self, page: dict[str, object]) -> None:
        outcome = evaluate("availability", page={**PAGE_OK, **page})
        assert outcome.status == Status.UNKNOWN
        assert outcome.details["transient"] is True
        assert evaluate("availability", {"on_transient": "fail"}, page={**PAGE_OK, **page}).status == Status.FAIL

    def test_permanent_failures_fail(self) -> None:
        assert evaluate("availability", page={**PAGE_OK, "status": 410, "ok": False}).status == Status.FAIL
        blocked = {**PAGE_OK, "status": 0, "ok": False, "error": "private network", "error_kind": "blocked_network"}
        assert evaluate("availability", page=blocked).status == Status.FAIL


class TestRobots:
    def test_unreachable_robots_txt_is_unknown_not_a_refusal(self) -> None:
        data = {"mode": "disallow_all", "status": None, "warnings": ["robots.txt unreachable (connect: reset)"]}
        outcome = evaluate("robots", robots=data)
        assert outcome.status == Status.UNKNOWN
        assert "could not be fetched" in outcome.message
        assert evaluate("robots", robots={**data, "status": 503}).message.startswith("robots.txt answered HTTP 503")
        assert evaluate("robots", {"unreachable": "fail"}, robots=data).status == Status.FAIL


class TestAccess:
    def test_unfetched_landing_page_is_unknown(self) -> None:
        data = {"methods": [], "probable_methods": [], "https": True, "landing_error": "timeout: read"}
        assert evaluate("access", access=data).status == Status.UNKNOWN
        assert evaluate("access", access={**data, "landing_error": None}).status == Status.FAIL


class TestLicense:
    def test_open_licence_passes(self) -> None:
        data = {"primary": license_entry("CC-BY-4.0"), "candidates": [license_entry("CC-BY-4.0")], "found": True}
        outcome = evaluate("license", license=data)
        assert outcome.status == Status.PASS
        assert outcome.score == 1.0
        assert outcome.details["family"] == "permissive"

    def test_all_rights_reserved_fails(self) -> None:
        entry = license_entry("LicenseRef-All-Rights-Reserved", method="footer", confidence=0.7)
        outcome = evaluate("license", license={"primary": entry, "candidates": [entry], "found": True})
        assert outcome.status == Status.FAIL

    def test_unknown(self) -> None:
        outcome = evaluate("license", license={"primary": None, "candidates": [], "found": False})
        assert outcome.status == Status.UNKNOWN
        outcome = evaluate("license", {"on_unknown": "fail"}, license={"primary": None, "candidates": []})
        assert outcome.status == Status.FAIL

    def test_required_attributes(self) -> None:
        entry = license_entry("CC-BY-NC-4.0")
        data = {"primary": entry, "candidates": [entry]}
        outcome = evaluate(
            "license",
            {"allowed_families": ["permissive", "non_commercial"], "require_attributes": {"commercial_use": True}},
            license=data,
        )
        assert outcome.status == Status.FAIL
        assert "commercial_use" in outcome.message

    def test_low_confidence_warns(self) -> None:
        entry = license_entry("CC-BY-4.0", method="main_text", confidence=0.4)
        outcome = evaluate("license", license={"primary": entry, "candidates": [entry]})
        assert outcome.status == Status.WARN

    def test_a_licence_named_only_in_the_main_text_is_a_review_case(self) -> None:
        # A licence in a page's running text is often a quoted work's, a photo's or the source data's.
        entry = license_entry("CC-BY-4.0", method="main_text", confidence=0.55)
        data = {"primary": entry, "candidates": [entry]}
        outcome = evaluate("license", license=data)
        assert outcome.status == Status.WARN
        assert outcome.details["review_method"] == "main_text"
        assert "main_text" in outcome.message
        # The same licence in the page's markup or the platform's metadata passes.
        for method in ("rel_license", "footer", "license_page", "declared"):
            other = license_entry("CC-BY-4.0", method=method, confidence=0.8)
            assert evaluate("license", license={"primary": other, "candidates": [other]}).status == Status.PASS
        # A profile can go back to the old rule.
        assert evaluate("license", {"review_methods": []}, license=data).status == Status.PASS

    def test_a_document_that_states_stricter_terms_is_a_review_case(self) -> None:
        # A Zenodo record under CC BY whose PDF says CC BY-NC, or "Tüm hakları saklıdır" on its copyright page.
        entry = license_entry("CC-BY-4.0", method="declared", confidence=0.85)
        data = {"primary": entry, "candidates": [entry]}
        for stated in ("CC-BY-NC-4.0", "LicenseRef-All-Rights-Reserved"):
            line = {"id": stated, "family": license_entry(stated)["family"], "raw": "x", "file": "a.pdf"}
            ctx = criterion_ctx(license=data, content={"licence_statements": [line]})
            outcome = evaluate("license", ctx=ctx)
            assert outcome.status == Status.WARN, stated
            assert stated in outcome.message
            assert outcome.details["document_licences"][0]["id"] == stated
            assert evaluate("license", {"on_document_terms": "fail"}, ctx=ctx).status == Status.FAIL

    def test_a_document_that_states_the_same_or_an_acceptable_licence_passes(self) -> None:
        entry = license_entry("CC-BY-4.0", method="declared", confidence=0.85)
        data = {"primary": entry, "candidates": [entry]}
        for stated in ("CC-BY-3.0", "CC0-1.0", "CC-BY-SA-4.0"):  # same family, more open, acceptable copyleft
            line = {"id": stated, "family": license_entry(stated)["family"], "raw": "x", "file": "a.pdf"}
            ctx = criterion_ctx(license=data, content={"licence_statements": [line]})
            assert evaluate("license", ctx=ctx).status == Status.PASS, stated
        # Recorded where it is stricter, so that the stricter one can be applied.
        line = {"id": "CC-BY-SA-4.0", "family": "copyleft", "raw": "x", "file": "a.pdf"}
        outcome = evaluate("license", ctx=criterion_ctx(license=data, content={"licence_statements": [line]}))
        assert outcome.details["document_licences"][0]["id"] == "CC-BY-SA-4.0"

    def test_declared_licence_can_be_ignored(self) -> None:
        entry = license_entry("CC-BY-4.0", method="declared", confidence=0.85)
        outcome = evaluate("license", {"use_declared": False}, license={"primary": entry, "candidates": [entry]})
        assert outcome.status == Status.UNKNOWN

    def test_a_database_licence_does_not_cover_the_works_in_it(self) -> None:
        # ODC-By and ODbL say so themselves (section 2.4): the texts of a corpus under them stay their authors'.
        entry = license_entry("ODC-By-1.0", method="declared", confidence=0.75)
        data = {"primary": entry, "candidates": [entry], "found": True}
        outcome = evaluate("license", license=data)
        assert outcome.status == Status.WARN
        assert "database licence" in outcome.message
        assert outcome.details["contents_not_covered"]["licence_terms"] is True
        # Where the contents are facts (open data tables), a profile lets it pass; the finding stays.
        facts = evaluate("license", {"on_contents_not_covered": "pass"}, license=data)
        assert facts.status == Status.PASS
        assert facts.details["contents_not_covered"]["licence_terms"] is True
        strict = evaluate("license", {"on_contents_not_covered": "fail"}, license=data)
        assert strict.status == Status.FAIL
        assert strict.score == 0.0

    def test_a_statement_that_the_licence_covers_only_the_compilation(self) -> None:
        entry = license_entry("CC0-1.0", method="declared", confidence=0.75)
        statement = {
            "phrase": "We do not own any of the text",
            "location": "main text",
            "url": "https://huggingface.co/datasets/org/web",
            "excerpt": "We do not own any of the text from which these data has been extracted.",
            "artifact": "0" * 64,
        }
        data = {"primary": entry, "candidates": [entry], "found": True, "contents_not_covered": [statement]}
        outcome = evaluate("license", license=data)
        assert outcome.status == Status.WARN
        assert 'the source says "We do not own any of the text"' in outcome.message
        found = outcome.details["contents_not_covered"]
        assert found["licence_terms"] is False
        assert found["statements"] == [statement]
        # It never makes a licence that is not acceptable any better.
        refused = license_entry("LicenseRef-All-Rights-Reserved", method="footer", confidence=0.7)
        data = {"primary": refused, "candidates": [refused], "contents_not_covered": [statement]}
        assert evaluate("license", license=data).status == Status.FAIL

    def test_evidence_gathered_before_the_licence_knowledge(self) -> None:
        # A rescore judges stored evidence: no statements were looked for then, and the licence's
        # attributes were copied from an older knowledge base. The knowledge base of today decides.
        stored = license_entry("ODC-By-1.0", method="declared", confidence=0.75)
        del stored["attributes"]["covers_contents"]
        assert evaluate("license", license={"primary": stored, "candidates": [stored]}).status == Status.WARN
        cc0 = license_entry("CC0-1.0", method="declared", confidence=0.75)
        assert evaluate("license", license={"primary": cc0, "candidates": [cc0]}).status == Status.PASS


class TestLanguage:
    def test_share_thresholds(self) -> None:
        params = {"languages": ["tr"], "min_share": 0.6, "warn_share": 0.2}

        def data(share: float) -> dict[str, object]:
            return {
                "detected": [{"lang": "tr", "share": share}, {"lang": "en", "share": 1 - share}],
                "primary": "tr" if share >= 0.5 else "en",
                "chars": 5000,
                "pages_detected": 3,
            }

        assert evaluate("language", params, language=data(0.9)).status == Status.PASS
        assert evaluate("language", params, language=data(0.3)).status == Status.WARN
        assert evaluate("language", params, language=data(0.1)).status == Status.FAIL

    def test_wants_the_profiles_languages_unless_it_lists_its_own(self) -> None:
        # One setting (vars.languages) for the languages pages are read in and the verdict.
        turkish = {"detected": [{"lang": "tr", "share": 0.9}], "primary": "tr", "chars": 5000, "pages_detected": 3}

        def wanted(params: dict[str, Any], variables: dict[str, Any]) -> tuple[Status, list[str]]:
            outcome = evaluate("language", params, ctx=criterion_ctx(variables=variables, language=turkish))
            return outcome.status, outcome.details["wanted"]

        assert wanted({}, {"languages": ["tr"]}) == (Status.PASS, ["tr"])
        assert wanted({}, {"languages": "tr, az"}) == (Status.PASS, ["az", "tr"])
        assert wanted({}, {}) == (Status.FAIL, ["en"])
        assert wanted({"languages": ["en"]}, {"languages": ["tr"]}) == (Status.FAIL, ["en"])
        assert wanted({"languages": []}, {"languages": ["tr"]}) == (Status.PASS, ["tr"])
        record = source(kind="dataset")
        sized = {"by_language": {"tr": {"bytes": 900}, "en": {"bytes": 100}}, "data_bytes": 1000}
        ctx = criterion_ctx(record, variables={"languages": ["tr"]}, language={"chars": 0}, content=sized)
        assert evaluate("language", {}, ctx=ctx).status == Status.PASS

    def test_insufficient_text(self) -> None:
        outcome = evaluate(
            "language",
            {"languages": ["tr"]},
            language={"detected": [], "primary": None, "chars": 10, "pages_detected": 0},
        )
        assert outcome.status == Status.UNKNOWN

    def test_declared_language_for_datasets(self) -> None:
        ctx = criterion_ctx(
            source("https://example.org/dataset/x", kind="dataset"),
            language={
                "detected": [],
                "primary": None,
                "chars": 0,
                "pages_detected": 0,
                "declared": ["tr"],
                "declared_claims": ["tr"],
            },
        )
        outcome = evaluate("language", {"languages": ["tr"]}, ctx=ctx)
        assert outcome.status == Status.PASS

    @staticmethod
    def platform_page(kind: str, claims: list[str]) -> object:
        """A record on a platform whose page text is in English, whatever the content's language."""
        return criterion_ctx(
            source("https://archive.org/details/x", kind=kind),
            language={
                "detected": [{"lang": "en", "share": 1.0}],
                "primary": "en",
                "chars": 20000,
                "pages_detected": 3,
                "declared": ["en"],
                "declared_claims": claims,
            },
        )

    def test_catalogue_declaration_beats_platform_text(self) -> None:
        outcome = evaluate("language", {"languages": ["tr"]}, ctx=self.platform_page("document", ["tr"]))
        assert outcome.status == Status.PASS
        assert outcome.score == 1.0
        assert outcome.details["basis"] == "catalogue"
        assert "page text: en" in outcome.message

    def test_multilingual_catalogue_record(self) -> None:
        claims = ["ru", "zh", "de", "tr", "fr"]
        anywhere = evaluate("language", {"languages": ["tr"]}, ctx=self.platform_page("dataset", claims))
        assert anywhere.status == Status.PASS
        assert anywhere.score == pytest.approx(0.2)
        params = {"languages": ["tr"], "declared_match": "majority", "min_share": 0.6, "warn_share": 0.2}
        assert evaluate("language", params, ctx=self.platform_page("dataset", claims)).status == Status.WARN
        params["warn_share"] = 0.3
        assert evaluate("language", params, ctx=self.platform_page("dataset", claims)).status == Status.FAIL

    def test_catalogue_record_without_wanted_language(self) -> None:
        outcome = evaluate("language", {"languages": ["tr"]}, ctx=self.platform_page("dataset", ["en", "de"]))
        assert outcome.status == Status.FAIL
        assert outcome.score == 0.0

    def test_websites_are_judged_by_their_text(self) -> None:
        outcome = evaluate("language", {"languages": ["tr"]}, ctx=self.platform_page("website", ["tr"]))
        assert outcome.status == Status.FAIL
        assert outcome.details["basis"] == "text"

    def test_catalogue_kinds_are_configurable(self) -> None:
        params = {"languages": ["tr"], "catalog_kinds": ["dataset"]}
        assert evaluate("language", params, ctx=self.platform_page("document", ["tr"])).status == Status.FAIL
        params = {"languages": ["tr"], "use_declared": False}
        assert evaluate("language", params, ctx=self.platform_page("dataset", ["tr"])).status == Status.FAIL


class TestDomain:
    @pytest.mark.parametrize(
        ("uri", "params", "expected"),
        [
            ("https://www.mevzuat.gov.tr/", {"allow": ["*.gov.tr"]}, Status.PASS),
            ("https://example.com/", {"allow": ["*.gov.tr"]}, Status.FAIL),
            ("https://spam.example/", {"deny": ["re:^spam\\."]}, Status.FAIL),
            ("https://example.edu.tr/", {"allow_tlds": ["tr"]}, Status.PASS),
            ("https://example.ru/", {"deny_tlds": ["ru"]}, Status.FAIL),
            ("https://example.org/", {}, Status.PASS),
        ],
    )
    def test_patterns(self, uri: str, params: dict[str, object], expected: Status) -> None:
        assert evaluate("domain", params, ctx=criterion_ctx(source(uri))).status == expected

    def test_scores(self) -> None:
        ctx = criterion_ctx(source("https://data.example.gov.tr/"))
        assert evaluate("domain", {"scores": {"*.gov.tr": 0.9}}, ctx=ctx).score == 0.9


class TestRule:
    def test_fail_warn_pass(self) -> None:
        params = {
            "fail_when": "source.tld == 'xyz'",
            "warn_when": "host_in(source.host, ['gov.tr'])",
            "pass_when": "True",
            "messages": {"warn": "official site"},
        }
        assert evaluate("rule", params, ctx=criterion_ctx(source("https://a.xyz/"))).status == Status.FAIL
        warned = evaluate("rule", params, ctx=criterion_ctx(source("https://mevzuat.gov.tr/")))
        assert warned.status == Status.WARN
        assert warned.message == "official site"
        assert evaluate("rule", params, ctx=criterion_ctx(source("https://a.org/"))).status == Status.PASS

    def test_review_flag_only_on_non_passing_results(self) -> None:
        params = {"warn_when": "source.tld == 'tr'", "review": True}
        flagged = evaluate("rule", params, ctx=criterion_ctx(source("https://mevzuat.gov.tr/")))
        assert flagged.status == Status.WARN
        assert flagged.details["review"] is True
        passed = evaluate("rule", params, ctx=criterion_ctx(source("https://example.org/")))
        assert passed.status == Status.PASS
        assert "review" not in passed.details

    def test_automatic_default(self) -> None:
        ctx = criterion_ctx(source("https://a.org/"))
        assert evaluate("rule", {"fail_when": "source.tld == 'xyz'"}, ctx=ctx).status == Status.PASS
        assert evaluate("rule", {"pass_when": "source.tld == 'xyz'"}, ctx=ctx).status == Status.FAIL
        both = {"pass_when": "source.tld == 'xyz'", "fail_when": "source.tld == 'abc'"}
        assert evaluate("rule", both, ctx=ctx).status == Status.UNKNOWN
        assert evaluate("rule", {**both, "default": "warn"}, ctx=ctx).status == Status.WARN

    def test_unknown_evidence(self) -> None:
        params = {"fail_when": "evidence.license.found == False", "requires": ["license"]}
        outcome = evaluate("rule", params, ctx=criterion_ctx())
        assert outcome.status == Status.UNKNOWN

    def test_score_expression(self) -> None:
        params = {"pass_when": "True", "score": "0.25 + 0.5"}
        assert evaluate("rule", params).score == 0.75

    def test_invalid_expression_is_a_config_error(self) -> None:
        with pytest.raises((ConfigError, PluginError)):
            plugin(PluginKind.CRITERION, "rule", {"fail_when": "__import__('os')"})

    def test_labels_are_not_available_during_verification(self) -> None:
        with pytest.raises((ConfigError, PluginError), match="labels"):
            plugin(PluginKind.CRITERION, "rule", {"fail_when": "labels.sector == 'kamu'"})

    def test_readme_example(self) -> None:
        params = {
            "fail_when": "matches(source.path, '/(forum|topic|konu)/') or "
            "contains(default(evidence.html_meta.jsonld_types, []), 'DiscussionForumPosting')"
        }
        forum = criterion_ctx(source("https://example.org/forum/1"), html_meta={"jsonld_types": []})
        assert evaluate("rule", params, ctx=forum).status == Status.FAIL
        qa = criterion_ctx(html_meta={"jsonld_types": ["DiscussionForumPosting"]})
        assert evaluate("rule", params, ctx=qa).status == Status.FAIL
        article = criterion_ctx(html_meta={"jsonld_types": ["Article"]})
        assert evaluate("rule", params, ctx=article).status == Status.PASS
        not_html = criterion_ctx(html_meta={"html": False})
        assert evaluate("rule", params, ctx=not_html).status == Status.PASS
        assert "html_meta" in plugin(PluginKind.CRITERION, "rule", params).required_evidence()  # type: ignore[attr-defined]

    def test_requires_a_condition(self) -> None:
        with pytest.raises((ConfigError, PluginError)):
            plugin(PluginKind.CRITERION, "rule", {})


class TestUsageRights:
    def test_open_licence_allows_ai_training(self) -> None:
        outcome = evaluate("usage_rights", license={"primary": license_entry("CC-BY-SA-4.0")})
        assert outcome.status == Status.PASS
        assert "share_alike" in outcome.message

    def test_noncommercial_licence(self) -> None:
        outcome = evaluate(
            "usage_rights", {"purposes": ["commercial"]}, license={"primary": license_entry("CC-BY-NC-4.0")}
        )
        assert outcome.status == Status.FAIL

    def test_optout_forbids_training(self) -> None:
        ctx = criterion_ctx(
            results={"ai_optout": result("ai_optout", "fail")}, license={"primary": license_entry("CC-BY-4.0")}
        )
        assert evaluate("usage_rights", ctx=ctx).status == Status.FAIL

    def test_terms_restriction(self) -> None:
        ctx = criterion_ctx(license={"primary": license_entry("CC-BY-4.0")}, terms={"prohibits_ai": True})
        assert evaluate("usage_rights", ctx=ctx).status == Status.WARN
        assert evaluate("usage_rights", {"on_terms_restriction": "fail"}, ctx=ctx).status == Status.FAIL

    def test_exceptions(self) -> None:
        params = {
            "exceptions": [
                {
                    "name": "official",
                    "when": "source.host == 'www.resmigazete.gov.tr'",
                    "status": "warn",
                    "message": "official work",
                }
            ]
        }
        ctx = criterion_ctx(source("https://www.resmigazete.gov.tr/"), license={"primary": None})
        outcome = evaluate("usage_rights", params, ctx=ctx)
        assert outcome.status == Status.WARN
        assert outcome.details["exception"] == "official"


class TestVolume:
    def test_thresholds(self) -> None:
        assert evaluate("volume", volume={"estimated_text_bytes": 10_000}).status == Status.FAIL
        good = evaluate("volume", volume={"estimated_text_bytes": 5_000_000})
        assert good.status == Status.PASS
        assert 0 < good.score < 1
        assert evaluate("volume", volume={"estimated_text_bytes": 2_000_000_000}).score == 1.0

    def test_unknown(self) -> None:
        assert evaluate("volume", volume={}).status == Status.UNKNOWN


class TestFreshness:
    def test_recent_and_stale(self) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        recent = {"headers": {"last-modified": (now - dt.timedelta(days=10)).strftime("%a, %d %b %Y %H:%M:%S GMT")}}
        assert evaluate("freshness", page=recent).status == Status.PASS
        yesterday = {"headers": {"last-modified": (now - dt.timedelta(days=1)).strftime("%a, %d %b %Y %H:%M:%S GMT")}}
        assert evaluate("freshness", page=yesterday).message == "updated 1 day ago (last-modified header)"
        stale = evaluate("freshness", volume={"latest_lastmod": "2015-01-01"})
        assert stale.status == Status.WARN
        assert stale.score < 0.1

    def test_unknown(self) -> None:
        assert evaluate("freshness", page={"headers": {}}).status == Status.UNKNOWN


class TestPrivacy:
    def test_clean_and_dense(self) -> None:
        def data(count: int, detector: str = "email") -> dict[str, object]:
            return {
                "chars": 100_000,
                "detectors": {detector: {"count": count}},
                "privacy_policy": True,
                "ugc_signals": [],
            }

        assert evaluate("privacy", privacy=data(0)).status == Status.PASS
        assert evaluate("privacy", privacy=data(20)).status == Status.WARN
        assert evaluate("privacy", privacy=data(80)).status == Status.FAIL
        assert evaluate("privacy", privacy=data(1, "payment_card")).status == Status.FAIL


class TestAiOptOut:
    def test_no_signals_pass(self) -> None:
        robots = {
            "mode": "parsed",
            "ai_agents": {"blocked": [], "explicitly_blocked": [], "by_category": {}},
            "policy_tokens": {},
            "content_usage": {"effective": {}},
            "content_signals": {"effective": {}},
            "wildcard_disallows_all": False,
        }
        ctx = criterion_ctx(
            robots=robots,
            page={"headers": {}},
            tdmrep={"reservation": None},
            html_meta={"noai": False, "noimageai": False},
            ai_txt={"found": False},
            rsl={"found": False},
        )
        outcome = evaluate("ai_optout", ctx=ctx)
        assert outcome.status == Status.PASS
        assert outcome.score == 0.8

    @pytest.mark.parametrize(
        ("robots", "page", "missed"),
        [
            ({"mode": "disallow_all"}, {"error": "not fetched: robots.txt unreachable", "error_kind": "robots_unavailable"},
             "robots.txt and the landing page"),
            ({"mode": "allow_all"}, {"status": 503, "headers": {}}, "the landing page"),
            ({"mode": "allow_all"}, {"status": 200, "headers": {}, "placeholder": "maintenance"}, "the landing page"),
        ],
    )  # fmt: skip
    def test_nothing_read_is_not_a_pass(self, robots: dict[str, Any], page: dict[str, Any], missed: str) -> None:
        # robots.txt unavailable or the page not fetched: the other signals were checked on
        # nothing, and an opt-out in robots.txt went unseen: the source passed.
        ctx = criterion_ctx(
            robots=robots,
            page=page,
            tdmrep={"reservation": None},
            html_meta={"noai": False, "noimageai": False},
            ai_txt={"found": False},
            rsl={"found": False},
        )
        outcome = evaluate("ai_optout", ctx=ctx)
        assert outcome.status == Status.UNKNOWN
        assert outcome.message == f"no opt-out signal found, but {missed} could not be read"
        assert "http_header" not in outcome.details["checked"]
        # An opt-out found elsewhere still counts.
        ctx.evidence["tdmrep"] = ctx.evidence["tdmrep"].model_copy(update={"data": {"reservation": 1}})
        assert evaluate("ai_optout", ctx=ctx).status == Status.FAIL

    def test_a_file_not_read_is_not_counted_as_checked(self) -> None:
        robots = {"mode": "allow_all"}
        ctx = criterion_ctx(
            robots=robots,
            page={"status": 200, "headers": {}},
            tdmrep={"reservation": None, "well_known": {"status": 504, "error": None}},
            html_meta={"noai": False, "noimageai": False},
            ai_txt={"status": None, "found": False, "error": "timeout: read timed out"},
            rsl={"found": False, "urls": ["https://a.example/license.xml"], "errors": ["...: 404"]},
        )
        outcome = evaluate("ai_optout", ctx=ctx)
        assert outcome.status == Status.PASS  # robots.txt and the page were read: no refusal there
        assert outcome.details["unavailable"] == ["ai_txt", "rsl", "tdmrep"]
        assert not {"ai_txt", "rsl", "tdmrep"} & set(outcome.details["checked"])
        assert outcome.confidence == 0.4
        # A missing file (4xx) was checked: there is none.
        ctx.evidence["ai_txt"] = ctx.evidence["ai_txt"].model_copy(update={"data": {"status": 404, "found": False}})
        assert "ai_txt" in evaluate("ai_optout", ctx=ctx).details["checked"]

    def test_header_refusal(self) -> None:
        ctx = criterion_ctx(page={"headers": {"content-usage": "train-ai=n"}})
        outcome = evaluate(
            "ai_optout",
            {
                "signals": {
                    "http_header": True,
                    "robots_agents": False,
                    "wildcard_disallow": False,
                    "policy_token": False,
                    "content_usage": False,
                    "content_signal": False,
                    "tdmrep": False,
                    "noai_meta": False,
                    "ai_txt": False,
                    "rsl": False,
                }
            },
            ctx=ctx,
        )
        assert outcome.status == Status.FAIL

    def test_tdm_reservation_and_warn_mode(self) -> None:
        signals = {
            name: name == "tdmrep"
            for name in (
                "robots_agents",
                "wildcard_disallow",
                "policy_token",
                "content_usage",
                "content_signal",
                "http_header",
                "tdmrep",
                "noai_meta",
                "ai_txt",
                "rsl",
                "terms",
            )
        }
        ctx = criterion_ctx(tdmrep={"reservation": 1, "sources": ["well_known"]})
        assert evaluate("ai_optout", {"signals": signals}, ctx=ctx).status == Status.FAIL
        assert evaluate("ai_optout", {"signals": signals, "on_optout": "warn"}, ctx=ctx).status == Status.WARN
