"""Zero-dependency structural symbol, import, inheritance, and call extractors.

Provides a stable, backend-agnostic extractor interface (`CodeExtractor` +
`ExtractorRegistry`) so an optional tree-sitter backend can plug in cleanly
later without altering downstream graph resolution or tools.

Built-in backends (zero external dependencies):
1. `PythonAstExtractor`: exact Python 3.10+ stdlib `ast` extraction with
   lexical scope tracking (`bare_call`, `member_call`, `local_callee`,
   `self`/`super`/annotated/constructor receiver inference).
2. `MaskedStructuralExtractor`: multi-language extraction (TypeScript,
   JavaScript, Rust, Go, Java, C, C++) built on `engine.scan.mask` so comments
   and string literals never yield phantom symbols, imports, or calls.
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass
from typing import Protocol

from engine.scan import mask

#: Bumped whenever extraction semantics change so persisted graphs rebuild once automatically.
EXTRACTOR_VERSION = "native/1.0"

MAX_SIGNATURE_CHARS = 160

_EXT_TO_LANGUAGE: dict[str, str] = {
    "py": "python",
    "pyi": "python",
    "ts": "typescript",
    "tsx": "typescript",
    "js": "javascript",
    "jsx": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "rs": "rust",
    "go": "go",
    "java": "java",
    "c": "c",
    "h": "c",
    "cc": "cpp",
    "cpp": "cpp",
    "cxx": "cpp",
    "hpp": "cpp",
    "hh": "cpp",
}

_KEYWORDS: frozenset[str] = frozenset({
    "if", "else", "elif", "for", "while", "do", "switch", "case", "match",
    "return", "yield", "await", "async", "try", "catch", "except", "finally",
    "throw", "raise", "new", "delete", "typeof", "instanceof", "sizeof",
    "assert", "with", "import", "from", "export", "default", "class", "struct",
    "enum", "trait", "interface", "impl", "fn", "func", "function", "def",
    "let", "const", "var", "mut", "pub", "public", "private", "protected",
    "static", "final", "abstract", "override", "super", "this", "self", "cls",
    "true", "false", "null", "none", "nil", "undefined", "void", "int", "float",
    "bool", "str", "string", "char", "double", "long", "short", "byte", "auto",
    "go", "defer", "select", "chan", "range", "package", "module", "namespace",
    "using", "typedef", "typename", "template", "constexpr", "inline", "extern",
    "where", "in", "as", "is", "not", "and", "or", "pass", "break", "continue",
})


def language_for_path(rel_path: str) -> str | None:
    """Return the canonical language name for a workspace-relative path, or None if not indexed."""
    _, dot_ext = os.path.splitext(rel_path)
    ext = dot_ext.lstrip(".").lower()
    return _EXT_TO_LANGUAGE.get(ext)


def _clip_sig(text: str) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= MAX_SIGNATURE_CHARS else compact[: MAX_SIGNATURE_CHARS - 1] + "…"


@dataclass(frozen=True)
class ExtractedSymbol:
    """One extracted declaration (class, interface, trait, function, method, constant)."""

    name: str
    qualified_name: str
    kind: str
    line_start: int
    line_end: int
    container: str | None = None
    signature: str = ""
    bases: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExtractedImport:
    """One import/include/use directive in a file."""

    raw: str
    target_stem: str
    imported_names: tuple[tuple[str, str], ...] = ()
    is_relative: bool = False
    relative_level: int = 0


@dataclass(frozen=True)
class ExtractedCall:
    """One call site extracted from a symbol or module body."""

    caller_qname: str | None
    callee_name: str
    receiver_name: str | None = None
    receiver_type: str | None = None
    bare_call: bool = False
    member_call: bool = False
    local_callee: bool = False


@dataclass(frozen=True)
class ExtractedFile:
    """Complete structural extraction result for one source file."""

    rel_path: str
    language: str
    symbols: tuple[ExtractedSymbol, ...] = ()
    imports: tuple[ExtractedImport, ...] = ()
    calls: tuple[ExtractedCall, ...] = ()
    exports: tuple[str, ...] = ()
    parse_error: bool = False
    backend: str = "unknown"


class CodeExtractor(Protocol):
    """Stable backend contract so optional parsers (such as tree-sitter) plug in cleanly."""

    name: str

    def supports(self, language: str) -> bool:
        ...

    def extract(self, rel_path: str, language: str, source: str) -> ExtractedFile:
        ...


# ── Backend 1: Python stdlib AST ─────────────────────────────────────────────


_PY_CONST_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,}$")


def _ast_type_name(node: ast.AST | None) -> str | None:
    """Conservatively unwrap a type annotation node to a concrete identifier/dotted type name."""
    if node is None:
        return None
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _ast_type_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Subscript):
        # Unwrap Optional[Foo] / Annotated[Foo, ...] or generic Container[T].
        outer = _ast_type_name(node.value)
        if outer in ("Optional", "typing.Optional", "Annotated", "typing.Annotated"):
            if isinstance(node.slice, ast.Tuple) and node.slice.elts:
                return _ast_type_name(node.slice.elts[0])
            return _ast_type_name(node.slice)
        return outer
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        # Handle `Foo | None` / `None | Foo`.
        left = _ast_type_name(node.left)
        right = _ast_type_name(node.right)
        if left in (None, "None"):
            return right
        if right in (None, "None"):
            return left
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        token = node.value.strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", token):
            return token
    return None


def _py_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    parts: list[str] = []
    args = node.args
    for arg in args.posonlyargs:
        parts.append(arg.arg)
    if args.posonlyargs:
        parts.append("/")
    for arg in args.args:
        ann = _ast_type_name(arg.annotation)
        parts.append(f"{arg.arg}: {ann}" if ann else arg.arg)
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")
    for arg in args.kwonlyargs:
        ann = _ast_type_name(arg.annotation)
        parts.append(f"{arg.arg}: {ann}" if ann else arg.arg)
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    ret = _ast_type_name(node.returns)
    ret_suffix = f" -> {ret}" if ret else ""
    return _clip_sig(f"{prefix} {node.name}({', '.join(parts)}){ret_suffix}")


def _py_stem(module: str) -> str:
    cleaned = module.strip(".")
    if not cleaned:
        return ""
    return cleaned.split(".")[-1]


def _extract_py_all(tree: ast.Module) -> list[str]:
    exports: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if isinstance(stmt.value, (ast.List, ast.Tuple)):
                        for elt in stmt.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                exports.append(elt.value)
    return exports


class PythonAstExtractor:
    """Exact Python extractor built on stdlib `ast`."""

    name = "python_ast"

    def supports(self, language: str) -> bool:
        return language == "python"

    def extract(self, rel_path: str, language: str, source: str) -> ExtractedFile:
        try:
            tree = ast.parse(source, filename=rel_path)
        except (SyntaxError, ValueError, TypeError):
            return ExtractedFile(
                rel_path=rel_path,
                language=language,
                parse_error=True,
                backend=self.name,
            )

        symbols: list[ExtractedSymbol] = []
        imports: list[ExtractedImport] = []
        calls: list[ExtractedCall] = []
        exports = _extract_py_all(tree)

        # Track top-level and class-level bindings for conservative receiver typing.
        module_types: dict[str, str] = {}
        class_bases: dict[str, tuple[str, ...]] = {}
        module_defs: set[str] = set()

        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                module_defs.add(node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                module_defs.add(node.name)

        def collect_imports(stmts: list[ast.stmt]) -> None:
            for node in ast.walk(ast.Module(body=stmts, type_ignores=[])):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        raw = alias.name
                        local = alias.asname or raw.split(".")[0]
                        imports.append(
                            ExtractedImport(
                                raw=raw,
                                target_stem=_py_stem(raw),
                                imported_names=((raw, local),),
                                is_relative=False,
                                relative_level=0,
                            )
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    level = node.level or 0
                    raw = ("." * level) + mod
                    pairs: list[tuple[str, str]] = []
                    for alias in node.names:
                        if alias.name == "*":
                            pairs.append(("*", "*"))
                        else:
                            pairs.append((alias.name, alias.asname or alias.name))
                    stem = _py_stem(mod) if mod else (pairs[0][0] if len(pairs) == 1 and pairs[0][0] != "*" else "")
                    imports.append(
                        ExtractedImport(
                            raw=raw,
                            target_stem=stem,
                            imported_names=tuple(pairs),
                            is_relative=level > 0,
                            relative_level=level,
                        )
                    )

        collect_imports(tree.body)

        def infer_value_type(value: ast.AST | None) -> str | None:
            if isinstance(value, ast.Call):
                if isinstance(value.func, ast.Name) and value.func.id[:1].isupper():
                    return value.func.id
                if isinstance(value.func, ast.Attribute) and value.func.attr[:1].isupper():
                    return value.func.attr
            return None

        def collect_calls_in_block(
            nodes: list[ast.AST],
            caller_qname: str | None,
            enclosing_class: str | None,
            local_names: set[str],
            local_types: dict[str, str],
            defined_nested: set[str],
        ) -> None:
            """Walk statements in one function/module body without descending into nested defs/classes."""
            stack = list(reversed(nodes))
            while stack:
                cur = stack.pop()
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    # Nested declarations are scanned in their own scope.
                    continue
                if isinstance(cur, ast.AnnAssign) and isinstance(cur.target, ast.Name):
                    local_names.add(cur.target.id)
                    inferred = _ast_type_name(cur.annotation) or infer_value_type(cur.value)
                    if inferred:
                        local_types[cur.target.id] = inferred
                elif isinstance(cur, ast.Assign):
                    inferred = infer_value_type(cur.value)
                    for target in cur.targets:
                        if isinstance(target, ast.Name):
                            local_names.add(target.id)
                            if inferred:
                                local_types[target.id] = inferred
                elif isinstance(cur, ast.Call):
                    func = cur.func
                    if isinstance(func, ast.Name):
                        name = func.id
                        is_local = name in local_names and name not in defined_nested
                        calls.append(
                            ExtractedCall(
                                caller_qname=caller_qname,
                                callee_name=name,
                                bare_call=True,
                                member_call=False,
                                local_callee=is_local,
                            )
                        )
                    elif isinstance(func, ast.Attribute):
                        attr = func.attr
                        recv = func.value
                        recv_name: str | None = None
                        recv_type: str | None = None
                        is_member = True
                        if isinstance(recv, ast.Name):
                            recv_name = recv.id
                            if recv_name in ("self", "cls") and enclosing_class:
                                recv_type = enclosing_class
                            elif recv_name in local_types:
                                recv_type = local_types[recv_name]
                            elif recv_name in module_types:
                                recv_type = module_types[recv_name]
                            elif recv_name not in local_names:
                                # Module/namespace or class reference (`module.func()` or `Cls.method()`).
                                is_member = False
                                if recv_name[:1].isupper():
                                    recv_type = recv_name
                        elif (
                            isinstance(recv, ast.Call)
                            and isinstance(recv.func, ast.Name)
                            and recv.func.id == "super"
                            and enclosing_class
                        ):
                            recv_name = "super"
                            bases = class_bases.get(enclosing_class, ())
                            if bases:
                                recv_type = bases[0].split(".")[-1]
                        elif (
                            isinstance(recv, ast.Attribute)
                            and isinstance(recv.value, ast.Name)
                            and recv.value.id in ("self", "cls")
                        ):
                            # `self.attr.method()` — check attribute type recorded on enclosing class.
                            attr_key = f"self.{recv.attr}"
                            recv_name = attr_key
                            recv_type = local_types.get(attr_key)
                        callee = f"{recv_type}.{attr}" if recv_type else attr
                        calls.append(
                            ExtractedCall(
                                caller_qname=caller_qname,
                                callee_name=callee,
                                receiver_name=recv_name,
                                receiver_type=recv_type,
                                bare_call=False,
                                member_call=is_member,
                                local_callee=False,
                            )
                        )
                # Descend into children in source order.
                children = list(ast.iter_child_nodes(cur))
                stack.extend(reversed(children))

        def scan_function(
            fn: ast.FunctionDef | ast.AsyncFunctionDef,
            enclosing_class: str | None,
            class_attr_types: dict[str, str],
        ) -> None:
            qname = f"{enclosing_class}.{fn.name}" if enclosing_class else fn.name
            kind = "method" if enclosing_class else "function"
            symbols.append(
                ExtractedSymbol(
                    name=fn.name,
                    qualified_name=qname,
                    kind=kind,
                    line_start=fn.lineno,
                    line_end=fn.end_lineno or fn.lineno,
                    container=enclosing_class,
                    signature=_py_func_signature(fn),
                )
            )
            local_names: set[str] = set()
            local_types: dict[str, str] = dict(class_attr_types)
            for arg in (
                list(fn.args.posonlyargs)
                + list(fn.args.args)
                + list(fn.args.kwonlyargs)
                + ([fn.args.vararg] if fn.args.vararg else [])
                + ([fn.args.kwarg] if fn.args.kwarg else [])
            ):
                if arg.arg not in ("self", "cls"):
                    local_names.add(arg.arg)
                ann = _ast_type_name(arg.annotation)
                if ann:
                    local_types[arg.arg] = ann
            nested_defs = {
                stmt.name
                for stmt in fn.body
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            }
            collect_calls_in_block(
                list(fn.body),
                caller_qname=qname,
                enclosing_class=enclosing_class,
                local_names=local_names,
                local_types=local_types,
                defined_nested=nested_defs,
            )

        # First pass: collect class bases & module-level constants/types.
        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef):
                bases = tuple(b for b in (_ast_type_name(base) for base in stmt.bases) if b)
                class_bases[stmt.name] = bases
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                inferred = _ast_type_name(stmt.annotation) or infer_value_type(stmt.value)
                if inferred:
                    module_types[stmt.target.id] = inferred
                if _PY_CONST_RE.match(stmt.target.id):
                    symbols.append(
                        ExtractedSymbol(
                            name=stmt.target.id,
                            qualified_name=stmt.target.id,
                            kind="constant",
                            line_start=stmt.lineno,
                            line_end=stmt.end_lineno or stmt.lineno,
                            signature=_clip_sig(f"{stmt.target.id}: {inferred}" if inferred else stmt.target.id),
                        )
                    )
            elif isinstance(stmt, ast.Assign):
                inferred = infer_value_type(stmt.value)
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        if inferred:
                            module_types[target.id] = inferred
                        if _PY_CONST_RE.match(target.id):
                            symbols.append(
                                ExtractedSymbol(
                                    name=target.id,
                                    qualified_name=target.id,
                                    kind="constant",
                                    line_start=stmt.lineno,
                                    line_end=stmt.end_lineno or stmt.lineno,
                                    signature=target.id,
                                )
                            )

        # Second pass: classes, methods, top-level functions, and module-level calls.
        module_calls_nodes: list[ast.AST] = []
        for stmt in tree.body:
            if isinstance(stmt, ast.ClassDef):
                bases = class_bases.get(stmt.name, ())
                base_str = f"({', '.join(bases)})" if bases else ""
                symbols.append(
                    ExtractedSymbol(
                        name=stmt.name,
                        qualified_name=stmt.name,
                        kind="class",
                        line_start=stmt.lineno,
                        line_end=stmt.end_lineno or stmt.lineno,
                        signature=_clip_sig(f"class {stmt.name}{base_str}"),
                        bases=bases,
                    )
                )
                # Gather class-body and __init__ self.attr annotations/assignments.
                attr_types: dict[str, str] = {}
                for member in stmt.body:
                    if isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name):
                        t = _ast_type_name(member.annotation) or infer_value_type(member.value)
                        if t:
                            attr_types[f"self.{member.target.id}"] = t
                    elif isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name == "__init__":
                        init_params = {
                            a.arg: _ast_type_name(a.annotation)
                            for a in (list(member.args.args) + list(member.args.kwonlyargs))
                        }
                        for sub in ast.walk(member):
                            if (
                                isinstance(sub, ast.AnnAssign)
                                and isinstance(sub.target, ast.Attribute)
                                and isinstance(sub.target.value, ast.Name)
                                and sub.target.value.id == "self"
                            ):
                                t = _ast_type_name(sub.annotation) or infer_value_type(sub.value)
                                if t:
                                    attr_types[f"self.{sub.target.attr}"] = t
                            elif isinstance(sub, ast.Assign):
                                t = infer_value_type(sub.value)
                                if t is None and isinstance(sub.value, ast.Name):
                                    t = init_params.get(sub.value.id)
                                if t:
                                    for tgt in sub.targets:
                                        if (
                                            isinstance(tgt, ast.Attribute)
                                            and isinstance(tgt.value, ast.Name)
                                            and tgt.value.id == "self"
                                        ):
                                            attr_types[f"self.{tgt.attr}"] = t
                for member in stmt.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        scan_function(member, enclosing_class=stmt.name, class_attr_types=attr_types)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scan_function(stmt, enclosing_class=None, class_attr_types={})
            else:
                module_calls_nodes.append(stmt)

        collect_calls_in_block(
            module_calls_nodes,
            caller_qname=None,
            enclosing_class=None,
            local_names=set(),
            local_types=dict(module_types),
            defined_nested=module_defs,
        )

        return ExtractedFile(
            rel_path=rel_path,
            language=language,
            symbols=tuple(symbols),
            imports=tuple(imports),
            calls=tuple(calls),
            exports=tuple(exports),
            parse_error=False,
            backend=self.name,
        )


# ── Backend 2: Masked Structural Extractor (TS/JS, Rust, Go, Java, C/C++) ───


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _match_brace_end(masked: str, open_pos: int) -> int:
    """Find the matching `}` for the `{` at `open_pos` in comment/string-masked text."""
    depth = 0
    length = len(masked)
    i = open_pos
    while i < length:
        ch = masked[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return length - 1


def _stem_from_path_spec(raw: str) -> str:
    cleaned = raw.strip().strip("\"'<>")
    cleaned = re.sub(r"\.[a-zA-Z0-9]+$", "", cleaned)
    parts = [p for p in re.split(r"[/\\:]+", cleaned) if p and p not in (".", "..")]
    if not parts:
        return ""
    if parts[-1] in ("index", "mod") and len(parts) >= 2:
        return parts[-2]
    return parts[-1]


# Call pattern over masked code: optional receiver + identifier + `(`
_CALL_RE = re.compile(
    r"(?:(?P<recv>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?P<op>\.|::|->)\s*)?(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*\("
)


def _extract_calls_masked(
    masked_slice: str,
    caller_qname: str | None,
    enclosing_class: str | None,
    language: str,
) -> list[ExtractedCall]:
    calls: list[ExtractedCall] = []
    seen: set[tuple[str | None, str, bool, bool]] = set()
    # Conservative local constructor typing: `const x = new Foo(` / `Foo x = new Foo(`
    local_types: dict[str, str] = {}
    for m in re.finditer(r"\b(?:const|let|var|auto)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::\s*([A-Z][A-Za-z0-9_$]*))?\s*=\s*new\s+([A-Z][A-Za-z0-9_$]*)", masked_slice):
        local_types[m.group(1)] = m.group(3) or m.group(2) or ""
    for m in re.finditer(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*:\s*([A-Z][A-Za-z0-9_$]*)\b", masked_slice):
        local_types.setdefault(m.group(1), m.group(2))

    for match in _CALL_RE.finditer(masked_slice):
        name = match.group("name")
        if name.lower() in _KEYWORDS or name == caller_qname:
            continue
        # Skip declaration headers like `function foo(` or `def foo(`.
        before = masked_slice[max(0, match.start() - 24) : match.start()]
        if re.search(r"\b(?:function|fn|func|class|interface|struct|enum|trait|def)\s+$", before):
            continue
        recv = match.group("recv")
        op = match.group("op")
        recv_type: str | None = None
        member_call = False
        bare_call = recv is None
        if recv is not None:
            if recv in ("this", "self") and enclosing_class:
                recv_type = enclosing_class
                member_call = True
            elif recv in local_types and local_types[recv]:
                recv_type = local_types[recv]
                member_call = True
            elif op == "::" or recv[:1].isupper():
                recv_type = recv
                member_call = False
            else:
                member_call = language in ("typescript", "javascript", "rust")
        callee = f"{recv_type}.{name}" if recv_type else name
        dedup = (caller_qname, callee, bare_call, member_call)
        if dedup in seen:
            continue
        seen.add(dedup)
        calls.append(
            ExtractedCall(
                caller_qname=caller_qname,
                callee_name=callee,
                receiver_name=recv,
                receiver_type=recv_type,
                bare_call=bare_call,
                member_call=member_call,
            )
        )
    return calls


# ── JS/TS patterns ───────────────────────────────────────────────────────────

_JS_IMPORT_FROM_RE = re.compile(
    r"""^\s*import\s+(?:type\s+)?(?P<clause>[^;\n]+?)\s+from\s+['"](?P<spec>[^'"]+)['"]""",
    re.MULTILINE,
)
_JS_IMPORT_BARE_RE = re.compile(r"""^\s*import\s+['"](?P<spec>[^'"]+)['"]""", re.MULTILINE)
_JS_REQUIRE_RE = re.compile(r"""require\(\s*['"](?P<spec>[^'"]+)['"]\s*\)""")
_JS_CLASS_RE = re.compile(
    r"^[ \t]*(?P<exp>export\s+(?:default\s+)?)?(?:abstract\s+)?(?P<kind>class|interface)\s+"
    r"(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)(?:<[^>{]*>)?"
    r"(?:\s+extends\s+(?P<ext>[A-Za-z0-9_$,.<>\s]+?))?"
    r"(?:\s+implements\s+(?P<impl>[A-Za-z0-9_$,.<>\s]+?))?\s*\{",
    re.MULTILINE,
)
_JS_FUNC_RE = re.compile(
    r"^[ \t]*(?P<exp>export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*"
    r"(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>{]*>)?\s*\([^)]*\)[^{;\n]*\{",
    re.MULTILINE,
)
_JS_ARROW_RE = re.compile(
    r"^[ \t]*(?P<exp>export\s+)?const\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*"
    r"(?::[^=\n]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=\n]+)?=>\s*\{",
    re.MULTILINE,
)
_JS_METHOD_RE = re.compile(
    r"^[ \t]+(?:(?:public|private|protected|static|readonly|override|async|get|set)\s+)*"
    r"(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>{]*>)?\s*\([^)]*\)[^{;\n]*\{",
    re.MULTILINE,
)
_JS_CONST_RE = re.compile(
    r"^[ \t]*(?P<exp>export\s+)?const\s+(?P<name>[A-Z][A-Z0-9_]{1,})\s*(?::[^=\n]+)?=",
    re.MULTILINE,
)


def _split_type_list(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    out: list[str] = []
    # Strip generic brackets `<...>` before splitting by comma.
    cleaned = re.sub(r"<[^>]*>", "", raw)
    for part in cleaned.split(","):
        tok = part.strip().split()[0] if part.strip() else ""
        if tok and re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$.]*", tok):
            out.append(tok)
    return tuple(out)


def _parse_js_clause(clause: str) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    brace = re.search(r"\{([^}]+)\}", clause)
    if brace:
        for part in brace.group(1).split(","):
            part = re.sub(r"^\s*type\s+", "", part.strip())
            if not part:
                continue
            if " as " in part:
                orig, alias = [p.strip() for p in part.split(" as ", 1)]
                if orig and alias:
                    pairs.append((orig, alias))
            else:
                pairs.append((part, part))
    star = re.search(r"\*\s+as\s+([A-Za-z_$][A-Za-z0-9_$]*)", clause)
    if star:
        pairs.append(("*", star.group(1)))
    default_part = re.sub(r"\{[^}]*\}", "", clause)
    default_part = re.sub(r"\*\s+as\s+[A-Za-z_$][A-Za-z0-9_$]*", "", default_part).strip(" ,")
    if default_part and re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", default_part):
        pairs.append(("default", default_part))
    return tuple(pairs)


def _extract_js_ts(rel_path: str, language: str, source: str, masked: str) -> ExtractedFile:
    symbols: list[ExtractedSymbol] = []
    imports: list[ExtractedImport] = []
    calls: list[ExtractedCall] = []
    exports: list[str] = []
    covered_spans: list[tuple[int, int]] = []

    # Imports (parsed from unmasked source so specifiers stay intact, ignoring commented lines via masked check).
    for m in _JS_IMPORT_FROM_RE.finditer(source):
        if masked[m.start() : m.start() + 6].strip() == "":
            continue
        spec = m.group("spec")
        imports.append(
            ExtractedImport(
                raw=spec,
                target_stem=_stem_from_path_spec(spec),
                imported_names=_parse_js_clause(m.group("clause")),
                is_relative=spec.startswith("."),
                relative_level=spec.count("../") + (1 if spec.startswith("./") else 0),
            )
        )
    for m in _JS_IMPORT_BARE_RE.finditer(source):
        if masked[m.start() : m.start() + 6].strip() == "":
            continue
        spec = m.group("spec")
        imports.append(
            ExtractedImport(
                raw=spec,
                target_stem=_stem_from_path_spec(spec),
                is_relative=spec.startswith("."),
                relative_level=spec.count("../") + (1 if spec.startswith("./") else 0),
            )
        )
    for m in _JS_REQUIRE_RE.finditer(source):
        if masked[m.start() : m.start() + 7].strip() == "":
            continue
        spec = m.group("spec")
        imports.append(
            ExtractedImport(
                raw=spec,
                target_stem=_stem_from_path_spec(spec),
                is_relative=spec.startswith("."),
                relative_level=spec.count("../") + (1 if spec.startswith("./") else 0),
            )
        )

    # Classes & interfaces
    for m in _JS_CLASS_RE.finditer(masked):
        name = m.group("name")
        kind = m.group("kind")
        brace_pos = m.end() - 1
        end_pos = _match_brace_end(masked, brace_pos)
        line_start = _line_of(masked, m.start())
        line_end = _line_of(masked, end_pos)
        bases = _split_type_list(m.group("ext")) + _split_type_list(m.group("impl"))
        sig = _clip_sig(source[m.start() : brace_pos])
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=name,
                kind=kind,
                line_start=line_start,
                line_end=line_end,
                signature=sig,
                bases=bases,
            )
        )
        if m.group("exp"):
            exports.append(name)
        covered_spans.append((m.start(), end_pos))
        # Methods inside class body (only top-level inside class braces)
        body = masked[brace_pos + 1 : end_pos]
        for mm in _JS_METHOD_RE.finditer(body):
            mname = mm.group("name")
            if mname.lower() in _KEYWORDS:
                continue
            m_open = brace_pos + 1 + mm.end() - 1
            m_end = _match_brace_end(masked, m_open)
            if m_end > end_pos:
                continue
            # Ensure method is at brace depth 0 within class body.
            if body[: mm.start()].count("{") != body[: mm.start()].count("}"):
                continue
            qname = f"{name}.{mname}"
            symbols.append(
                ExtractedSymbol(
                    name=mname,
                    qualified_name=qname,
                    kind="method",
                    line_start=_line_of(masked, brace_pos + 1 + mm.start()),
                    line_end=_line_of(masked, m_end),
                    container=name,
                    signature=_clip_sig(source[brace_pos + 1 + mm.start() : m_open]),
                )
            )
            calls.extend(_extract_calls_masked(masked[m_open + 1 : m_end], qname, name, language))

    def inside_covered(pos: int) -> bool:
        return any(s <= pos <= e for s, e in covered_spans)

    # Top-level functions & arrow functions
    for rx in (_JS_FUNC_RE, _JS_ARROW_RE):
        for m in rx.finditer(masked):
            if inside_covered(m.start()):
                continue
            name = m.group("name")
            if name.lower() in _KEYWORDS:
                continue
            brace_pos = m.end() - 1
            end_pos = _match_brace_end(masked, brace_pos)
            symbols.append(
                ExtractedSymbol(
                    name=name,
                    qualified_name=name,
                    kind="function",
                    line_start=_line_of(masked, m.start()),
                    line_end=_line_of(masked, end_pos),
                    signature=_clip_sig(source[m.start() : brace_pos]),
                )
            )
            if m.group("exp"):
                exports.append(name)
            covered_spans.append((m.start(), end_pos))
            calls.extend(_extract_calls_masked(masked[brace_pos + 1 : end_pos], name, None, language))

    # Top-level ALL_CAPS constants
    for m in _JS_CONST_RE.finditer(masked):
        if inside_covered(m.start()):
            continue
        name = m.group("name")
        line = _line_of(masked, m.start())
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=name,
                kind="constant",
                line_start=line,
                line_end=line,
                signature=f"const {name}",
            )
        )
        if m.group("exp"):
            exports.append(name)

    return ExtractedFile(
        rel_path=rel_path,
        language=language,
        symbols=tuple(symbols),
        imports=tuple(imports),
        calls=tuple(calls),
        exports=tuple(exports),
        parse_error=False,
        backend="masked_structural",
    )


# ── Rust patterns ────────────────────────────────────────────────────────────

_RS_USE_RE = re.compile(r"^[ \t]*(?:pub(?:\([^)]*\))?\s+)?use\s+(?P<path>[^;]+);", re.MULTILINE)
_RS_MOD_RE = re.compile(r"^[ \t]*(?:pub(?:\([^)]*\))?\s+)?mod\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*;", re.MULTILINE)
_RS_TYPE_RE = re.compile(
    r"^[ \t]*(?P<pub>pub(?:\([^)]*\))?\s+)?(?P<kind>struct|enum|trait)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:<[^>{]*>)?(?:\s*:\s*(?P<bounds>[^{]+?))?\s*(?:\{|;|\()",
    re.MULTILINE,
)
_RS_IMPL_RE = re.compile(
    r"^[ \t]*(?:unsafe\s+)?impl(?:<[^>{]*>)?\s+"
    r"(?:(?P<trait>[A-Za-z_][A-Za-z0-9_:]*)(?:<[^>{]*>)?\s+for\s+)?"
    r"(?P<target>[A-Za-z_][A-Za-z0-9_:]*)(?:<[^>{]*>)?[^{]*\{",
    re.MULTILINE,
)
_RS_FN_RE = re.compile(
    r"^[ \t]*(?P<pub>pub(?:\([^)]*\))?\s+)?(?:(?:async|unsafe|const|extern(?:\s+\"[^\"]*\")?)\s+)*"
    r"fn\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>{]*>)?\s*\([^)]*\)[^{;]*\{",
    re.MULTILINE,
)


def _extract_rust(rel_path: str, source: str, masked: str) -> ExtractedFile:
    symbols: list[ExtractedSymbol] = []
    imports: list[ExtractedImport] = []
    calls: list[ExtractedCall] = []
    exports: list[str] = []
    impl_spans: list[tuple[int, int, str]] = []
    trait_impls: dict[str, list[str]] = {}

    for m in _RS_USE_RE.finditer(masked):
        raw = " ".join(m.group("path").split())
        stem = _stem_from_path_spec(raw.split("{")[0])
        is_rel = raw.startswith(("crate::", "self::", "super::"))
        imports.append(ExtractedImport(raw=raw, target_stem=stem, is_relative=is_rel))
    for m in _RS_MOD_RE.finditer(masked):
        name = m.group("name")
        imports.append(ExtractedImport(raw=name, target_stem=name, is_relative=True))

    # First locate impl blocks so trait implementations attach to their target struct/enum.
    for m in _RS_IMPL_RE.finditer(masked):
        target = m.group("target").split("::")[-1]
        trait_raw = m.group("trait")
        brace_pos = m.end() - 1
        end_pos = _match_brace_end(masked, brace_pos)
        impl_spans.append((brace_pos, end_pos, target))
        if trait_raw:
            trait_impls.setdefault(target, []).append(trait_raw.split("::")[-1])

    for m in _RS_TYPE_RE.finditer(masked):
        name = m.group("name")
        raw_kind = m.group("kind")
        kind = "trait" if raw_kind == "trait" else "class"
        if m.group(0).endswith("{"):
            end_pos = _match_brace_end(masked, m.end() - 1)
        else:
            end_pos = m.end()
        bases = tuple(trait_impls.get(name, ()))
        if raw_kind == "trait" and m.group("bounds"):
            supertraits = tuple(
                t.strip().split("::")[-1]
                for t in re.sub(r"<[^>]*>", "", m.group("bounds")).split("+")
                if t.strip() and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:]*", t.strip())
            )
            bases = bases + supertraits
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=name,
                kind=kind,
                line_start=_line_of(masked, m.start()),
                line_end=_line_of(masked, end_pos),
                signature=_clip_sig(source[m.start() : m.end()].rstrip("{").strip()),
                bases=bases,
            )
        )
        if m.group("pub"):
            exports.append(name)

    for m in _RS_FN_RE.finditer(masked):
        name = m.group("name")
        brace_pos = m.end() - 1
        end_pos = _match_brace_end(masked, brace_pos)
        container: str | None = None
        for s, e, target in impl_spans:
            if s < m.start() < e:
                container = target
                break
        qname = f"{container}.{name}" if container else name
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=qname,
                kind="method" if container else "function",
                line_start=_line_of(masked, m.start()),
                line_end=_line_of(masked, end_pos),
                container=container,
                signature=_clip_sig(source[m.start() : brace_pos]),
            )
        )
        if m.group("pub") and container is None:
            exports.append(name)
        calls.extend(_extract_calls_masked(masked[brace_pos + 1 : end_pos], qname, container, "rust"))

    return ExtractedFile(
        rel_path=rel_path,
        language="rust",
        symbols=tuple(symbols),
        imports=tuple(imports),
        calls=tuple(calls),
        exports=tuple(exports),
        parse_error=False,
        backend="masked_structural",
    )


# ── Go / Java / C / C++ patterns ─────────────────────────────────────────────

_GO_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:(?P<alias>[A-Za-z_][A-Za-z0-9_]*)\s+)?"(?P<spec>[^"]+)"', re.MULTILINE)
_GO_IMPORT_BLOCK_RE = re.compile(r"^\s*import\s*\((?P<body>[^)]*)\)", re.MULTILINE | re.DOTALL)
_GO_TYPE_RE = re.compile(
    r"^\s*type\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s+(?P<kind>struct|interface)\s*\{",
    re.MULTILINE,
)
_GO_FUNC_RE = re.compile(
    r"^\s*func\s+(?:\(\s*[A-Za-z_][A-Za-z0-9_]*\s+\*?(?P<recv>[A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]*\])?\s*\)\s*)?"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\([^)]*\)[^{]*\{",
    re.MULTILINE,
)

_JAVA_IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?(?P<spec>[A-Za-z0-9_.*]+)\s*;", re.MULTILINE)
_JAVA_CLASS_RE = re.compile(
    r"^[ \t]*(?:(?:public|private|protected|abstract|final|static|sealed|non-sealed)\s+)*"
    r"(?P<kind>class|interface|enum|record)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:<[^>{]*>)?"
    r"(?:\([^)]*\))?(?:\s+extends\s+(?P<ext>[A-Za-z0-9_,.<>\s]+?))?"
    r"(?:\s+implements\s+(?P<impl>[A-Za-z0-9_,.<>\s]+?))?\s*\{",
    re.MULTILINE,
)
_JAVA_METHOD_RE = re.compile(
    r"^[ \t]+(?:(?:public|private|protected|static|final|abstract|synchronized|native|default)\s+)*"
    r"(?:<[^>{]*>\s+)?(?:[A-Za-z_][A-Za-z0-9_.<>\[\]]*\s+)(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\([^)]*\)[^{;]*\{",
    re.MULTILINE,
)

_C_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*"(?P<spec>[^"]+)"', re.MULTILINE)
_CPP_CLASS_RE = re.compile(
    r"^[ \t]*(?P<kind>class|struct)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\s*:\s*(?P<bases>[^{]+?))?\s*\{",
    re.MULTILINE,
)
_C_FUNC_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_:*&<>\s]+?)\s+(?P<name>[A-Za-z_][A-Za-z0-9_:]*)\s*\([^;{}]*\)\s*(?:const\s*)?\{",
    re.MULTILINE,
)


def _extract_go(rel_path: str, source: str, masked: str) -> ExtractedFile:
    symbols: list[ExtractedSymbol] = []
    imports: list[ExtractedImport] = []
    calls: list[ExtractedCall] = []
    exports: list[str] = []

    for m in _GO_IMPORT_SINGLE_RE.finditer(source):
        if masked[m.start() : m.start() + 6].strip() == "":
            continue
        spec = m.group("spec")
        stem = _stem_from_path_spec(spec)
        alias = m.group("alias") or stem
        imports.append(ExtractedImport(raw=spec, target_stem=stem, imported_names=((stem, alias),)))
    for block in _GO_IMPORT_BLOCK_RE.finditer(source):
        if masked[block.start() : block.start() + 6].strip() == "":
            continue
        for line in block.group("body").splitlines():
            entry = re.match(r'^\s*(?:(?P<alias>[A-Za-z_][A-Za-z0-9_]*)\s+)?"(?P<spec>[^"]+)"', line)
            if entry:
                spec = entry.group("spec")
                stem = _stem_from_path_spec(spec)
                alias = entry.group("alias") or stem
                imports.append(ExtractedImport(raw=spec, target_stem=stem, imported_names=((stem, alias),)))

    for m in _GO_TYPE_RE.finditer(masked):
        name = m.group("name")
        kind = "interface" if m.group("kind") == "interface" else "class"
        brace_pos = m.end() - 1
        end_pos = _match_brace_end(masked, brace_pos)
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=name,
                kind=kind,
                line_start=_line_of(masked, m.start()),
                line_end=_line_of(masked, end_pos),
                signature=_clip_sig(source[m.start() : brace_pos]),
            )
        )
        if name[:1].isupper():
            exports.append(name)

    for m in _GO_FUNC_RE.finditer(masked):
        name = m.group("name")
        recv = m.group("recv")
        brace_pos = m.end() - 1
        end_pos = _match_brace_end(masked, brace_pos)
        qname = f"{recv}.{name}" if recv else name
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=qname,
                kind="method" if recv else "function",
                line_start=_line_of(masked, m.start()),
                line_end=_line_of(masked, end_pos),
                container=recv,
                signature=_clip_sig(source[m.start() : brace_pos]),
            )
        )
        if name[:1].isupper() and recv is None:
            exports.append(name)
        calls.extend(_extract_calls_masked(masked[brace_pos + 1 : end_pos], qname, recv, "go"))

    return ExtractedFile(
        rel_path=rel_path,
        language="go",
        symbols=tuple(symbols),
        imports=tuple(imports),
        calls=tuple(calls),
        exports=tuple(exports),
        parse_error=False,
        backend="masked_structural",
    )


def _extract_java(rel_path: str, source: str, masked: str) -> ExtractedFile:
    symbols: list[ExtractedSymbol] = []
    imports: list[ExtractedImport] = []
    calls: list[ExtractedCall] = []

    for m in _JAVA_IMPORT_RE.finditer(masked):
        spec = m.group("spec")
        stem = spec.split(".")[-1] if not spec.endswith(".*") else spec.split(".")[-2]
        imports.append(ExtractedImport(raw=spec, target_stem=stem, imported_names=((stem, stem),)))

    for m in _JAVA_CLASS_RE.finditer(masked):
        name = m.group("name")
        kind = "interface" if m.group("kind") == "interface" else "class"
        brace_pos = m.end() - 1
        end_pos = _match_brace_end(masked, brace_pos)
        bases = _split_type_list(m.group("ext")) + _split_type_list(m.group("impl"))
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=name,
                kind=kind,
                line_start=_line_of(masked, m.start()),
                line_end=_line_of(masked, end_pos),
                signature=_clip_sig(source[m.start() : brace_pos]),
                bases=bases,
            )
        )
        body = masked[brace_pos + 1 : end_pos]
        for mm in _JAVA_METHOD_RE.finditer(body):
            mname = mm.group("name")
            if mname.lower() in _KEYWORDS:
                continue
            if body[: mm.start()].count("{") != body[: mm.start()].count("}"):
                continue
            m_open = brace_pos + 1 + mm.end() - 1
            m_end = _match_brace_end(masked, m_open)
            if m_end > end_pos:
                continue
            qname = f"{name}.{mname}"
            symbols.append(
                ExtractedSymbol(
                    name=mname,
                    qualified_name=qname,
                    kind="method",
                    line_start=_line_of(masked, brace_pos + 1 + mm.start()),
                    line_end=_line_of(masked, m_end),
                    container=name,
                    signature=_clip_sig(source[brace_pos + 1 + mm.start() : m_open]),
                )
            )
            calls.extend(_extract_calls_masked(masked[m_open + 1 : m_end], qname, name, "java"))

    return ExtractedFile(
        rel_path=rel_path,
        language="java",
        symbols=tuple(symbols),
        imports=tuple(imports),
        calls=tuple(calls),
        parse_error=False,
        backend="masked_structural",
    )


def _extract_c_cpp(rel_path: str, language: str, source: str, masked: str) -> ExtractedFile:
    symbols: list[ExtractedSymbol] = []
    imports: list[ExtractedImport] = []
    calls: list[ExtractedCall] = []

    for m in _C_INCLUDE_RE.finditer(source):
        spec = m.group("spec")
        imports.append(ExtractedImport(raw=spec, target_stem=_stem_from_path_spec(spec), is_relative=True))

    for m in _CPP_CLASS_RE.finditer(masked):
        name = m.group("name")
        brace_pos = m.end() - 1
        end_pos = _match_brace_end(masked, brace_pos)
        bases: tuple[str, ...] = ()
        if m.group("bases"):
            cleaned = re.sub(r"\b(?:public|private|protected|virtual)\b", "", m.group("bases"))
            bases = _split_type_list(cleaned)
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=name,
                kind="class",
                line_start=_line_of(masked, m.start()),
                line_end=_line_of(masked, end_pos),
                signature=_clip_sig(source[m.start() : brace_pos]),
                bases=bases,
            )
        )

    for m in _C_FUNC_RE.finditer(masked):
        raw_name = m.group("name")
        if raw_name.lower() in _KEYWORDS:
            continue
        brace_pos = m.end() - 1
        end_pos = _match_brace_end(masked, brace_pos)
        if "::" in raw_name:
            container, name = raw_name.rsplit("::", 1)
            qname = f"{container}.{name}"
            kind = "method"
        else:
            container = None
            name = raw_name
            qname = raw_name
            kind = "function"
        symbols.append(
            ExtractedSymbol(
                name=name,
                qualified_name=qname,
                kind=kind,
                line_start=_line_of(masked, m.start()),
                line_end=_line_of(masked, end_pos),
                container=container,
                signature=_clip_sig(source[m.start() : brace_pos]),
            )
        )
        calls.extend(_extract_calls_masked(masked[brace_pos + 1 : end_pos], qname, container, language))

    return ExtractedFile(
        rel_path=rel_path,
        language=language,
        symbols=tuple(symbols),
        imports=tuple(imports),
        calls=tuple(calls),
        parse_error=False,
        backend="masked_structural",
    )


class MaskedStructuralExtractor:
    """Zero-dependency multi-language extractor layered on `engine.scan.mask`."""

    name = "masked_structural"
    _SUPPORTED: frozenset[str] = frozenset({"typescript", "javascript", "rust", "go", "java", "c", "cpp"})

    def supports(self, language: str) -> bool:
        return language in self._SUPPORTED

    def extract(self, rel_path: str, language: str, source: str) -> ExtractedFile:
        _, dot_ext = os.path.splitext(rel_path)
        ext = dot_ext.lstrip(".").lower()
        masked = mask(source, ext, strings=True)
        if language in ("typescript", "javascript"):
            return _extract_js_ts(rel_path, language, source, masked)
        if language == "rust":
            return _extract_rust(rel_path, source, masked)
        if language == "go":
            return _extract_go(rel_path, source, masked)
        if language == "java":
            return _extract_java(rel_path, source, masked)
        if language in ("c", "cpp"):
            return _extract_c_cpp(rel_path, language, source, masked)
        return ExtractedFile(rel_path=rel_path, language=language, backend=self.name)


class ExtractorRegistry:
    """Ordered registry of extractors; first matching backend wins."""

    def __init__(self, backends: list[CodeExtractor] | None = None) -> None:
        self._backends: list[CodeExtractor] = (
            list(backends)
            if backends is not None
            else [PythonAstExtractor(), MaskedStructuralExtractor()]
        )

    def register(self, backend: CodeExtractor, *, prepend: bool = True) -> None:
        """Register an optional extractor backend (e.g. a future tree-sitter adapter)."""
        if prepend:
            self._backends.insert(0, backend)
        else:
            self._backends.append(backend)

    def extract(self, rel_path: str, source: str, language: str | None = None) -> ExtractedFile | None:
        lang = language or language_for_path(rel_path)
        if lang is None:
            return None
        for backend in self._backends:
            if backend.supports(lang):
                return backend.extract(rel_path, lang, source)
        return None


DEFAULT_REGISTRY = ExtractorRegistry()
