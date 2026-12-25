"""A small, safe expression language for user-defined rules.

Expressions use Python syntax but are evaluated by walking a whitelisted AST:

* no imports, lambdas, assignments, attribute access to Python internals or calls
  to arbitrary functions;
* attribute access (``evidence.license.primary``) and subscription read keys of
  mappings, indexes of sequences;
* missing data evaluates to :data:`MISSING`; comparisons with missing data yield
  :data:`UNKNOWN`; ``and``/``or``/``not`` follow Kleene's three-valued logic;
* comprehensions are limited to one ``for`` clause and a bounded number of items.

Example::

    expr = Expression("criteria.license.status == 'pass' and evidence.language.share >= 0.6")
    expr.evaluate_bool(context)  # True, False or UNKNOWN
"""

from __future__ import annotations

import ast
import functools
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from source_discovery.core.errors import ExpressionError

__all__ = [
    "MISSING",
    "UNKNOWN",
    "Expression",
    "is_unknown",
    "to_tribool",
]

MAX_EXPRESSION_LENGTH = 4000
MAX_ITERATIONS = 10_000
MAX_REGEX_LENGTH = 500


class _Sentinel:
    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name

    def __bool__(self) -> bool:
        raise ExpressionError(f"{self._name} has no truth value; use exists() or tri-state logic")


MISSING: Any = _Sentinel("MISSING")
UNKNOWN: Any = _Sentinel("UNKNOWN")


def is_unknown(value: Any) -> bool:
    return value is MISSING or value is UNKNOWN


def to_tribool(value: Any) -> Any:
    """Coerce a value to ``True``, ``False`` or :data:`UNKNOWN`."""
    if value is MISSING or value is UNKNOWN:
        return UNKNOWN
    if value is None:
        return False
    return bool(value)


def _tri_and(values: Iterable[Any]) -> Any:
    unknown = False
    for value in values:
        tri = to_tribool(value)
        if tri is False:
            return False
        if tri is UNKNOWN:
            unknown = True
    return UNKNOWN if unknown else True


def _tri_or(values: Iterable[Any]) -> Any:
    unknown = False
    for value in values:
        tri = to_tribool(value)
        if tri is True:
            return True
        if tri is UNKNOWN:
            unknown = True
    return UNKNOWN if unknown else False


@functools.lru_cache(maxsize=256)
def _regex(pattern: str, flags: int) -> re.Pattern[str]:
    if len(pattern) > MAX_REGEX_LENGTH:
        raise ExpressionError("regular expression too long")
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ExpressionError(f"invalid regular expression {pattern!r}: {exc}") from exc


def _lift(func: Callable[..., Any]) -> Callable[..., Any]:
    """Return MISSING when any positional argument is unknown."""

    @functools.wraps(func)
    def wrapper(*args: Any) -> Any:
        if any(is_unknown(a) for a in args):
            return MISSING
        try:
            return func(*args)
        except (TypeError, ValueError, ZeroDivisionError, OverflowError, AttributeError):
            return MISSING

    return wrapper


def _as_iter(value: Any) -> list[Any] | None:
    if is_unknown(value) or value is None:
        return None
    if isinstance(value, Mapping):
        return list(value.values())
    if isinstance(value, (str, bytes)):
        return [value]
    if isinstance(value, Iterable):
        return list(value)
    return [value]


def _fn_any(values: Any) -> Any:
    items = _as_iter(values)
    return UNKNOWN if items is None else _tri_or(items)


def _fn_all(values: Any) -> Any:
    items = _as_iter(values)
    return UNKNOWN if items is None else _tri_and(items)


