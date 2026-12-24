from __future__ import annotations

import pytest

from source_discovery.core.errors import ConfigError, PluginError
from source_discovery.core.plugin import PluginKind
from source_discovery.prioritization.base import PriorityInput
from tests.helpers import KB, label, plugin, result, source


def score(
    params: dict[str, object],
    results: dict[str, object],
    labels: dict[str, object] | None = None,
    uri: str = "https://example.org/",
):  # type: ignore[no-untyped-def]
    prioritizer = plugin(PluginKind.PRIORITIZER, "weighted", params)
    item = PriorityInput(source=source(uri), results=results, labels=labels or {}, knowledge=KB)  # type: ignore[arg-type]
    return prioritizer.score(item)  # type: ignore[attr-defined]


def test_weighted_average() -> None:
    outcome = score(
        {"weights": {"a": 3, "b": 1}, "confidence_policy": "ignore"},
        {"a": result("a", "pass", 1.0), "b": result("b", "fail", 0.0)},
    )
    assert outcome.score == pytest.approx(75.0)
    assert outcome.tier == "B"
    assert not outcome.excluded


def test_status_scores_used_without_numeric_score() -> None:
    outcome = score({"confidence_policy": "ignore"}, {"a": result("a", "warn")})
    assert outcome.score == pytest.approx(50.0)


def test_confidence_shrinks_towards_neutral() -> None:
    outcome = score({}, {"a": result("a", "pass", 1.0, confidence=0.5)})
    assert outcome.score == pytest.approx(75.0)


def test_unknown_policies() -> None:
    results = {"a": result("a", "pass", 1.0), "b": result("b", "unknown")}
    assert score({"confidence_policy": "ignore"}, results).score == pytest.approx(75.0)
    assert score({"confidence_policy": "ignore", "unknown_policy": "zero"}, results).score == pytest.approx(50.0)
    assert score({"confidence_policy": "ignore", "unknown_policy": "ignore"}, results).score == pytest.approx(100.0)


def test_zero_weight_and_skipped_do_not_count() -> None:
    results = {"a": result("a", "pass", 1.0), "b": result("b", "fail", 0.0), "c": result("c", "skipped")}
    assert score({"weights": {"b": 0}, "confidence_policy": "ignore"}, results).score == pytest.approx(100.0)


def test_gates() -> None:
    results = {"license": result("license", "fail", 0.0), "quality": result("quality", "pass", 1.0)}
    outcome = score({"gates": ["license"]}, results)
    assert outcome.excluded
    assert outcome.tier is None
    assert any("gate license" in r for r in outcome.reasons)


def test_gate_unknown_policies() -> None:
    results = {"license": result("license", "unknown"), "quality": result("quality", "pass", 1.0)}
    params = {"gates": ["license"], "confidence_policy": "ignore"}
    assert not score(params, results).excluded
    assert score({**params, "gate_unknown": "exclude"}, results).excluded
    penalized = score({**params, "gate_unknown": "penalize", "gate_unknown_penalty": 0.5}, results)
    assert penalized.score == pytest.approx(37.5)


def test_adjustments_use_labels_and_results() -> None:
    params = {
        "confidence_policy": "ignore",
        "adjustments": [
            {"when": "labels.sector == 'kamu' and criteria.a.status == 'pass'", "multiply": 1.1, "reason": "public"},
            {"when": "source.tld == 'xyz'", "exclude": True, "reason": "blocked tld"},
            {"when": "source.tld == 'org'", "add": -10},
        ],
    }
    results = {"a": result("a", "pass", 0.5)}
    boosted = score(params, results, {"sector": label("sector", "kamu")}, uri="https://a.gov.tr/")
    assert boosted.score == pytest.approx(55.0)
    assert boosted.adjustments == ["×1.1 public"]
    assert score(params, results, uri="https://a.xyz/").excluded
    assert score(params, results, uri="https://a.org/").score == pytest.approx(40.0)


def test_score_is_clamped() -> None:
    params = {"confidence_policy": "ignore", "adjustments": [{"when": "True", "add": 500}]}
    assert score(params, {"a": result("a", "pass", 1.0)}).score == 100.0


def test_tiers() -> None:
    params = {"confidence_policy": "ignore", "tiers": {"gold": 90, "rest": 0}}
    assert score(params, {"a": result("a", "pass", 0.95)}).tier == "gold"
    assert score(params, {"a": result("a", "pass", 0.5)}).tier == "rest"


def test_no_scorable_criteria() -> None:
    outcome = score({"unknown_policy": "ignore"}, {"a": result("a", "unknown")})
    assert outcome.score == 0.0
    assert "no criterion could be scored" in outcome.reasons


def test_adjustments_cannot_read_raw_evidence() -> None:
    with pytest.raises((ConfigError, PluginError), match="evidence"):
        plugin(PluginKind.PRIORITIZER, "weighted", {"adjustments": [{"when": "evidence.page.ok", "add": 1}]})


def test_invalid_adjustment_expression() -> None:
    with pytest.raises((ConfigError, PluginError)):
        plugin(PluginKind.PRIORITIZER, "weighted", {"adjustments": [{"when": "open('x')", "multiply": 2}]})


def test_ranking_puts_excluded_last() -> None:
    prioritizer = plugin(PluginKind.PRIORITIZER, "weighted", {"gates": ["g"]})
    items = [
        PriorityInput(source=source(f"https://s{i}.example/"), results=results, knowledge=KB)
        for i, results in enumerate(
            [
                {"g": result("g", "fail", 0.0), "a": result("a", "pass", 1.0)},
                {"a": result("a", "pass", 0.6)},
                {"a": result("a", "pass", 0.9)},
            ]
        )
    ]
    ranked = prioritizer.rank([prioritizer.score(i) for i in items])  # type: ignore[attr-defined]
    assert [r.rank for r in ranked] == [1, 2, None]
    assert ranked[-1].excluded
