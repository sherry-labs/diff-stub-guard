import ast
import builtins
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from .ast_utils import FunctionInfo, Source, overlaps, syntax, walk_body
from .models import Config, FileDiff

_PYTEST_VERIFY = {"pytest.raises", "pytest.warns", "pytest.deprecated_call", "pytest.fail"}
_UNITTEST_METHODS = {
    "assertEqual",
    "assertNotEqual",
    "assertTrue",
    "assertFalse",
    "assertIs",
    "assertIsNot",
    "assertIsNone",
    "assertIsNotNone",
    "assertIn",
    "assertNotIn",
    "assertIsInstance",
    "assertNotIsInstance",
    "assertRaises",
    "assertRaisesRegex",
    "assertWarns",
    "assertWarnsRegex",
    "assertLogs",
    "assertNoLogs",
    "assertAlmostEqual",
    "assertNotAlmostEqual",
    "assertGreater",
    "assertGreaterEqual",
    "assertLess",
    "assertLessEqual",
    "assertRegex",
    "assertNotRegex",
    "assertCountEqual",
    "assertMultiLineEqual",
    "assertSequenceEqual",
    "assertListEqual",
    "assertTupleEqual",
    "assertSetEqual",
    "assertDictEqual",
    "assertIsSubclass",
    "assertNotIsSubclass",
    "assertStartsWith",
    "assertNotStartsWith",
    "assertEndsWith",
    "assertNotEndsWith",
    "assertHasAttr",
    "assertNotHasAttr",
    "fail",
    "failIf",
    "failUnless",
    "failUnlessEqual",
    "failIfEqual",
    "failUnlessAlmostEqual",
    "failIfAlmostEqual",
    "failUnlessRaises",
    "assert_",
    "assertEquals",
    "assertNotEquals",
    "assertAlmostEquals",
    "assertNotAlmostEquals",
    "assertRegexpMatches",
    "assertNotRegexpMatches",
    "assertRaisesRegexp",
}
_MOCK_METHODS = {
    "assert_called",
    "assert_called_once",
    "assert_called_with",
    "assert_called_once_with",
    "assert_any_call",
    "assert_has_calls",
    "assert_not_called",
    "assert_awaited",
    "assert_awaited_once",
    "assert_awaited_with",
    "assert_awaited_once_with",
    "assert_any_await",
    "assert_has_awaits",
    "assert_not_awaited",
}
_BROAD = {"builtins.Exception", "builtins.BaseException"}
_UNKNOWN = object()
_LITERAL_TYPES = {
    f"builtins.{kind.__name__}": kind
    for kind in (bool, int, float, complex, str, bytes, list, tuple, dict, set, object)
}


def unittest_method(source: Source, info: FunctionInfo, call: ast.Call) -> str:
    func = call.func
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "self"
        and info.owner is not None
        and source.resolve(func.value, info.scope) == f"{source.module}.{info.owner.qualname}"
        and source.class_extends(
            info.owner,
            {"unittest.TestCase", "unittest.IsolatedAsyncioTestCase", "unittest.case.TestCase"},
        )
    ):
        return func.attr
    return ""


def verification(source: Source, info: FunctionInfo, node: ast.AST, config: Config) -> bool:
    if isinstance(node, ast.Assert):
        return True
    if not isinstance(node, ast.Call):
        return False
    target = source.resolve(node.func, info.scope)
    return (
        target in _PYTEST_VERIFY
        or unittest_method(source, info, node) in _UNITTEST_METHODS
        or (isinstance(node.func, ast.Attribute) and node.func.attr in _MOCK_METHODS)
        or target in config.assert_helpers
        or (isinstance(node.func, ast.Name) and node.func.id in config.assert_helpers)
    )


def verifications(source: Source, info: FunctionInfo, config: Config) -> list[ast.AST]:
    evidence = []
    for node in walk_body(info.node.body):
        if verification(source, info, node, config):
            evidence.append(node)
        elif isinstance(node, ast.Call):
            target = source.resolve(node.func, info.scope)
            helper = (
                source.functions.get(target.removeprefix(source.module + ".")) if target else None
            )
            if (
                helper is not None
                and helper is not info
                and any(
                    verification(source, helper, child, config)
                    for child in walk_body(helper.node.body)
                )
            ):
                evidence.append(node)
    return evidence


