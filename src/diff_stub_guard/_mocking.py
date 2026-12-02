import ast
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from .ast_utils import (
    FunctionInfo,
    Reference,
    Scope,
    Source,
    is_production_file,
    overlaps,
    substantive,
    walk_body,
)
from .models import Finding, Severity
from .rules import AnalyzedFile, make_finding
from .suppression import Suppressions

_PATCH = {"unittest.mock.patch", "mock.patch"}
_FLOW = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.TryStar,
    ast.Match,
    ast.ExceptHandler,
)


def _string(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


@dataclass(frozen=True, slots=True)
class Target:
    slot: str
    symbol: str
    instance_id: str | None = None


@dataclass(slots=True)
class Patch:
    node: ast.Call
    target: Target
    runtime: ast.Call
    container: ast.AST
    start: int
    end: int
    kind: str
    uncertain: bool = False
    receiver: str | None = None


def _ancestors(source: Source, node: ast.AST) -> Iterator[ast.AST]:
    while node in source.parents:
        node = source.parents[node]
        yield node


def _binding(files: dict[str, Source], slot: str) -> str:
    """Resolve a module's re-export while retaining the patched slot separately."""
    seen: set[tuple[str, str]] = set()
    while True:
        parts = slot.split(".")
        for count in range(len(parts) - 1, 0, -1):
            if source := files.get(".".join(parts[:count])):
                name = parts[count]
                key = (source.module, name)
                if key in seen:
                    return slot
                seen.add(key)
                reference = source.exported(name)
                updated = ".".join([reference.target, *parts[count + 1 :]]) if reference else slot
                break
        else:
            break
        if updated == slot:
            break
        slot = updated
    return slot


def _fixture(
    source: Source, info: FunctionInfo, receiver: ast.expr
) -> tuple[str, ast.With | ast.AsyncWith | None]:
    if isinstance(receiver, ast.Name):
        name = receiver.id
        bindings = info.scope.bindings.get(name, [])
        if name in {"monkeypatch", "mocker"} and name in info.scope.fixtures and len(bindings) == 1:
            return name, None
        for ancestor in _ancestors(source, receiver):
            if not isinstance(ancestor, (ast.With, ast.AsyncWith)):
                continue
            if any(receiver is child for item in ancestor.items for child in ast.walk(item)):
                continue
            for item in ancestor.items:
                expression = item.context_expr
                if (
                    isinstance(item.optional_vars, ast.Name)
                    and item.optional_vars.id == name
                    and len(bindings) == 1
                    and isinstance(expression, ast.Call)
                    and isinstance(expression.func, ast.Attribute)
                    and expression.func.attr == "context"
                    and _fixture(source, info, expression.func.value)[0] == "monkeypatch"
                ):
                    return "monkeypatch", ancestor
    return "", None


def _target(
    source: Source,
    scope: Scope,
    call: ast.Call,
    sources: dict[str, Source],
    kind: str,
) -> Target | None:
    args = call.args
    if not args or any(isinstance(arg, ast.Starred) for arg in args):
        return None
    if kind in {"patch", "mocker"} or (kind == "monkeypatch" and _string(args[0]) is not None):
        slot = _string(args[0])
        if slot and "." in slot and all(part.isidentifier() for part in slot.split(".")):
            return Target(slot, _binding(sources, slot))
        return None
    if len(args) < 2 or not (attr := _string(args[1])) or not attr.isidentifier():
        return None
    if ref := source.reference(args[0], scope):
        if ref.instance and ref.instance_id is None:
            return None
        slot = f"{ref.target}.{attr}"
        return Target(slot, _binding(sources, slot), ref.instance_id)
    return None


def _patch(
    source: Source,
    info: FunctionInfo,
    call: ast.Call,
    sources: dict[str, Source],
    *,
    decorator: bool = False,
    class_decorator: bool = False,
) -> Patch | None:
    if any(keyword.arg in {"wraps", None} for keyword in call.keywords):
        return None
    scope = (
        info.owner.enclosing
        if class_decorator and info.owner
        else info.enclosing
        if decorator
        else info.scope
    )
    identity = source.resolve(call.func, scope)
    kind = ""
    context = None
    receiver = None
    if identity in _PATCH or identity in {f"{api}.object" for api in _PATCH}:
        kind = "patch" if identity in _PATCH else "patch.object"
    elif not decorator and isinstance(call.func, ast.Attribute):
        root = call.func.value
        member = call.func.attr
        if member == "object" and isinstance(root, ast.Attribute) and root.attr == "patch":
            root = root.value
            member = "patch.object"
        fixture, context = _fixture(source, info, root)
        if fixture == "monkeypatch" and member == "setattr":
            kind = fixture
        elif fixture == "mocker" and member in {"patch", "patch.object"}:
            kind = "mocker" if member == "patch" else "mocker.object"
        if isinstance(root, ast.Name):
            receiver = root.id
    if not kind or not (target := _target(source, scope, call, sources, kind)):
        return None

    last = info.node.end_lineno or info.node.lineno
    if decorator:
        return Patch(call, target, call, info.node, info.node.lineno, last, kind)
    parent = source.parents[call]
    if kind.startswith("patch"):
        if isinstance(parent, ast.withitem) and parent.context_expr is call:
            context = source.parents[parent]
            if not isinstance(context, (ast.With, ast.AsyncWith)):
                return None
            return Patch(call, target, call, context, call.lineno, context.end_lineno or last, kind)
        if (
            isinstance(parent, ast.Attribute)
            and parent.attr == "start"
            and isinstance(runtime := source.parents[parent], ast.Call)
            and runtime.func is parent
        ):
            return Patch(
                call,
                target,
                runtime,
                info.node,
                runtime.end_lineno or call.lineno,
                last,
                kind,
                uncertain=True,
            )
        if isinstance(parent, (ast.Assign, ast.AnnAssign)):
            # A stored patcher can later be started or used as a context manager.
            return Patch(call, target, call, info.node, call.lineno, last, kind, uncertain=True)
        return None
    controlled = any(
        isinstance(node, _FLOW) for node in _ancestors(source, call) if node is not info.node
    )
    return Patch(
        call,
        target,
        call,
        context or info.node,
        call.end_lineno or call.lineno,
        (context.end_lineno or last) if context else last,
        kind,
        controlled,
        receiver,
    )


def _fixture_end(source: Source, info: FunctionInfo, patch: Patch, nodes: list[ast.AST]) -> None:
    if patch.receiver is None:
        return
    ending = {"undo"} if patch.kind == "monkeypatch" else {"stop", "stopall"}
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and patch.start < node.lineno <= patch.end
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ending
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == patch.receiver
        ):
            ancestors = []
            for ancestor in _ancestors(source, node):
                if ancestor is info.node:
                    break
                ancestors.append(ancestor)
            if node.func.attr == "stop" or any(isinstance(item, _FLOW) for item in ancestors):
                patch.uncertain = True
            else:
                patch.end = node.lineno - 1


