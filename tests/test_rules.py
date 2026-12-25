from __future__ import annotations

import pytest

from source_discovery.core.errors import ExpressionError
from source_discovery.rules import MISSING, UNKNOWN, Expression, compile_condition, is_unknown

CONTEXT = {
    "source": {"host": "www.mevzuat.gov.tr", "tld": "tr", "kind": "website", "path": "/mevzuat"},
    "evidence": {"license": {"ids": ["CC-BY-4.0"], "found": True, "primary": {"family": "permissive"}}},
    "criteria": {"language": {"status": "pass", "score": 0.9}},
    "labels": {"sector": "kamu"},
    "vars": {"languages": ["tr"]},
}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("source.tld == 'tr'", True),
        ("host_in(source.host, ['gov.tr'])", True),
        ("evidence.license.primary.family in ['permissive', 'public_domain']", True),
        ("contains(evidence.license.ids, 'CC-BY-4.0')", True),
        ("criteria.language.score > 0.8 and labels.sector == 'kamu'", True),
        ("matches(source.path, '^/mevz')", True),
        ("len(vars.languages) == 1", True),
        ("[x * 2 for x in [1, 2, 3] if x > 1]", [4, 6]),
        ("default(evidence.missing.value, 5)", 5),
        ("coalesce(evidence.nothing, criteria.language.status)", "pass"),
        ("get(evidence, 'license.primary.family')", "permissive"),
        ("round(clamp(1.7), 1)", 1.0),
        ("'gov' in source.host", True),
        ("source.host.endswith('.gov.tr')", True),
    ],
)
def test_expressions(expression: str, expected: object) -> None:
    assert Expression(expression).evaluate(CONTEXT) == expected


def test_kleene_logic() -> None:
    assert is_unknown(Expression("evidence.missing.x > 3").evaluate_bool(CONTEXT))
    assert Expression("evidence.missing.x > 3 or True").evaluate_bool(CONTEXT) is True
    assert Expression("evidence.missing.x > 3 and False").evaluate_bool(CONTEXT) is False
    assert Expression("not evidence.missing.x").evaluate_bool(CONTEXT) is UNKNOWN


def test_unknown_has_no_truth_value() -> None:
    with pytest.raises(ExpressionError):
        bool(UNKNOWN)


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os')",
        "source.__class__",
        "().__class__.__bases__",
        "open('/etc/passwd')",
        "lambda: 1",
        "[x for x in range(10)]",
        "eval('1')",
        "{**source}",
        "'a' * 10**9",
        "x := 1",
        "source._private",
    ],
)
def test_unsafe_expressions_are_rejected(expression: str) -> None:
    with pytest.raises(ExpressionError):
        Expression(expression).evaluate(CONTEXT)


@pytest.mark.parametrize(
    "expression", ["'a' * 1000000000", "[1] * 1000000000", "(1,) * 1000000000", "1000000000 * vars.pair"]
)
def test_repetition_gives_no_value(expression: str) -> None:
    # Only strings and lists were refused: a tuple repeated a billion times took 8 GB.
    assert Expression(expression).evaluate({"vars": {"pair": (1, 2)}}) is MISSING
    assert Expression("vars.n * 2.5").evaluate({"vars": {"n": 4}}) == 10


def test_iteration_limit() -> None:
    with pytest.raises(ExpressionError):
        Expression("[[a for a in vars.big] for b in vars.big]").evaluate({"vars": {"big": list(range(200))}})


def test_allowed_names() -> None:
    with pytest.raises(ExpressionError):
        Expression("secret == 1", allowed_names={"source"})


def test_references() -> None:
    expression = Expression("evidence.license.found and criteria['language'].passed or get(evidence, 'terms.x')")
    assert expression.references("evidence") == {"license", "terms"}
    assert expression.references("criteria") == {"language"}


def test_structured_conditions() -> None:
    condition = compile_condition(
        {
            "all": [
                {"field": "source.tld", "op": "eq", "value": "tr"},
                {"any": [{"field": "labels.sector", "op": "in", "value": ["kamu", "akademik"]}, {"expr": "False"}]},
                {"not": {"field": "evidence.license.ids", "op": "contains", "value": "LicenseRef-All-Rights-Reserved"}},
                {"field": "evidence.missing", "op": "missing"},
            ]
        }
    )
    assert condition.holds(CONTEXT)
    assert compile_condition(True).holds({})
    assert compile_condition({"field": "evidence.x.y", "op": "gt", "value": 1}).holds(CONTEXT, unknown=True)
    assert not compile_condition({"field": "evidence.x.y", "op": "gt", "value": 1}).holds(CONTEXT)


def test_invalid_condition() -> None:
    with pytest.raises(ExpressionError):
        compile_condition({"field": "a", "op": "frobnicate", "value": 1})
