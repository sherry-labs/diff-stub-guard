import ast
import builtins
import warnings
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPED = (*_FUNCTION, ast.ClassDef, ast.Lambda)
_END_OF_SCOPE = 1 << 63
_BRANCHES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.TryStar,
    ast.ExceptHandler,
    ast.With,
    ast.AsyncWith,
    ast.match_case,
)
_TYPING_MODULES = {"typing", "typing_extensions"}


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.endswith((".py", ".pyi")) and (
        name.startswith("test_") or name.rsplit(".", 1)[0].endswith("_test")
    )


def is_production_file(path: str) -> bool:
    directories = PurePosixPath(path).parts[:-1]
    return (
        path.endswith(".py")
        and not is_test_file(path)
        and not {"test", "tests", "testing"}.intersection(directories)
    )


def strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def walk_body(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Walk executable syntax without entering another definition's scope."""
    stack = list(reversed(list(nodes)))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPED):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


def syntax(node: ast.AST | None) -> str:
    return ast.dump(node) if node is not None else ""


def overlaps(node: ast.AST, lines: frozenset[int]) -> bool:
    start = getattr(node, "lineno", 0)
    end = getattr(node, "end_lineno", None) or start
    return any(line in lines for line in range(start, end + 1))


def module_name(path: str) -> str:
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts[0] == "src" and len(parts) > 1:
        parts.pop(0)
    if parts[-1] == "__init__" and len(parts) > 1:
        parts.pop()
    return ".".join(parts)


def _parameters(args: ast.arguments) -> Iterator[ast.arg]:
    yield from args.posonlyargs
    yield from args.args
    yield from args.kwonlyargs
    if args.vararg:
        yield args.vararg
    if args.kwarg:
        yield args.kwarg


@dataclass(frozen=True, slots=True)
class Reference:
    target: str
    # The slot holding a directly imported value can differ from its defining slot.
    slot: str | None = None
    line: int = 0
    instance: bool = False
    instance_id: str | None = None


@dataclass(slots=True)
class Binding:
    line: int
    value: Reference | ast.expr | None
    conditional_site: ast.AST | None = None


@dataclass(slots=True)
class Scope:
    parent: "Scope | None"
    prefix: str
    bindings: dict[str, list[Binding]] = field(default_factory=dict)
    fixtures: set[str] = field(default_factory=set)
    wildcard: bool = False
    deferred: bool = False

    def bind(
        self,
        name: str,
        line: int,
        value: Reference | ast.expr | None = None,
        *,
        conditional_site: ast.AST | None = None,
    ) -> None:
        self.bindings.setdefault(name, []).append(Binding(line, value, conditional_site))


@dataclass(slots=True)
class ClassInfo:
    node: ast.ClassDef
    qualname: str
    enclosing: Scope
    scope: Scope


@dataclass(slots=True)
class FunctionInfo:
    node: FunctionNode
    qualname: str
    enclosing: Scope
    scope: Scope
    owner: ClassInfo | None
    local: bool

    @property
    def is_test(self) -> bool:
        return not self.local and self.node.name.startswith("test_")