def _mask(source: Source, patch: Patch, call: ast.Call, ref: Reference) -> bool | None:
    if patch.target.instance_id is not None and patch.target.instance_id != ref.instance_id:
        return False
    if not patch.start <= call.lineno <= patch.end or call is patch.runtime:
        return False
    ancestors = list(_ancestors(source, call))
    if patch.container not in ancestors or patch.runtime in ancestors:
        return False
    if patch.kind.startswith("patch") and isinstance(patch.container, (ast.With, ast.AsyncWith)):
        contexts = [item.context_expr for item in patch.container.items]
        enclosing_context = next(
            (expr for expr in contexts if expr is call or expr in ancestors), None
        )
        if enclosing_context and contexts.index(enclosing_context) <= contexts.index(patch.runtime):
            return False
    if ref.slot != patch.target.slot:
        if ref.target != patch.target.slot:
            # A patch of a re-export leaves the original defining slot intact.
            return False
        if ref.slot is not None and (
            ref.line < patch.start or ref.slot.rpartition(".")[0] == source.module
        ):
            return False
    if patch.uncertain:
        return None
    if patch.receiver and call.lineno == patch.start:
        return (call.lineno, call.col_offset) > (
            patch.runtime.end_lineno or patch.start,
            patch.runtime.end_col_offset or 0,
        )
    return True


