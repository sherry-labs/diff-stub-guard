import ast
import builtins
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from ._assertions import delegates, tautology, verifications, weakened_checks
from .ast_utils import (
    FunctionInfo,
    Scope,
    Source,
    is_production_file,
    overlaps,
    strip_docstring,
    syntax,
    walk_body,
)
from .models import Config, FileDiff, Finding, Severity

RULE_NAMES = {
    "DSG001": "test-assertions-removed",
    "DSG002": "test-assertion-weakened",
    "DSG003": "tautological-assert",
    "DSG004": "test-skipped-or-disabled",
    "DSG005": "stub-implementation",
    "DSG006": "except-broadened",
    "DSG007": "test-mocks-modified-sut",
}

_UNTEST_PREFIXES = ("_", "disabled_", "skip_")
_PROTOCOL = {"typing.Protocol", "typing_extensions.Protocol"}
_DECLARATION = {
    "abc.abstractmethod",
    "abc.abstractclassmethod",
    "abc.abstractstaticmethod",
    "abc.abstractproperty",
    "typing.overload",
    "typing_extensions.overload",
}
_BROAD_EXCEPTIONS = {"builtins.BaseException", "builtins.Exception", "<bare>"}


@dataclass(slots=True)
class AnalyzedFile:
    diff: FileDiff
    before: Source | None
    after: Source
    test: bool


def make_finding(
    file: AnalyzedFile,
    rule: str,
    line: int,
    symbol: str,
    message: str,
    *,
    severity: Severity = Severity.HIGH,
    before_line: int = 0,
    anchor_end: int | None = None,
    metadata: dict[str, str] | None = None,
) -> Finding:
    if anchor_end is not None and line not in file.diff.added_lines:
        line = min(
            (number for number in file.diff.added_lines if line <= number <= anchor_end),
            default=line,
        )
    return Finding(
        rule,
        RULE_NAMES[rule],
        severity,
        file.diff.path,
        line,
        symbol,
        message,
        file.before.snippet(before_line) if file.before else "",
        file.after.snippet(line),
        metadata or {},
    )


def _assertion_rules(file: AnalyzedFile, info: FunctionInfo, config: Config) -> Iterator[Finding]:
    before, after, diff = file.before, file.after, file.diff
    old = before.functions.get(info.qualname) if before else None
    if before and old and old.is_test:
        previous = verifications(before, old, config)
        if (
            previous
            and not verifications(after, info, config)
            and not (delegates(after, info) - delegates(before, old, include_nested_calls=True))
        ):
            yield make_finding(
                file,
                "DSG001",
                info.node.lineno,
                info.qualname,
                f"Test lost all verification statements ({len(previous)} before).",
                before_line=getattr(previous[0], "lineno", old.node.lineno),
            )
        for old_check, new_check in weakened_checks(before, old, after, info, diff):
            yield make_finding(
                file,
                "DSG002",
                new_check.node.lineno,
                info.qualname,
                "Test replaced a verification with a weaker check.",
                before_line=old_check.node.lineno,
                anchor_end=new_check.node.end_lineno,
            )


def _tautology_rule(
    file: AnalyzedFile,
    body: list[ast.stmt],
    previous: list[ast.stmt],
    symbol: str,
    info: FunctionInfo | None = None,
) -> Iterator[Finding]:
    relevant = (ast.Assert, ast.Call) if info is not None else (ast.Assert,)
    changed = []
    unchanged = []
    for node in walk_body(body):
        if not isinstance(node, (ast.Assert, ast.Call)):
            continue
        if not overlaps(node, file.diff.added_lines):
            unchanged.append(node)
        elif tautology(file.after, info, node):
            changed.append((node, syntax(node)))
    if not changed:
        return
    old_counts = Counter(syntax(node) for node in walk_body(previous) if isinstance(node, relevant))
    for node in unchanged:
        old_counts[syntax(node)] -= 1
    for node, shape in changed:
        if old_counts[shape] > 0:
            old_counts[shape] -= 1
            continue
        yield make_finding(
            file,
            "DSG003",
            node.lineno,
            symbol,
            "Assertion is statically always true.",
            anchor_end=node.end_lineno,
        )


@dataclass(slots=True)
class Mark:
    kind: str
    node: ast.expr


def _mark(source: Source, scope: Scope, expr: ast.expr) -> Mark | None:
    target = source.resolve(expr.func if isinstance(expr, ast.Call) else expr, scope)
    if target in {"pytest.mark.skip", "unittest.skip", "unittest.case.skip"}:
        return Mark("skip", expr)
    if target == "pytest.mark.xfail":
        if isinstance(expr, ast.Call):
            if expr.args or any(keyword.arg in {"condition", None} for keyword in expr.keywords):
                return None
            if any(
                keyword.arg == "run"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is False
                for keyword in expr.keywords
            ):
                return Mark("skip", expr)
        return Mark("xfail", expr)
    return None