def _root(node: ast.expr) -> ast.expr:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node


def delegates(
    source: Source, info: FunctionInfo, *, include_nested_calls: bool = False
) -> set[str]:
    calls = set()
    for node in walk_body(info.node.body):
        if not isinstance(node, ast.Call):
            continue
        target = source.resolve(node.func, info.scope)
        root = _root(node.func)
        if isinstance(root, ast.Name) and root.id in info.scope.fixtures:
            calls.add(syntax(node.func))
            continue
        parent = source.parents[node]
        if isinstance(parent, ast.Await):
            parent = source.parents[parent]
        if not include_nested_calls and not isinstance(
            parent, (ast.Expr, ast.Return, ast.Assign, ast.AnnAssign, ast.withitem)
        ):
            continue
        if target and target.startswith(("builtins.", source.module + ".")):
            continue
        calls.add(target or syntax(node.func))
    return calls


def _constant(node: ast.expr) -> object:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.UnaryOp)):
        try:
            return ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError):
            pass
    return _UNKNOWN


def _fold(node: ast.expr) -> object:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = _fold(node.operand)
        return _UNKNOWN if value is _UNKNOWN else not value
    if isinstance(node, ast.BoolOp):
        values = [_fold(value) for value in node.values]
        if _UNKNOWN not in values:
            stop = not isinstance(node.op, ast.And)
            return next((value for value in values if bool(value) is stop), values[-1])
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
    ):
        left, right = _constant(node.left), _constant(node.comparators[0])
        if left is not _UNKNOWN and right is not _UNKNOWN:
            return (left == right) == isinstance(node.ops[0], ast.Eq)
    return _constant(node)