def _numeric(values: Any) -> list[float] | None:
    items = _as_iter(values)
    if items is None:
        return None
    return [v for v in items if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _fn_min(*args: Any) -> Any:
    numbers = _numeric(args[0] if len(args) == 1 else list(args))
    return MISSING if not numbers else min(numbers)


def _fn_max(*args: Any) -> Any:
    numbers = _numeric(args[0] if len(args) == 1 else list(args))
    return MISSING if not numbers else max(numbers)


def _fn_sum(values: Any) -> Any:
    numbers = _numeric(values)
    return MISSING if numbers is None else sum(numbers)


def _fn_len(value: Any) -> Any:
    if is_unknown(value) or value is None:
        return MISSING
    try:
        return len(value)
    except TypeError:
        return MISSING


def _fn_count(values: Any, item: Any = MISSING) -> Any:
    items = _as_iter(values)
    if items is None:
        return MISSING
    if item is MISSING:
        return sum(1 for v in items if to_tribool(v) is True)
    return sum(1 for v in items if v == item)


def _fn_exists(value: Any) -> bool:
    return not is_unknown(value) and value is not None


def _fn_default(value: Any, fallback: Any) -> Any:
    return fallback if is_unknown(value) or value is None else value


def _fn_coalesce(*values: Any) -> Any:
    for value in values:
        if not is_unknown(value) and value is not None:
            return value
    return MISSING


def _fn_get(obj: Any, path: Any, fallback: Any = MISSING) -> Any:
    if is_unknown(obj) or not isinstance(path, str):
        return fallback
    current = obj
    for part in path.split("."):
        current = _lookup(current, part)
        if current is MISSING:
            return fallback
    return current


def _fn_matches(value: Any, pattern: Any, ignore_case: Any = True) -> Any:
    if is_unknown(value) or is_unknown(pattern):
        return UNKNOWN
    if value is None:
        return False
    flags = re.IGNORECASE if ignore_case is True else 0
    return _regex(str(pattern), flags).search(str(value)) is not None


def _fn_contains(container: Any, item: Any) -> Any:
    if is_unknown(container) or is_unknown(item):
        return UNKNOWN
    if container is None:
        return False
    try:
        return item in container
    except TypeError:
        return UNKNOWN


def _fn_startswith(value: Any, prefix: Any) -> Any:
    if is_unknown(value) or is_unknown(prefix):
        return UNKNOWN
    prefixes = tuple(prefix) if isinstance(prefix, (list, tuple)) else (prefix,)
    return str(value).startswith(tuple(str(p) for p in prefixes))


def _fn_endswith(value: Any, suffix: Any) -> Any:
    if is_unknown(value) or is_unknown(suffix):
        return UNKNOWN
    suffixes = tuple(suffix) if isinstance(suffix, (list, tuple)) else (suffix,)
    return str(value).endswith(tuple(str(s) for s in suffixes))


def _fn_host_in(host: Any, suffixes: Any) -> Any:
    from source_discovery.core.urls import host_matches

    if is_unknown(host) or is_unknown(suffixes):
        return UNKNOWN
    items = suffixes if isinstance(suffixes, (list, tuple, set)) else [suffixes]
    return any(host_matches(str(host), str(s)) for s in items)


def _fn_clamp(value: Any, low: Any = 0.0, high: Any = 1.0) -> Any:
    if any(is_unknown(v) for v in (value, low, high)):
        return MISSING
    return max(low, min(high, value))


def _fn_unique(values: Any) -> Any:
    items = _as_iter(values)
    if items is None:
        return MISSING
    result: list[Any] = []
    for item in items:
        if item not in result:
            result.append(item)
    return result


def _fn_keys(value: Any) -> Any:
    return list(value.keys()) if isinstance(value, Mapping) else MISSING


def _fn_values(value: Any) -> Any:
    return list(value.values()) if isinstance(value, Mapping) else MISSING


FUNCTIONS: dict[str, Callable[..., Any]] = {
    "any": _fn_any,
    "all": _fn_all,
    "min": _fn_min,
    "max": _fn_max,
    "sum": _fn_sum,
    "len": _fn_len,
    "count": _fn_count,
    "exists": _fn_exists,
    "default": _fn_default,
    "coalesce": _fn_coalesce,
    "get": _fn_get,
    "matches": _fn_matches,
    "contains": _fn_contains,
    "startswith": _fn_startswith,
    "endswith": _fn_endswith,
    "host_in": _fn_host_in,
    "clamp": _fn_clamp,
    "unique": _fn_unique,
    "keys": _fn_keys,
    "values": _fn_values,
    "lower": _lift(lambda s: str(s).lower()),
    "upper": _lift(lambda s: str(s).upper()),
    "strip": _lift(lambda s: str(s).strip()),
    "str": _lift(str),
    "int": _lift(int),
    "float": _lift(float),
    "abs": _lift(abs),
    "round": _lift(lambda x, n=0: round(x, n)),
    "log10": _lift(lambda x: math.log10(x) if x > 0 else 0.0),
    "log": _lift(lambda x: math.log(x) if x > 0 else 0.0),
    "sqrt": _lift(lambda x: math.sqrt(x) if x >= 0 else 0.0),
}

_STR_METHODS = {
    "lower",
    "upper",
    "strip",
    "lstrip",
    "rstrip",
    "startswith",
    "endswith",
    "split",
    "replace",
    "count",
    "find",
    "casefold",
    "title",
}
_LIST_METHODS = {"count", "index"}
_DICT_METHODS = {"get", "keys", "values", "items"}

_CONSTANTS = {"true": True, "false": False, "null": None, "none": None}

_ALLOWED_NODES = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.UAdd,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Is,
    ast.IsNot,
    ast.IfExp,
    ast.Call,
    ast.Attribute,
    ast.Subscript,
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.Dict,
    ast.ListComp,
    ast.GeneratorExp,
    ast.SetComp,
    ast.comprehension,
    ast.Slice,
    ast.keyword,
    ast.Store,
)