def _marks(
    source: Source, scope: Scope, body: list[ast.stmt], info: FunctionInfo | None = None
) -> list[Mark]:
    marks: list[Mark] = []
    for stmt in body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and info is None:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if any(
                isinstance(target, ast.Name) and target.id == "pytestmark" for target in targets
            ):
                if not isinstance(stmt, ast.AugAssign):
                    marks.clear()
                values = (
                    stmt.value.elts
                    if isinstance(stmt.value, (ast.List, ast.Tuple, ast.Set))
                    else [stmt.value]
                )
                marks.extend(
                    mark
                    for value in values
                    if value is not None and (mark := _mark(source, scope, value))
                )
        if isinstance(stmt, (ast.Expr, ast.Return)):
            call = stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value
            if isinstance(call, ast.Call):
                target = source.resolve(call.func, scope)
                if target == "pytest.skip" or (
                    info is not None
                    and isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "self"
                    and call.func.attr == "skipTest"
                    and source.class_extends(
                        info.owner,
                        {
                            "unittest.TestCase",
                            "unittest.IsolatedAsyncioTestCase",
                            "unittest.case.TestCase",
                        },
                    )
                ):
                    marks.append(Mark("skip", call))
        if isinstance(stmt, (ast.Return, ast.Raise)):
            break
    return marks


def _effective(source: Source, info: FunctionInfo, module: list[Mark]) -> list[Mark]:
    marks = _marks(source, info.scope, info.node.body, info)
    marks.extend(
        mark for expr in info.node.decorator_list if (mark := _mark(source, info.enclosing, expr))
    )
    if owner := info.owner:
        marks.extend(
            mark
            for expr in owner.node.decorator_list
            if (mark := _mark(source, owner.enclosing, expr))
        )
        marks.extend(_marks(source, owner.scope, owner.node.body))
    return [*marks, *module]


def _strongest(marks: list[Mark]) -> Mark | None:
    return next((mark for mark in marks if mark.kind == "skip"), marks[0] if marks else None)


def _skip_rules(file: AnalyzedFile) -> Iterator[Finding]:
    before, after, diff = file.before, file.after, file.diff
    module = _marks(after, after.scope, after.tree.body)
    old_module = _marks(before, before.scope, before.tree.body) if before else []
    tests = [info for info in after.functions.values() if info.is_test]
    for info in tests:
        mark = _strongest(_effective(after, info, module))
        if mark is None:
            continue
        old = before.functions.get(info.qualname) if before else None
        old_mark = (
            _strongest(_effective(before, old, old_module))
            if before and old and old.is_test
            else None
        )
        if old_mark and (old_mark.kind == "skip" or old_mark.kind == mark.kind):
            continue
        is_new = old is None or not old.is_test
        if (
            is_new
            and not overlaps(mark.node, diff.added_lines)
            and info.node.lineno not in diff.added_lines
        ):
            continue
        severity = Severity.MEDIUM if is_new or mark.kind == "xfail" else Severity.HIGH
        description = (
            "unconditionally skipped or disabled"
            if mark.kind == "skip"
            else "unconditionally marked xfail"
        )
        line = (
            mark.node.lineno
            if not is_new or overlaps(mark.node, diff.added_lines)
            else info.node.lineno
        )
        yield make_finding(
            file,
            "DSG004",
            line,
            info.qualname,
            f"Test is {description}.",
            severity=severity,
            anchor_end=mark.node.end_lineno if line == mark.node.lineno else None,
        )
    if not tests and (mark := _strongest(module)) and overlaps(mark.node, diff.added_lines):
        old_mark = _strongest(old_module)
        if old_mark is None or (old_mark.kind == "xfail" and mark.kind == "skip"):
            yield make_finding(
                file,
                "DSG004",
                mark.node.lineno,
                "<module>",
                "Module adds an unconditional skip or xfail mark.",
                severity=Severity.MEDIUM,
                anchor_end=mark.node.end_lineno,
            )

    if before:
        for old in before.functions.values():
            if (
                not old.is_test
                or old.qualname in after.functions
                or old.node.lineno not in diff.deleted_lines
            ):
                continue
            prefix = old.qualname.removesuffix(old.node.name)
            renamed = [
                info
                for marker in _UNTEST_PREFIXES
                if (info := after.functions.get(prefix + marker + old.node.name)) is not None
                and info.node.lineno in diff.added_lines
                and info.qualname not in before.functions
            ]
            if len(renamed) == 1:
                info = renamed[0]
                yield make_finding(
                    file,
                    "DSG004",
                    info.node.lineno,
                    info.qualname,
                    f"Test {old.qualname} was renamed out of discovery.",
                    before_line=old.node.lineno,
                )