def tautology(source: Source, info: FunctionInfo | None, node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        value = _fold(node.test)
        return value is not _UNKNOWN and bool(value)
    if info is None or not isinstance(node, ast.Call) or not node.args:
        return False
    method = unittest_method(source, info, node)
    if method not in {"assertTrue", "assertFalse", "assertIsNotNone", "assertEqual"}:
        return False
    value = _fold(node.args[0])
    if value is _UNKNOWN:
        return False
    if method == "assertTrue":
        return bool(value)
    if method == "assertFalse":
        return not value
    if method == "assertIsNotNone":
        return value is not None
    if method == "assertEqual" and len(node.args) >= 2:
        other = _constant(node.args[1])
        return other is not _UNKNOWN and value == other
    return False


@dataclass(slots=True)
class Check:
    node: ast.Assert | ast.Call
    kind: str
    target: str
    argument: ast.expr | None = None
    match: ast.expr | None = None
    capture: ast.expr | None = None
    context: ast.AST | None = None


def _position(parent: ast.AST, child: ast.AST) -> tuple[str, int]:
    for field, value in ast.iter_fields(parent):
        if child is value:
            return field, 0
        if isinstance(value, list) and child in value:
            peers = [node for node in value[: value.index(child)] if type(node) is type(child)]
            return field, sum(_branch_key(node) == _branch_key(child) for node in peers)
    return "", 0


def _branch_key(node: ast.AST) -> str:
    if isinstance(node, (ast.If, ast.While)):
        return type(node).__name__ + syntax(node.test)
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return type(node).__name__ + syntax(node.target) + syntax(node.iter)
    if isinstance(node, ast.ExceptHandler):
        return syntax(node.type)
    if isinstance(node, ast.match_case):
        return syntax(node.pattern) + syntax(node.guard)
    if isinstance(node, ast.Match):
        return syntax(node.subject)
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return "".join(syntax(item.context_expr) for item in node.items)
    return type(node).__name__


def _branch(
    source: Source, function: FunctionInfo, node: ast.AST
) -> tuple[tuple[str, int, str, int], ...]:
    parts = []
    while (parent := source.parents.get(node)) is not None and parent is not function.node:
        if isinstance(
            parent,
            (
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.Try,
                ast.TryStar,
                ast.ExceptHandler,
                ast.Match,
                ast.match_case,
                ast.With,
                ast.AsyncWith,
            ),
        ):
            field, ordinal = _position(parent, node)
            if field in {"body", "orelse", "handlers", "finalbody", "cases"}:
                container = source.parents[parent]
                _, occurrence = _position(container, parent)
                parts.append(
                    (
                        _branch_key(parent),
                        occurrence,
                        field,
                        ordinal if field in {"handlers", "cases"} else 0,
                    )
                )
        node = parent
    return tuple(reversed(parts))


def _key(source: Source, info: FunctionInfo, node: ast.expr) -> str:
    # Resolve simple imported references, while keeping arbitrary expressions structural.
    if isinstance(node, (ast.Name, ast.Attribute)) and (target := source.resolve(node, info.scope)):
        return target
    return syntax(node)


def _builtin_call(
    source: Source, info: FunctionInfo, node: ast.expr, name: str, count: int
) -> ast.Call | None:
    if (
        isinstance(node, ast.Call)
        and len(node.args) == count
        and not node.keywords
        and source.resolve(node.func, info.scope) == f"builtins.{name}"
        and not any(isinstance(arg, ast.Starred) for arg in node.args)
    ):
        return node
    return None


def _predicate(
    source: Source, info: FunctionInfo, node: ast.Assert | ast.Call, expr: ast.expr
) -> Check | None:
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1:
        op, right = expr.ops[0], expr.comparators[0]
        left = expr.left
        if isinstance(op, ast.Eq):
            if _constant(left) is not _UNKNOWN and _constant(right) is _UNKNOWN:
                left, right = right, left
            return Check(node, "exact", _key(source, info, left), right)
        if isinstance(op, ast.IsNot) and isinstance(right, ast.Constant) and right.value is None:
            return Check(node, "not-none", _key(source, info, left))
        if isinstance(op, ast.In):
            return Check(node, "contains", _key(source, info, right), left)
        if (
            isinstance(right, ast.Constant)
            and type(right.value) is int
            and (
                (isinstance(op, ast.Gt) and right.value == 0)
                or (isinstance(op, ast.GtE) and right.value == 1)
            )
            and (length := _builtin_call(source, info, left, "len", 1))
        ):
            return Check(node, "nonempty", _key(source, info, length.args[0]))
    if boolean := _builtin_call(source, info, expr, "bool", 1):
        return Check(node, "truthy", _key(source, info, boolean.args[0]))
    if instance := _builtin_call(source, info, expr, "isinstance", 2):
        return Check(node, "instance", _key(source, info, instance.args[0]), instance.args[1])
    if not isinstance(expr, (ast.BoolOp, ast.Compare, ast.UnaryOp, ast.Constant, ast.Lambda)):
        return Check(node, "truthy", _key(source, info, expr))
    return None


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((keyword.value for keyword in call.keywords if keyword.arg == name), None)


def _exception(source: Source, info: FunctionInfo, node: ast.Call, method: str) -> Check | None:
    pytest = source.resolve(node.func, info.scope) == "pytest.raises"
    if not pytest and method not in {"assertRaises", "assertRaisesRegex", "assertRaisesRegexp"}:
        return None
    regex = method in {"assertRaisesRegex", "assertRaisesRegexp"}
    offset = 2 if regex else 1
    if not node.args or (regex and len(node.args) < 2) or any(k.arg is None for k in node.keywords):
        return None
    match = node.args[1] if regex else _keyword(node, "match")
    handler = source.parents[node]
    if isinstance(handler, ast.withitem) and handler.context_expr is node:
        context = source.parents[handler]
        if isinstance(context, (ast.With, ast.AsyncWith)):
            subject = "with:" + "|".join(
                syntax(stmt) for stmt in context.body if not isinstance(stmt, ast.Assert)
            )
            return Check(
                node, "raises", subject, node.args[0], match, handler.optional_vars, context
            )
    if len(node.args) <= offset:
        return None
    subject_keywords = [item for item in node.keywords if item.arg != "match" or not pytest]
    if pytest and _keyword(node, "match") is not None:
        # In functional form pytest passes match through to the callable.
        return None
    subject = "call:" + syntax(
        ast.Call(func=node.args[offset], args=node.args[offset + 1 :], keywords=subject_keywords)
    )
    return Check(node, "raises", subject, node.args[0], match)


def _check(source: Source, info: FunctionInfo, node: ast.AST) -> Check | None:
    if isinstance(node, ast.Assert):
        return _predicate(source, info, node, node.test)
    if not isinstance(node, ast.Call):
        return None
    method = unittest_method(source, info, node)
    if exception := _exception(source, info, node, method):
        return exception
    if isinstance(node.func, ast.Attribute) and node.func.attr in _MOCK_METHODS:
        return Check(node, node.func.attr, _key(source, info, node.func.value))
    if not node.args or any(isinstance(arg, ast.Starred) for arg in node.args):
        return None
    target = _key(source, info, node.args[0])
    if method == "assertIsNotNone":
        return Check(node, "not-none", target)
    if method == "assertTrue":
        return _predicate(source, info, node, node.args[0])
    if len(node.args) >= 2:
        if method in {"assertEqual", "assertEquals", "assertIsInstance"}:
            return Check(
                node, "instance" if method == "assertIsInstance" else "exact", target, node.args[1]
            )
        if method == "assertIn":
            return Check(node, "contains", _key(source, info, node.args[1]), node.args[0])
    return None


def _instance_types(source: Source, info: FunctionInfo, node: ast.expr) -> tuple[type, ...]:
    if isinstance(node, ast.Tuple):
        groups = [_instance_types(source, info, item) for item in node.elts]
        return tuple(kind for group in groups for kind in group) if all(groups) else ()
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = (
            _instance_types(source, info, node.left),
            _instance_types(source, info, node.right),
        )
        return left + right if left and right else ()
    kind = _LITERAL_TYPES.get(source.resolve(node, info.scope) or "")
    return (kind,) if kind else ()


def _implies(source: Source, info: FunctionInfo, old: Check, new: Check) -> bool:
    if old.argument is None:
        return False
    expectation = _constant(old.argument)
    if expectation is _UNKNOWN:
        return False
    if new.kind == "not-none":
        return expectation is not None
    if new.kind == "truthy":
        return bool(expectation)
    if new.kind == "nonempty":
        return isinstance(expectation, (str, bytes, list, tuple, dict, set)) and bool(expectation)
    if new.kind == "instance" and new.argument is not None:
        return isinstance(expectation, _instance_types(source, info, new.argument))
    if (
        new.kind == "contains"
        and new.argument is not None
        and isinstance(expectation, (str, bytes, list, tuple, dict, set))
    ):
        item = _constant(new.argument)
        if item is not _UNKNOWN:
            if isinstance(expectation, str):
                return isinstance(item, str) and item in expectation
            if isinstance(expectation, bytes):
                return (
                    isinstance(item, (bytes, int))
                    and (not isinstance(item, int) or 0 <= item <= 255)
                    and item in expectation
                )
            try:
                return item in expectation
            except TypeError:
                return False
    return False


def _has_message_check(source: Source, info: FunctionInfo, old: Check, new: Check) -> bool:
    if not isinstance(new.capture, ast.Name) or old.match is None or new.context is None:
        return False
    capture = new.capture.id
    match = old.match
    match_shape = syntax(match)
    branch = _branch(source, info, new.context)
    end = getattr(new.context, "end_lineno", new.node.lineno) or new.node.lineno

    def message(expr: ast.expr) -> bool:
        call = _builtin_call(source, info, expr, "str", 1)
        value = call.args[0] if call else None
        return (
            isinstance(value, ast.Attribute)
            and value.attr in {"value", "exception"}
            and isinstance(value.value, ast.Name)
            and value.value.id == capture
        )

    def literal_matches(expr: ast.expr) -> bool:
        pattern, value = _constant(match), _constant(expr)
        if not isinstance(pattern, str) or not isinstance(value, str):
            return False
        return pattern == re.escape(value) or (
            pattern == value and all(char not in pattern for char in ".^$*+?{}[]\\|()")
        )

    for node in walk_body(info.node.body):
        if getattr(node, "lineno", 0) <= end or _branch(source, info, node) != branch:
            continue
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "match"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == capture
            and len(node.args) == 1
            and syntax(node.args[0]) == match_shape
        ):
            return True
        if isinstance(node, ast.Call) and len(node.args) >= 2:
            first, second = node.args[:2]
            method = unittest_method(source, info, node)
            if (
                method in {"assertRegex", "assertRegexpMatches"}
                and message(first)
                and syntax(second) == match_shape
            ):
                return True
            if method == "assertIn" and message(second) and literal_matches(first):
                return True
            if method == "assertEqual" and (
                (message(first) and literal_matches(second))
                or (message(second) and literal_matches(first))
            ):
                return True
        predicate = node.test if isinstance(node, ast.Assert) else None
        if isinstance(predicate, ast.Compare) and len(predicate.ops) == 1:
            op, left, right = predicate.ops[0], predicate.left, predicate.comparators[0]
            if isinstance(op, (ast.Eq, ast.In)) and message(right) and literal_matches(left):
                return True
            if isinstance(op, ast.Eq) and message(left) and literal_matches(right):
                return True
        if (
            isinstance(predicate, ast.Call)
            and len(predicate.args) == 2
            and source.resolve(predicate.func, info.scope) == "re.search"
            and syntax(predicate.args[0]) == match_shape
            and message(predicate.args[1])
        ):
            return True
    return False