def mock_findings(
    files: list[AnalyzedFile],
    stubs: set[tuple[str, str]],
    suppressions: dict[str, Suppressions],
) -> Iterator[Finding]:
    modified: dict[str, tuple[str, str]] = {}
    modules = Counter(file.after.module for file in files)
    sources = {file.after.module: file.after for file in files if modules[file.after.module] == 1}
    for file in files:
        if not is_production_file(file.diff.path) or modules[file.after.module] != 1:
            continue
        for name, info in file.after.functions.items():
            if info.local:
                continue
            old = file.before.functions.get(name) if file.before else None
            if (
                file.before
                and old
                and substantive(file.before, old) == substantive(file.after, info)
            ):
                continue
            modified[f"{file.after.module}.{name}"] = (file.diff.path, name)
    if not modified:
        return

    candidates: dict[str, list[Finding]] = defaultdict(list)
    uncovered: set[str] = set()
    for file in files:
        if not file.test:
            continue
        source = file.after
        for info in source.functions.values():
            nodes = list(walk_body(info.node.body))
            patches = [
                patch
                for node in nodes
                if isinstance(node, ast.Call) and (patch := _patch(source, info, node, sources))
            ]
            decorators = [(node, False) for node in info.node.decorator_list]
            if info.owner and info.is_test:
                decorators.extend((node, True) for node in info.owner.node.decorator_list)
            patches.extend(
                patch
                for node, class_decorator in decorators
                if isinstance(node, ast.Call)
                and (
                    patch := _patch(
                        source, info, node, sources, decorator=True, class_decorator=class_decorator
                    )
                )
            )
            by_symbol: dict[str, list[Patch]] = defaultdict(list)
            for patch in patches:
                symbol = patch.target.symbol
                if symbol not in modified:
                    continue
                _fixture_end(source, info, patch, nodes)
                by_symbol[symbol].append(patch)
                if patch.uncertain or not overlaps(patch.node, file.diff.added_lines):
                    continue
                path, name = modified[symbol]
                finding = make_finding(
                    file,
                    "DSG007",
                    patch.node.lineno,
                    info.qualname,
                    f"Test mocks `{patch.target.slot}` (modified in `{path}`); no unpatched invocation found in analyzed tests",
                    severity=Severity.HIGH if (path, name) in stubs else Severity.MEDIUM,
                    anchor_end=patch.node.end_lineno,
                    metadata={"target": patch.target.slot, "prod_path": path, "prod_symbol": name},
                )
                if not suppressions[file.diff.path].ignores(finding, info.node.lineno):
                    candidates[symbol].append(finding)
            for node in nodes:
                if isinstance(node, ast.Call) and (ref := source.reference(node.func, info.scope)):
                    symbol = _binding(sources, ref.target)
                    if symbol in modified and not any(
                        _mask(source, patch, node, ref) is True
                        for patch in by_symbol.get(symbol, [])
                    ):
                        uncovered.add(symbol)
        outside_functions: list[tuple[Scope, list[ast.AST]]] = [
            (source.scope, list(source.tree.body))
        ]
        for cls in source.classes.values():
            outside_functions.append((cls.scope, list(cls.node.body)))
            outside_functions.append(
                (cls.enclosing, [*cls.node.decorator_list, *cls.node.bases, *cls.node.keywords])
            )
        for info in source.functions.values():
            defaults = [
                *info.node.args.defaults,
                *(item for item in info.node.args.kw_defaults if item is not None),
            ]
            outside_functions.append((info.enclosing, [*info.node.decorator_list, *defaults]))
        for scope, body in outside_functions:
            for node in walk_body(body):
                if isinstance(node, ast.Call) and (ref := source.reference(node.func, scope)):
                    symbol = _binding(sources, ref.target)
                    if symbol in modified:
                        uncovered.add(symbol)

    for symbol, findings in candidates.items():
        if symbol not in uncovered:
            yield min(findings, key=lambda finding: (finding.path, finding.line, finding.symbol))