def _body_stub(source: Source, info: FunctionInfo) -> str:
    body = strip_docstring(info.node.body)
    if not body:
        return "docstring"
    if len(body) != 1:
        return ""
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return "pass"
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    ):
        return "ellipsis"
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        if source.resolve(exc, info.scope) == "builtins.NotImplementedError":
            return "NotImplementedError"
    if isinstance(stmt, ast.Return):
        expr = stmt.value
        if (
            expr is None
            or (isinstance(expr, ast.Constant) and expr.value in (None, True, False, 0, "", b""))
            or (isinstance(expr, (ast.List, ast.Tuple)) and not expr.elts)
            or (isinstance(expr, ast.Dict) and not expr.keys)
        ):
            return "constant return"
    return ""


def _stub_rule(
    file: AnalyzedFile, info: FunctionInfo, old: FunctionInfo | None
) -> Iterator[Finding]:
    after, before = file.after, file.before
    name = info.node.name
    if info.owner and name.startswith("__") and name.endswith("__"):
        return
    if any(
        after.resolve(expr.func if isinstance(expr, ast.Call) else expr, info.enclosing)
        in _DECLARATION
        for expr in info.node.decorator_list
    ) or after.class_extends(info.owner, _PROTOCOL):
        return
    kind = _body_stub(after, info)
    if kind in {"", "docstring"}:
        return
    if old is None:
        if not overlaps(info.node, file.diff.added_lines):
            return
        if kind != "constant return":
            yield make_finding(
                file,
                "DSG005",
                info.node.lineno,
                info.qualname,
                f"New implementation consists only of {kind}.",
                severity=Severity.MEDIUM,
            )
    elif before and not _body_stub(before, old):
        if not (
            overlaps(info.node, file.diff.added_lines)
            or overlaps(old.node, file.diff.deleted_lines)
        ):
            return
        yield make_finding(
            file,
            "DSG005",
            info.node.lineno,
            info.qualname,
            f"Existing implementation was replaced by {kind}.",
            before_line=old.node.lineno,
        )


def _try_shape(node: ast.Try) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(map(syntax, block)) for block in (node.body, node.orelse, node.finalbody))


def _try_parent(source: Source, node: ast.Try, info: FunctionInfo) -> tuple[tuple[str, str], ...]:
    chain = []
    child: ast.AST = node
    while (parent := source.parents.get(child)) is not None and parent is not info.node:
        role = next(
            (
                key
                for key, value in ast.iter_fields(parent)
                if isinstance(value, list) and child in value
            ),
            "",
        )
        guard = ""
        if isinstance(parent, (ast.If, ast.While)):
            guard = syntax(parent.test)
        elif isinstance(parent, (ast.For, ast.AsyncFor)):
            guard = syntax(parent.target) + syntax(parent.iter)
        elif isinstance(parent, ast.ExceptHandler):
            guard = syntax(parent.type)
        elif isinstance(parent, (ast.With, ast.AsyncWith)):
            guard = "".join(map(syntax, parent.items))
        elif isinstance(parent, ast.match_case):
            guard = syntax(parent.pattern) + syntax(parent.guard)
        chain.append((type(parent).__name__ + guard, role))
        child = parent
    return tuple(reversed(chain))


def _try_groups(
    source: Source, info: FunctionInfo
) -> dict[tuple[tuple[str, str], ...], list[ast.Try]]:
    groups = defaultdict(list)
    for node in walk_body(info.node.body):
        if isinstance(node, ast.Try):
            groups[_try_parent(source, node, info)].append(node)
    return groups


def _paired_tries(
    before: Source, old: FunctionInfo, after: Source, info: FunctionInfo
) -> Iterator[tuple[ast.Try, ast.Try]]:
    old_groups = _try_groups(before, old)
    for key, new in _try_groups(after, info).items():
        previous = old_groups.get(key, [])
        old_shapes = list(map(_try_shape, previous))
        new_shapes = list(map(_try_shape, new))
        if len(previous) == len(new) == 1:
            yield previous[0], new[0]
            continue
        old_counts, new_counts = Counter(old_shapes), Counter(new_shapes)
        old_unpaired = [
            i
            for i, shape in enumerate(old_shapes)
            if old_counts[shape] != 1 or new_counts[shape] != 1
        ]
        new_unpaired = []
        for index, (right, shape) in enumerate(zip(new, new_shapes, strict=True)):
            if old_counts[shape] == new_counts[shape] == 1:
                yield previous[old_shapes.index(shape)], right
            else:
                new_unpaired.append(index)
        if len(previous) == len(new) and old_unpaired == new_unpaired and len(old_unpaired) == 1:
            idx = old_unpaired[0]
            yield previous[idx], new[idx]


def _exception_type(source: Source, info: FunctionInfo, handler: ast.ExceptHandler) -> str | None:
    return "<bare>" if handler.type is None else source.resolve(handler.type, info.scope)