def _weaker_exception(
    before: Source,
    old_info: FunctionInfo,
    after: Source,
    info: FunctionInfo,
    old: Check,
    new: Check,
) -> bool:
    if new.kind != "raises" or old.argument is None or new.argument is None:
        return False
    old_type = before.resolve(old.argument, old_info.scope)
    new_type = after.resolve(new.argument, info.scope)
    if old_type and old_type not in _BROAD and new_type in _BROAD:
        if old_type.startswith("builtins."):
            kind = getattr(builtins, old_type.removeprefix("builtins."), None)
            if not isinstance(kind, type) or not issubclass(kind, BaseException):
                return False
            if new_type == "builtins.Exception" and not issubclass(kind, Exception):
                return False
        return True
    same = (
        old_type == new_type
        if old_type and new_type
        else syntax(old.argument) == syntax(new.argument)
    )
    return (
        same
        and old.match is not None
        and new.match is None
        and not _has_message_check(after, info, old, new)
    )


def _weaker_mock(old: Check, new: Check) -> bool:
    if old.kind not in {"assert_called_once_with", "assert_called_with"}:
        return False
    if not isinstance(old.node, ast.Call) or not isinstance(new.node, ast.Call):
        return False
    if new.kind in {"assert_called_once", "assert_called"}:
        return not (new.node.args or new.node.keywords) and (
            new.kind == "assert_called" or old.kind == "assert_called_once_with"
        )
    return new.kind == "assert_any_call" and (
        list(map(syntax, old.node.args)),
        sorted(map(syntax, old.node.keywords)),
    ) == (list(map(syntax, new.node.args)), sorted(map(syntax, new.node.keywords)))


def weakened_checks(
    before: Source, old_info: FunctionInfo, after: Source, info: FunctionInfo, diff: FileDiff
) -> Iterator[tuple[Check, Check]]:
    old_checks = defaultdict(list)
    new_checks = defaultdict(list)
    for source, function, groups in ((before, old_info, old_checks), (after, info, new_checks)):
        for node in walk_body(function.node.body):
            if check := _check(source, function, node):
                groups[_branch(source, function, node), check.target].append(check)

    for key, checks in new_checks.items():
        old_group = old_checks.get(key, ())
        has_exact = any(check.kind == "exact" for check in checks)
        for new in checks:
            if not overlaps(new.node, diff.added_lines):
                continue
            for old in old_group:
                if not overlaps(old.node, diff.deleted_lines):
                    continue
                if old.kind == "exact":
                    weaker = not has_exact and _implies(after, info, old, new)
                elif any(syntax(item.node) == syntax(old.node) for item in checks):
                    weaker = False
                elif old.kind == "raises":
                    weaker = _weaker_exception(before, old_info, after, info, old, new)
                else:
                    weaker = _weaker_mock(old, new)
                if weaker:
                    yield old, new
                    break