def _lookup(container: Any, key: Any) -> Any:
    if is_unknown(container) or container is None:
        return MISSING
    if isinstance(container, Mapping):
        if key in container:
            return container[key]
        return MISSING
    if isinstance(container, Sequence) and not isinstance(container, (str, bytes)):
        if isinstance(key, int) and not isinstance(key, bool):
            try:
                return container[key]
            except IndexError:
                return MISSING
        return MISSING
    if isinstance(container, str) and isinstance(key, int):
        try:
            return container[key]
        except IndexError:
            return MISSING
    return MISSING


class _Validator(ast.NodeVisitor):
    def __init__(self, allowed_names: frozenset[str] | None) -> None:
        self.allowed_names = allowed_names
        self.bound: list[set[str]] = []

    def generic_visit(self, node: ast.AST) -> None:
        if not isinstance(node, _ALLOWED_NODES):
            raise ExpressionError(f"construct not allowed in rules: {type(node).__name__}")
        super().generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_"):
            raise ExpressionError(f"access to private attribute {node.attr!r} is not allowed")
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        if any(key is None for key in node.keys):
            raise ExpressionError("dictionary unpacking is not allowed")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        name = node.id
        if name.startswith("_"):
            raise ExpressionError(f"name {name!r} is not allowed")
        if isinstance(node.ctx, ast.Store):
            return
        if any(name in scope for scope in self.bound):
            return
        if name in _CONSTANTS or name in FUNCTIONS:
            return
        if self.allowed_names is not None and name not in self.allowed_names:
            allowed = ", ".join(sorted(self.allowed_names))
            raise ExpressionError(f"unknown name {name!r} (available: {allowed})")

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name):
            if func.id not in FUNCTIONS:
                raise ExpressionError(f"unknown function {func.id!r}")
        elif isinstance(func, ast.Attribute):
            if func.attr not in _STR_METHODS | _LIST_METHODS | _DICT_METHODS:
                raise ExpressionError(f"method {func.attr!r} is not allowed")
            self.visit(func.value)
        else:
            raise ExpressionError("only named functions and whitelisted methods can be called")
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                raise ExpressionError("argument unpacking is not allowed")
            self.visit(arg)
        for keyword in node.keywords:
            if keyword.arg is None:
                raise ExpressionError("keyword unpacking is not allowed")
            self.visit(keyword.value)

    def _visit_comprehension(self, node: ast.ListComp | ast.GeneratorExp | ast.SetComp) -> None:
        if len(node.generators) != 1:
            raise ExpressionError("comprehensions may have exactly one 'for' clause")
        generator = node.generators[0]
        if generator.is_async:
            raise ExpressionError("async comprehensions are not allowed")
        if not isinstance(generator.target, ast.Name):
            raise ExpressionError("comprehension targets must be simple names")
        self.visit(generator.iter)
        self.bound.append({generator.target.id})
        for condition in generator.ifs:
            self.visit(condition)
        self.visit(node.elt)
        self.bound.pop()

    visit_ListComp = _visit_comprehension
    visit_GeneratorExp = _visit_comprehension
    visit_SetComp = _visit_comprehension