def _specific_exception(target: str | None, broad: str) -> bool:
    if not target or target in _BROAD_EXCEPTIONS:
        return False
    if target.startswith("builtins."):
        kind = getattr(builtins, target.removeprefix("builtins."), None)
        base = Exception if broad == "builtins.Exception" else BaseException
        return isinstance(kind, type) and issubclass(kind, base)
    return True


def _reraise_guard(
    source: Source, info: FunctionInfo, handler: ast.ExceptHandler, broad: str
) -> bool:
    first = handler.body[0]
    if not isinstance(first, ast.If) or handler.name is None:
        return False
    guard = first.test
    negative = isinstance(guard, ast.UnaryOp) and isinstance(guard.op, ast.Not)
    call = guard.operand if isinstance(guard, ast.UnaryOp) and negative else guard
    branch = first.body if negative else first.orelse
    if not (
        isinstance(call, ast.Call)
        and source.resolve(call.func, info.scope) == "builtins.isinstance"
        and len(call.args) == 2
        and isinstance(call.args[0], ast.Name)
        and call.args[0].id == handler.name
        and bool(branch)
        and isinstance(branch[0], ast.Raise)
        and branch[0].exc is None
    ):
        return False
    filter_arg = call.args[1]
    types = filter_arg.elts if isinstance(filter_arg, ast.Tuple) else [filter_arg]
    broad_types = {"builtins.BaseException", "builtins.object"}
    if broad == "builtins.Exception":
        broad_types.add(broad)
    return bool(types) and all(
        source.resolve(item, info.scope) not in broad_types for item in types
    )


def _except_rule(
    file: AnalyzedFile, before: Source, old: FunctionInfo, info: FunctionInfo
) -> Iterator[Finding]:
    after = file.after
    for old_try, new_try in _paired_tries(before, old, after, info):
        if len(old_try.handlers) != len(new_try.handlers):
            continue
        old_types = [_exception_type(before, old, handler) for handler in old_try.handlers]
        new_types = [_exception_type(after, info, handler) for handler in new_try.handlers]
        changed = []
        for idx, (left, right) in enumerate(zip(old_try.handlers, new_try.handlers, strict=True)):
            if syntax(left.type) != syntax(right.type) or old_types[idx] != new_types[idx]:
                changed.append(idx)
        if len(changed) != 1:
            continue
        idx = changed[0]
        left, right = old_try.handlers[idx], new_try.handlers[idx]
        old_type, new_type = old_types[idx], new_types[idx]
        old_body = tuple(map(syntax, left.body))
        new_body = tuple(map(syntax, right.body))
        reordered = old_body != new_body and any(
            other != idx
            and (
                old_body == tuple(map(syntax, after_handler.body))
                or new_body == tuple(map(syntax, before_handler.body))
            )
            for other, (before_handler, after_handler) in enumerate(
                zip(old_try.handlers, new_try.handlers, strict=True)
            )
        )
        if (
            new_type is None
            or new_type not in _BROAD_EXCEPTIONS
            or not _specific_exception(old_type, new_type)
            or old_type in new_types
            or new_type in old_types
            or reordered
            or _reraise_guard(after, info, right, new_type)
            or not overlaps(right.type or ast.Pass(lineno=right.lineno), file.diff.added_lines)
        ):
            continue
        yield make_finding(
            file,
            "DSG006",
            right.lineno,
            info.qualname,
            f"Exception handler now catches {'all exceptions' if new_type == '<bare>' else new_type.removeprefix('builtins.')} instead of {ast.unparse(left.type) if left.type else 'a specific exception'}.",
            before_line=left.lineno,
            anchor_end=getattr(right.type, "end_lineno", None),
        )


def local_findings(file: AnalyzedFile, config: Config) -> Iterator[Finding]:
    if file.diff.added_lines:
        before, after = file.before, file.after
        yield from _tautology_rule(
            file, after.tree.body, before.tree.body if before else [], "<module>"
        )
        for name, cls in after.classes.items():
            previous_class = before.classes.get(name) if before else None
            yield from _tautology_rule(
                file, cls.node.body, previous_class.node.body if previous_class else [], name
            )
        for name, info in after.functions.items():
            previous_function = before.functions.get(name) if before else None
            yield from _tautology_rule(
                file,
                info.node.body,
                previous_function.node.body if previous_function else [],
                name,
                info,
            )
    if file.test:
        for info in file.after.functions.values():
            if info.is_test:
                yield from _assertion_rules(file, info, config)
        yield from _skip_rules(file)
    elif is_production_file(file.diff.path):
        for info in file.after.functions.values():
            old = file.before.functions.get(info.qualname) if file.before else None
            yield from _stub_rule(file, info, old)
            if file.before and old:
                yield from _except_rule(file, file.before, old, info)