class Source:
    def __init__(self, path: str, source: str):
        source = source.removeprefix("\ufeff")
        self.path = path
        self.module = module_name(path)
        self.is_package = PurePosixPath(path).stem == "__init__"
        self.lines = source.split("\n")
        # The compiler checks statement placement that ast.parse alone accepts.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            self.tree = ast.parse(source, filename=path)
            compile(self.tree, path, "exec")
        self.parents = {
            child: parent
            for parent in ast.walk(self.tree)
            for child in ast.iter_child_nodes(parent)
        }
        self.scope = Scope(None, self.module)
        self.regions: dict[ast.AST, tuple[tuple[ast.AST, str], ...]] = {}
        self.functions: dict[str, FunctionInfo] = {}
        self.classes: dict[str, ClassInfo] = {}
        self._index(self.tree.body, self.scope)

    def snippet(self, line: int) -> str:
        return self.lines[line - 1].strip() if 0 < line <= len(self.lines) else ""

    def _import_parent(self, node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        parts = self.module.split(".")
        levels = node.level - int(self.is_package)
        prefix = parts[: len(parts) - levels] if levels else parts
        return ".".join([*prefix, *([node.module] if node.module else [])])

    def _index(
        self,
        body: list[ast.stmt],
        scope: Scope,
        prefix: str = "",
        owner: ClassInfo | None = None,
        *,
        local: bool = False,
    ) -> None:
        direct = set(body)
        for node in walk_body(body):
            conditional_site = node if node not in direct else None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.asname or alias.name.partition(".")[0]
                    scope.bind(
                        name,
                        node.lineno,
                        Reference(alias.name if alias.asname else name),
                        conditional_site=conditional_site,
                    )
            elif isinstance(node, ast.ImportFrom):
                parent = self._import_parent(node)
                for alias in node.names:
                    if alias.name == "*":
                        scope.wildcard = True
                        continue
                    name = alias.asname or alias.name
                    target = f"{parent}.{alias.name}" if parent else alias.name
                    scope.bind(
                        name,
                        node.lineno,
                        Reference(target, f"{scope.prefix}.{name}", node.lineno),
                        conditional_site=conditional_site,
                    )
            elif isinstance(node, _FUNCTION):
                qualname = f"{prefix}{node.name}"
                target = f"{self.module}.{qualname}"
                scope.bind(
                    node.name, node.lineno, Reference(target), conditional_site=conditional_site
                )
                lexical = scope.parent if owner and scope is owner.scope else scope
                child = Scope(lexical, target, deferred=True)
                for arg in _parameters(node.args):
                    child.bind(arg.arg, 0)
                    if arg.arg not in {"self", "cls"}:
                        child.fixtures.add(arg.arg)
                positional = [*node.args.posonlyargs, *node.args.args]
                if owner and positional and positional[0].arg in {"self", "cls"}:
                    first = positional[0].arg
                    child.bindings[first] = [
                        Binding(
                            0,
                            Reference(f"{self.module}.{owner.qualname}", instance=first == "self"),
                        )
                    ]
                self.functions[qualname] = FunctionInfo(node, qualname, scope, child, owner, local)
                self._index(node.body, child, qualname + ".<locals>.", local=True)
            elif isinstance(node, ast.ClassDef):
                qualname = f"{prefix}{node.name}"
                target = f"{self.module}.{qualname}"
                scope.bind(
                    node.name, node.lineno, Reference(target), conditional_site=conditional_site
                )
                child = Scope(scope.parent if owner and scope is owner.scope else scope, target)
                info = ClassInfo(node, qualname, scope, child)
                self.classes[qualname] = info
                self._index(node.body, child, qualname + ".", info, local=local)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                parent = self.parents[node]
                value = (
                    parent.value
                    if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
                    else None
                )
                site = self._block_node(node)
                scope.bind(
                    node.id,
                    node.lineno,
                    value,
                    conditional_site=site if site not in direct else None,
                )
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                scope.bind(node.name, node.lineno, conditional_site=node)

    def _block_node(self, node: ast.AST) -> ast.AST:
        while (parent := self.parents.get(node)) is not None and not isinstance(node, ast.stmt):
            node = parent
        return node

    def _region(self, site: ast.AST) -> tuple[tuple[ast.AST, str], ...]:
        if site not in self.regions:
            region = []
            node = site
            while (parent := self.parents.get(node)) is not None and not isinstance(
                parent, _SCOPED
            ):
                if isinstance(parent, _BRANCHES):
                    for field, block in ast.iter_fields(parent):
                        if field in {"body", "orelse", "finalbody", "handlers"} and node in block:
                            region.append((parent, field))
                            break
                node = parent
            self.regions[site] = tuple(reversed(region))
        return self.regions[site]

    def _lookup(
        self, name: str, scope: Scope | None, line: int, use: ast.AST | None = None
    ) -> Reference | None:
        if scope is None:
            return Reference(f"builtins.{name}") if name in vars(builtins) else None
        bindings = scope.bindings.get(name)
        if bindings:
            visible = [binding for binding in bindings if binding.line < line]
            # Even a later assignment makes a name local for the whole function.
            if not visible:
                return None if scope.deferred else self._lookup(name, scope.parent, line, use)
            binding = max(visible, key=lambda item: item.line)
            if binding.conditional_site is not None:
                region = self._region(binding.conditional_site)
                if not region or use is None or self._region(use)[: len(region)] != region:
                    return None
            if isinstance(binding.value, Reference):
                return binding.value
            if isinstance(binding.value, ast.expr):
                ref = self.reference(binding.value, scope, line=binding.line)
                if ref and ref.instance and ref.instance_id is None:
                    return Reference(
                        ref.target,
                        instance=True,
                        instance_id=f"{scope.prefix}:{name}:{binding.line}",
                    )
                if ref and not ref.instance and isinstance(binding.value, ast.Attribute):
                    return Reference(
                        ref.target,
                        f"{scope.prefix}.{name}",
                        binding.line,
                        instance_id=ref.instance_id,
                    )
                return ref
            return None
        return (
            None
            if scope.wildcard
            else self._lookup(
                name,
                scope.parent,
                _END_OF_SCOPE if scope.deferred else line,
                None if scope.deferred else use,
            )
        )

    def reference(
        self, node: ast.expr, scope: Scope, *, line: int | None = None
    ) -> Reference | None:
        line = node.lineno if line is None else line
        if isinstance(node, ast.Name):
            return self._lookup(node.id, scope, line, node)
        if isinstance(node, ast.Attribute):
            base = self.reference(node.value, scope, line=line)
            if base:
                # Attributes of an imported module/class are looked up on that object.
                return Reference(f"{base.target}.{node.attr}", instance_id=base.instance_id)
        if isinstance(node, ast.Call):
            constructor = self.reference(node.func, scope, line=line)
            if constructor and constructor.target.rsplit(".", 1)[-1][:1].isupper():
                return Reference(constructor.target, instance=True)
        return None

    def resolve(self, node: ast.expr, scope: Scope) -> str | None:
        ref = self.reference(node, scope)
        return ref.target if ref else None

    def exported(self, name: str) -> Reference | None:
        if name in self.scope.bindings:
            return self._lookup(name, self.scope, _END_OF_SCOPE)
        return None

    def class_extends(
        self, info: ClassInfo | None, targets: set[str], seen: frozenset[str] = frozenset()
    ) -> bool:
        if info is None or info.qualname in seen:
            return False
        for base in info.node.bases:
            expression = base.value if isinstance(base, ast.Subscript) else base
            target = self.resolve(expression, info.enclosing)
            if target in targets or (
                target
                and self.class_extends(
                    self.classes.get(target.removeprefix(self.module + ".")),
                    targets,
                    seen | {info.qualname},
                )
            ):
                return True
        return False


def effect_free_type(node: ast.expr) -> bool:
    if isinstance(node, (ast.Name, ast.Constant)):
        return True
    if isinstance(node, ast.Attribute):
        return effect_free_type(node.value)
    if isinstance(node, ast.Subscript):
        return effect_free_type(node.value) and effect_free_type(node.slice)
    if isinstance(node, ast.Tuple):
        return all(effect_free_type(item) for item in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return effect_free_type(node.left) and effect_free_type(node.right)
    return False


class _Substantive(ast.NodeTransformer):
    def __init__(self, source: Source, info: FunctionInfo):
        self.source = source
        self.scope = info.scope
        self.cast_names: set[str] = set()

    def normalize(self, node: FunctionNode) -> ast.AST:
        header = dict(ast.iter_fields(node))
        body = [self.visit(stmt) for stmt in strip_docstring(node.body)]
        if self.cast_names:
            retained = {
                child.id for stmt in body for child in ast.walk(stmt) if isinstance(child, ast.Name)
            }
            removable = self.cast_names - retained
            body = [
                updated
                for stmt in body
                if (updated := self._without_cast_import(stmt, removable)) is not None
            ]
        header["body"] = body
        return type(node)(**header)

    @staticmethod
    def _without_cast_import(node: ast.stmt, removable: set[str]) -> ast.stmt | None:
        if isinstance(node, ast.ImportFrom) and node.module in _TYPING_MODULES and node.level == 0:
            names = [
                alias
                for alias in node.names
                if alias.name != "cast" or (alias.asname or alias.name) not in removable
            ]
            return ast.ImportFrom(module=node.module, names=names, level=0) if names else None
        if isinstance(node, ast.Import):
            names = [
                alias
                for alias in node.names
                if alias.name not in _TYPING_MODULES
                or (alias.asname or alias.name) not in removable
            ]
            return ast.Import(names=names) if names else None
        return node

    def _copy(self, value):
        if isinstance(value, list):
            return [self._copy(item) for item in value]
        return self.visit(value) if isinstance(value, ast.AST) else value

    def generic_visit(self, node: ast.AST) -> ast.AST:
        return type(node)(**{key: self._copy(value) for key, value in ast.iter_fields(node)})

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if (
            len(node.args) == 2
            and not isinstance(node.args[1], ast.Starred)
            and not node.keywords
            and effect_free_type(node.args[0])
            and self.source.resolve(node.func, self.scope)
            in {"typing.cast", "typing_extensions.cast"}
        ):
            root = node.func.value if isinstance(node.func, ast.Attribute) else node.func
            if isinstance(root, ast.Name) and len(self.scope.bindings.get(root.id, [])) == 1:
                self.cast_names.add(root.id)
            return self.visit(node.args[1])
        return self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        return ast.AnnAssign(
            target=node.target,
            annotation=node.annotation,
            value=self._copy(node.value),
            simple=node.simple,
        )

    def visit_FunctionDef(self, node: ast.AST) -> ast.AST:
        return node

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef


def substantive(source: Source, info: FunctionInfo) -> str:
    return syntax(_Substantive(source, info).normalize(info.node))