class Expression:
    """A compiled, validated rule expression."""

    def __init__(self, source: str, *, allowed_names: Iterable[str] | None = None) -> None:
        if not isinstance(source, str):
            raise ExpressionError("expression must be a string")
        source = source.strip()
        if not source:
            raise ExpressionError("expression is empty")
        if len(source) > MAX_EXPRESSION_LENGTH:
            raise ExpressionError("expression is too long")
        try:
            tree = ast.parse(source, mode="eval")
        except SyntaxError as exc:
            raise ExpressionError(f"invalid expression {source!r}: {exc.msg}") from exc
        names = frozenset(allowed_names) if allowed_names is not None else None
        _Validator(names).visit(tree)
        self.source = source
        self._tree = tree

    def __repr__(self) -> str:
        return f"Expression({self.source!r})"

    # -- static analysis ----------------------------------------------------
    def references(self, root: str) -> set[str]:
        """Keys accessed directly below a root name (``criteria.x`` → ``{"x"}``)."""
        found: set[str] = set()
        for node in ast.walk(self._tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == root:
                    found.add(node.attr)
            elif (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Name)
                and node.value.id == root
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                found.add(node.slice.value)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "get"
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == root
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                found.add(node.args[1].value.split(".", 1)[0])
        return found

    # -- evaluation ----------------------------------------------------------
    def evaluate(self, context: Mapping[str, Any]) -> Any:
        return _Evaluator(context).visit(self._tree.body)

    def evaluate_bool(self, context: Mapping[str, Any]) -> Any:
        """Evaluate and coerce to ``True``/``False``/:data:`UNKNOWN`."""
        return to_tribool(self.evaluate(context))


class _Evaluator:
    def __init__(self, context: Mapping[str, Any]) -> None:
        self.scopes: list[Mapping[str, Any]] = [context]
        self.iterations = 0

    def visit(self, node: ast.AST) -> Any:
        method = getattr(self, f"visit_{type(node).__name__}", None)
        if method is None:  # pragma: no cover - validator prevents this
            raise ExpressionError(f"unsupported construct {type(node).__name__}")
        return method(node)

    # literals and names
    def visit_Constant(self, node: ast.Constant) -> Any:
        return node.value

    def visit_List(self, node: ast.List) -> Any:
        return [self.visit(e) for e in node.elts]

    def visit_Tuple(self, node: ast.Tuple) -> Any:
        return tuple(self.visit(e) for e in node.elts)

    def visit_Set(self, node: ast.Set) -> Any:
        try:
            return {self.visit(e) for e in node.elts}
        except TypeError:
            return MISSING

    def visit_Dict(self, node: ast.Dict) -> Any:
        return {
            self.visit(k) if k is not None else None: self.visit(v) for k, v in zip(node.keys, node.values, strict=True)
        }

    def visit_Name(self, node: ast.Name) -> Any:
        for scope in reversed(self.scopes):
            if node.id in scope:
                return scope[node.id]
        if node.id in _CONSTANTS:
            return _CONSTANTS[node.id]
        return MISSING

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        return _lookup(self.visit(node.value), node.attr)

    def visit_Subscript(self, node: ast.Subscript) -> Any:
        container = self.visit(node.value)
        if isinstance(node.slice, ast.Slice):
            if is_unknown(container) or not isinstance(container, (str, list, tuple)):
                return MISSING
            lower = self.visit(node.slice.lower) if node.slice.lower else None
            upper = self.visit(node.slice.upper) if node.slice.upper else None
            step = self.visit(node.slice.step) if node.slice.step else None
            if any(is_unknown(v) for v in (lower, upper, step)):
                return MISSING
            try:
                return container[lower:upper:step]
            except (TypeError, ValueError):
                return MISSING
        return _lookup(container, self.visit(node.slice))

    # logic
    def visit_BoolOp(self, node: ast.BoolOp) -> Any:
        unknown = False
        is_and = isinstance(node.op, ast.And)
        for value_node in node.values:
            tri = to_tribool(self.visit(value_node))
            if tri is UNKNOWN:
                unknown = True
            elif tri is (not is_and):
                return tri
        if unknown:
            return UNKNOWN
        return is_and

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        operand = self.visit(node.operand)
        if isinstance(node.op, ast.Not):
            tri = to_tribool(operand)
            return UNKNOWN if tri is UNKNOWN else not tri
        if is_unknown(operand):
            return MISSING
        try:
            return -operand if isinstance(node.op, ast.USub) else +operand
        except TypeError:
            return MISSING

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        left, right = self.visit(node.left), self.visit(node.right)
        if is_unknown(left) or is_unknown(right):
            return MISSING
        try:
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                if not (isinstance(left, (int, float)) and isinstance(right, (int, float))):
                    return MISSING  # repetition: "x" * 10**9 or (1,) * 10**9 would take gigabytes
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
            if isinstance(node.op, ast.Mod):
                if isinstance(left, str):
                    return MISSING
                return left % right
        except (TypeError, ZeroDivisionError, OverflowError, ValueError):
            return MISSING
        return MISSING  # pragma: no cover

    def visit_Compare(self, node: ast.Compare) -> Any:
        left = self.visit(node.left)
        results: list[Any] = []
        for op, comparator_node in zip(node.ops, node.comparators, strict=True):
            right = self.visit(comparator_node)
            results.append(self._compare(op, left, right))
            left = right
        return _tri_and(results)

    @staticmethod
    def _compare(op: ast.cmpop, left: Any, right: Any) -> Any:
        if isinstance(op, (ast.Is, ast.IsNot)):
            if is_unknown(left) or is_unknown(right):
                return UNKNOWN
            same = left is right if right is not None else left is None
            return same if isinstance(op, ast.Is) else not same
        if is_unknown(left) or is_unknown(right):
            return UNKNOWN
        try:
            if isinstance(op, ast.Eq):
                return left == right
            if isinstance(op, ast.NotEq):
                return left != right
            if isinstance(op, ast.Lt):
                return left < right
            if isinstance(op, ast.LtE):
                return left <= right
            if isinstance(op, ast.Gt):
                return left > right
            if isinstance(op, ast.GtE):
                return left >= right
            if isinstance(op, (ast.In, ast.NotIn)):
                if right is None:
                    contained = False
                elif isinstance(right, str):
                    contained = isinstance(left, str) and left in right
                else:
                    contained = left in right
                return contained if isinstance(op, ast.In) else not contained
        except TypeError:
            return UNKNOWN
        return UNKNOWN  # pragma: no cover

    def visit_IfExp(self, node: ast.IfExp) -> Any:
        tri = to_tribool(self.visit(node.test))
        if tri is UNKNOWN:
            return MISSING
        return self.visit(node.body) if tri else self.visit(node.orelse)

    # calls
    def visit_Call(self, node: ast.Call) -> Any:
        args = [self.visit(a) for a in node.args]
        kwargs = {k.arg: self.visit(k.value) for k in node.keywords if k.arg}
        func = node.func
        if isinstance(func, ast.Name):
            try:
                return FUNCTIONS[func.id](*args, **kwargs)
            except ExpressionError:
                raise
            except (TypeError, ValueError):
                return MISSING
        assert isinstance(func, ast.Attribute)
        target = self.visit(func.value)
        if is_unknown(target) or any(is_unknown(a) for a in args):
            return MISSING
        allowed = (
            _STR_METHODS
            if isinstance(target, str)
            else _LIST_METHODS
            if isinstance(target, (list, tuple))
            else _DICT_METHODS
            if isinstance(target, Mapping)
            else set()
        )
        if func.attr not in allowed:
            return MISSING
        try:
            result = getattr(target, func.attr)(*args, **kwargs)
        except (TypeError, ValueError, AttributeError):
            return MISSING
        if func.attr in ("keys", "values", "items"):
            return list(result)
        return result

    # comprehensions
    def _comprehension(self, node: ast.ListComp | ast.GeneratorExp | ast.SetComp) -> Any:
        generator = node.generators[0]
        iterable = _as_iter(self.visit(generator.iter))
        if iterable is None:
            return MISSING
        assert isinstance(generator.target, ast.Name)
        name = generator.target.id
        results: list[Any] = []
        for item in iterable:
            self.iterations += 1
            if self.iterations > MAX_ITERATIONS:
                raise ExpressionError("comprehension iteration limit exceeded")
            self.scopes.append({name: item})
            try:
                if all(to_tribool(self.visit(c)) is True for c in generator.ifs):
                    results.append(self.visit(node.elt))
            finally:
                self.scopes.pop()
        if isinstance(node, ast.SetComp):
            try:
                return set(results)
            except TypeError:
                return MISSING
        return results

    visit_ListComp = _comprehension
    visit_GeneratorExp = _comprehension
    visit_SetComp = _comprehension
