"""Conditions: expressions or structured YAML conditions with three-valued results.

A condition is either an expression string (see :mod:`source_discovery.rules.expr`),
a boolean constant, or a structured mapping::

    all:
      - {field: evidence.license.primary.family, op: in, value: [public_domain, permissive]}
      - not: {field: evidence.terms.prohibits_ai, op: eq, value: true}
      - any:
          - "source.kind == 'dataset'"
          - {field: source.host, op: host_in, value: [".gov.tr", ".edu.tr"]}

Structured conditions are translated to expressions, so both forms share one
evaluator and the same missing-data semantics.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from source_discovery.core.errors import ExpressionError
from source_discovery.rules.expr import UNKNOWN, Expression

__all__ = ["Condition", "compile_condition"]

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_\-]+)*$")

_BINARY_OPS = {
    "eq": "==",
    "==": "==",
    "ne": "!=",
    "!=": "!=",
    "lt": "<",
    "<": "<",
    "le": "<=",
    "<=": "<=",
    "gt": ">",
    ">": ">",
    "ge": ">=",
    ">=": ">=",
    "in": "in",
    "not_in": "not in",
}
_FUNCTION_OPS = {
    "contains": "contains({field}, {value})",
    "matches": "matches({field}, {value})",
    "startswith": "startswith({field}, {value})",
    "endswith": "endswith({field}, {value})",
    "host_in": "host_in({field}, {value})",
}


def _literal(value: Any) -> str:
    """Render a JSON-like value as an expression literal."""
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, (int, float, str)):
        return repr(value)
    if isinstance(value, (list, tuple, set)):
        return "[" + ", ".join(_literal(v) for v in value) + "]"
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{_literal(k)}: {_literal(v)}" for k, v in value.items()) + "}"
    raise ExpressionError(f"unsupported literal in condition: {value!r}")


def _field_expression(field: str) -> str:
    if not isinstance(field, str) or not _FIELD.match(field):
        raise ExpressionError(f"invalid field path {field!r}")
    root, _, rest = field.partition(".")
    if not rest:
        return root
    if all(_IDENT.match(part) for part in rest.split(".")):
        return field
    return f"get({root}, {rest!r})"


def _translate(spec: Any) -> str:
    if isinstance(spec, bool):
        return "True" if spec else "False"
    if isinstance(spec, str):
        return f"({spec})"
    if not isinstance(spec, Mapping):
        raise ExpressionError(f"invalid condition: {spec!r}")
    keys = set(spec)
    if keys == {"all"}:
        items = list(spec["all"] or [])
        return "(" + " and ".join(_translate(i) for i in items) + ")" if items else "True"
    if keys == {"any"}:
        items = list(spec["any"] or [])
        return "(" + " or ".join(_translate(i) for i in items) + ")" if items else "False"
    if keys == {"not"}:
        return f"(not {_translate(spec['not'])})"
    if "field" in spec:
        op = str(spec.get("op", "eq")).lower()
        field = _field_expression(spec["field"])
        if op == "exists":
            return f"exists({field})"
        if op == "missing":
            return f"(not exists({field}))"
        if op == "truthy":
            return f"({field})"
        if "value" not in spec:
            raise ExpressionError(f"condition on {spec['field']!r} needs a 'value'")
        value = _literal(spec["value"])
        if op in _BINARY_OPS:
            return f"({field} {_BINARY_OPS[op]} {value})"
        if op in _FUNCTION_OPS:
            return _FUNCTION_OPS[op].format(field=field, value=value)
        raise ExpressionError(f"unknown operator {op!r}")
    if keys == {"expr"}:
        return f"({spec['expr']})"
    raise ExpressionError(f"invalid condition keys: {sorted(keys)}")


class Condition:
    """A compiled condition that evaluates to ``True``, ``False`` or ``UNKNOWN``."""

    def __init__(self, spec: Any, *, allowed_names: Iterable[str] | None = None) -> None:
        self.spec = spec
        self.source = _translate(spec)
        self.expression = Expression(self.source, allowed_names=allowed_names)

    def __repr__(self) -> str:
        return f"Condition({self.source!r})"

    def evaluate(self, context: Mapping[str, Any]) -> Any:
        return self.expression.evaluate_bool(context)

    def references(self, root: str) -> set[str]:
        return self.expression.references(root)

    def holds(self, context: Mapping[str, Any], *, unknown: bool = False) -> bool:
        """Evaluate and map ``UNKNOWN`` to *unknown*."""
        result = self.evaluate(context)
        return unknown if result is UNKNOWN else bool(result)


def compile_condition(spec: Any, *, allowed_names: Iterable[str] | None = None) -> Condition:
    """Compile an expression string, a boolean or a structured condition."""
    return Condition(spec, allowed_names=allowed_names)
