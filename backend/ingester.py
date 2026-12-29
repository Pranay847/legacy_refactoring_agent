import ast
import os
import re
import csv
import json
import argparse
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

@dataclass
class FunctionNode:
    module: str          # e.g. "app.billing.views"
    name: str            # e.g. "calculate_invoice", or "Invoice.total" for a method
    qualified: str       # module + "." + name
    lineno: int
    calls: list[str] = field(default_factory=list)

@dataclass
class ModuleSymbols:
    """The names a Python module defines or imports, used to link calls to them."""
    functions: set[str] = field(default_factory=set)                  # "outer", "outer.inner"
    methods: dict[str, dict[str, str]] = field(default_factory=dict)  # class -> {method: qualified}
    imports: dict[str, list[str]] = field(default_factory=dict)       # local name -> dotted targets

class CallGraphVisitor(ast.NodeVisitor):
    """
    Walks a module's AST and records every function definition
    together with the functions it calls.
    """

    def __init__(self, module_name: str, is_package: bool = False):
        self.module_name = module_name
        self.is_package = is_package
        self.functions: list[FunctionNode] = []
        self.symbols = ModuleSymbols()
        self._scope_stack: list[FunctionNode] = []
        self._path: list[str] = []  # names of the enclosing classes and functions
        self._own_methods: dict[str, str] = {}  # methods of the class being visited
        self._in_class_body = False

    def _current_scope(self) -> Optional[FunctionNode]:
        return self._scope_stack[-1] if self._scope_stack else None

    def _resolve_call(self, node: ast.Call) -> Optional[str]:
        """
        Try to turn a Call node into a readable name.
        Handles:
        - bare calls:        foo()          -> "foo"
        - attribute calls:   obj.bar()      -> "obj.bar"
        - chained:           a.b.c()        -> "a.b.c"
        - on an expression:  foo().bar()    -> ".bar"
        """
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            parts = []
            cur = func
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            parts.append(cur.id if isinstance(cur, ast.Name) else "")
            return ".".join(reversed(parts))
        return None

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            # "import a.b" binds "a"; "import a.b as x" binds "x" to a.b
            local = alias.asname or alias.name.split(".")[0]
            target = alias.name if alias.asname else local
            self.symbols.imports.setdefault(local, []).append(target)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        source = [node.module] if node.module else []
        if node.level:  # relative: one dot is this package, each extra dot its parent
            package = self.module_name.split(".")
            drop = node.level - 1 if self.is_package else node.level
            source = package[:len(package) - drop] + source
        for alias in node.names:
            if alias.name == "*":
                self.symbols.imports.setdefault("*", []).append(".".join(source))
            else:
                self.symbols.imports.setdefault(alias.asname or alias.name, []).append(
                    ".".join(source + [alias.name])
                )

    def visit_ClassDef(self, node: ast.ClassDef):
        self._path.append(node.name)
        methods = {
            item.name: ".".join([self.module_name, *self._path, item.name]) for item in node.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.symbols.methods[node.name] = methods

        outer = self._own_methods, self._in_class_body
        self._own_methods, self._in_class_body = methods, True
        self.generic_visit(node)
        self._own_methods, self._in_class_body = outer
        self._path.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._path.append(node.name)
        qualified_name = ".".join(self._path)

        fn = FunctionNode(
            module=self.module_name,
            name=qualified_name,
            qualified=f"{self.module_name}.{qualified_name}",
            lineno=node.lineno,
        )
        self.functions.append(fn)
        # A bare save() never means a method, so methods are tracked separately.
        in_class_body, self._in_class_body = self._in_class_body, False
        if not in_class_body:
            self.symbols.functions.add(qualified_name)

        self._scope_stack.append(fn)
        self.generic_visit(node)
        self._scope_stack.pop()
        self._in_class_body = in_class_body
        self._path.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call):
        scope = self._current_scope()
        if scope:
            callee = self._resolve_call(node)
            if callee and callee.startswith(("self.", "cls.")):
                callee = self._own_methods.get(callee.partition(".")[2], callee)
            if callee:
                scope.calls.append(callee)
        self.generic_visit(node)

def module_name_from_path(repo_root: Path, file_path: Path) -> str:
    """Convert /repo/app/billing/views.py  ->  app.billing.views"""
    rel = file_path.relative_to(repo_root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else file_path.stem

def parse_python_file(repo_root: Path, file_path: Path) -> CallGraphVisitor:
    """Return a visitor holding the file's functions and symbols (empty on a syntax error)."""
    visitor = CallGraphVisitor(
        module_name_from_path(repo_root, file_path),
        is_package=file_path.stem == "__init__",
    )
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
        visitor.visit(ast.parse(source, filename=str(file_path)))
    except SyntaxError as e:
        print(f"  [WARN] Syntax error in {file_path}: {e}")
    return visitor


def scan_file(repo_root: Path, file_path: Path) -> list[FunctionNode]:
    return parse_python_file(repo_root, file_path).functions


# ---------------------------------------------------------------------------
# Linking calls to the functions they reach
# ---------------------------------------------------------------------------
# A scan records calls as written ("subtotal", "cart.checkout"), while functions
# are identified by qualified name ("billing.subtotal"). Unless the two are
# matched up, no function in the repo is ever connected to another one.
# Calls that cannot be matched with confidence keep their written name.

def link_python_calls(functions: list[FunctionNode], symbols: dict[str, ModuleSymbols]) -> None:
    for fn in functions:
        fn.calls = [_find_callee(fn, callee, symbols) or callee for callee in fn.calls]


def _find_callee(fn: FunctionNode, callee: str, symbols: dict[str, ModuleSymbols]) -> Optional[str]:
    """Find the function a call reaches from inside fn, following Python's name lookup."""
    module = symbols[fn.module]

    # Nested functions first, then the module's own functions.
    scopes = fn.name.split(".")
    for depth in range(len(scopes), -1, -1):
        name = ".".join(scopes[:depth] + [callee])
        if name in module.functions:
            return f"{fn.module}.{name}"

    head, _, rest = callee.partition(".")
    if rest in module.methods.get(head, {}):  # Invoice.create()
        return module.methods[head][rest]

    targets = [f"{target}.{rest}" if rest else target for target in module.imports.get(head, [])]
    targets += [f"{source}.{callee}" for source in module.imports.get("*", [])]
    for target in targets:
        found = _find_import(target, fn.module, symbols)
        if found:
            return found
    return None


def _find_import(target: str, module: str, symbols: dict[str, ModuleSymbols],
                 seen: frozenset = frozenset()) -> Optional[str]:
    """
    Find the function an import target such as "orders.cart.checkout" names.

    Absolute imports start from a folder on Python's path, which a scan cannot
    see (uploads also arrive inside an extra project folder). So try each folder
    above the importing module as that starting point, nearest first.
    """
    folders = module.split(".")[:-1]
    for depth in range(len(folders), -1, -1):
        candidate = ".".join(folders[:depth] + [target])
        owner, _, name = candidate.rpartition(".")

        if owner in symbols:
            if name in symbols[owner].functions:
                return candidate
            # The owner may itself import it, as a package's __init__.py often does.
            if candidate not in seen:
                imports = symbols[owner].imports
                for source in imports.get(name, []) + [f"{s}.{name}" for s in imports.get("*", [])]:
                    found = _find_import(source, owner, symbols, seen | {candidate})
                    if found:
                        return found

        owner_module, _, class_name = owner.rpartition(".")
        if owner_module in symbols:
            method = symbols[owner_module].methods.get(class_name, {}).get(name)
            if method:
                return method
    return None


def link_generic_calls(functions: list[FunctionNode]) -> None:
    """
    Link calls in languages scanned by regex, where imports are not known: to the
    function of that name in the same file, or else to the only one in the repo.
    """
    by_name: dict[str, set[str]] = {}
    for fn in functions:
        by_name.setdefault(fn.name, set()).add(fn.qualified)

    for fn in functions:
        for i, callee in enumerate(fn.calls):
            matches = by_name.get(callee, set())
            same_file = f"{fn.module}.{callee}"
            if same_file in matches:
                fn.calls[i] = same_file
            elif len(matches) == 1:
                fn.calls[i] = next(iter(matches))


# ---------------------------------------------------------------------------
# Multi-language support via regex-based scanning
# ---------------------------------------------------------------------------

# Map file extensions to language identifiers
EXTENSION_TO_LANG: dict[str, str] = {
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".java": "java",
    ".go": "go",
    ".rs": "rust",
    ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".kt": "kotlin", ".kts": "kotlin",
    ".swift": "swift",
    ".scala": "scala",
    ".dart": "dart",
    ".lua": "lua",
    ".r": "r", ".R": "r",
}

# Regex patterns for function definitions per language
FUNC_DEF_PATTERNS: dict[str, list[re.Pattern]] = {
    "javascript": [
        re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+(?P<name>\w+)\s*\(", re.MULTILINE),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name>\w+)\s*=\s*(?:async\s+)?\(", re.MULTILINE),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name>\w+)\s*=\s*(?:async\s+)?(?:\w+\s*)?\s*=>\s*", re.MULTILINE),
        re.compile(r"^\s*(?P<name>\w+)\s*\([\w\s,:.?=\[\]]*\)\s*\{", re.MULTILINE),
    ],
    "typescript": [
        re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+(?P<name>\w+)\s*[<(]", re.MULTILINE),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name>\w+)\s*(?::\s*\w[\w<>\[\],\s|]*\s*)?=\s*(?:async\s+)?\(", re.MULTILINE),
        re.compile(r"^\s*(?:public|private|protected|static|async|\s)*\s+(?P<name>\w+)\s*\([\w\s,:.?=<>\[\]|]*\)\s*(?::\s*\w[\w<>\[\],\s|]*)?\s*\{", re.MULTILINE),
    ],
    "java": [
        re.compile(r"^\s*(?:public|private|protected|static|final|abstract|synchronized|native|\s)*\s+\w[\w<>\[\],\s]*\s+(?P<name>\w+)\s*\(", re.MULTILINE),
    ],
    "go": [
        re.compile(r"^\s*func\s+(?:\(\s*\w+\s+\*?\w+\s*\)\s+)?(?P<name>\w+)\s*\(", re.MULTILINE),
    ],
    "rust": [
        re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+(?P<name>\w+)\s*[<(]", re.MULTILINE),
    ],
    "c": [
        re.compile(r"^\s*(?:static\s+)?(?:inline\s+)?(?:const\s+)?\w[\w\s\*]*\s+(?P<name>\w+)\s*\([^;]*\)\s*\{", re.MULTILINE),
    ],
    "cpp": [
        re.compile(r"^\s*(?:static\s+)?(?:inline\s+)?(?:virtual\s+)?(?:const\s+)?\w[\w\s\*:&<>]*\s+(?P<name>\w+)\s*\([^;]*\)\s*(?:const\s*)?(?:override\s*)?\{", re.MULTILINE),
    ],
    "csharp": [
        re.compile(r"^\s*(?:public|private|protected|internal|static|async|virtual|override|abstract|\s)*\s+\w[\w<>\[\],\s\?]*\s+(?P<name>\w+)\s*\(", re.MULTILINE),
    ],
    "ruby": [
        re.compile(r"^\s*def\s+(?:self\.)?(?P<name>\w+[?!]?)", re.MULTILINE),
    ],
    "php": [
        re.compile(r"^\s*(?:public|private|protected|static|\s)*\s*function\s+(?P<name>\w+)\s*\(", re.MULTILINE),
    ],
    "kotlin": [
        re.compile(r"^\s*(?:public|private|protected|internal|open|override|suspend|\s)*\s*fun\s+(?P<name>\w+)\s*[<(]", re.MULTILINE),
    ],
    "swift": [
        re.compile(r"^\s*(?:public|private|internal|open|static|class|override|\s)*\s*func\s+(?P<name>\w+)\s*[<(]", re.MULTILINE),
    ],
    "scala": [
        re.compile(r"^\s*(?:private|protected|override|\s)*\s*def\s+(?P<name>\w+)\s*[(\[]", re.MULTILINE),
    ],
    "dart": [
        re.compile(r"^\s*(?:static\s+)?(?:Future\s*<[\w<>]*>\s+)?(?:\w+\s+)?(?P<name>\w+)\s*\(", re.MULTILINE),
    ],
    "lua": [
        re.compile(r"^\s*(?:local\s+)?function\s+(?:[\w.:]*)\.?(?P<name>\w+)\s*\(", re.MULTILINE),
    ],
    "r": [
        re.compile(r"^\s*(?P<name>\w+)\s*<-\s*function\s*\(", re.MULTILINE),
    ],
}

# Generic call pattern: identifier followed by opening paren
CALL_PATTERN = re.compile(r"(?<!\w)(?P<name>\w+)\s*\(")

# Keywords to exclude from function call detection per language
LANG_KEYWORDS: dict[str, set[str]] = {
    "javascript": {"if", "else", "for", "while", "switch", "case", "return", "new", "typeof",
                   "instanceof", "delete", "void", "throw", "catch", "import", "export", "from",
                   "class", "extends", "super", "yield", "await", "try", "finally"},
    "typescript": {"if", "else", "for", "while", "switch", "case", "return", "new", "typeof",
                   "instanceof", "delete", "void", "throw", "catch", "import", "export", "from",
                   "class", "extends", "super", "yield", "await", "try", "finally", "type",
                   "interface", "enum", "namespace", "as", "keyof"},
    "java": {"if", "else", "for", "while", "switch", "case", "return", "new", "throw",
             "catch", "import", "class", "extends", "implements", "try", "finally",
             "package", "instanceof", "super", "this", "assert"},
    "go": {"if", "else", "for", "switch", "case", "return", "go", "defer", "select",
           "range", "import", "package", "type", "struct", "interface", "map", "chan"},
    "rust": {"if", "else", "for", "while", "loop", "match", "return", "use", "mod",
             "pub", "fn", "let", "mut", "impl", "struct", "enum", "trait", "type",
             "where", "async", "await", "move", "unsafe", "extern"},
    "c": {"if", "else", "for", "while", "switch", "case", "return", "sizeof",
          "typedef", "struct", "enum", "union", "goto", "break", "continue"},
    "cpp": {"if", "else", "for", "while", "switch", "case", "return", "sizeof",
            "typedef", "struct", "enum", "union", "goto", "break", "continue",
            "class", "template", "namespace", "new", "delete", "throw", "catch",
            "try", "dynamic_cast", "static_cast", "reinterpret_cast", "const_cast"},
    "csharp": {"if", "else", "for", "foreach", "while", "switch", "case", "return",
               "new", "throw", "catch", "try", "finally", "class", "struct", "enum",
               "interface", "namespace", "using", "typeof", "sizeof", "is", "as",
               "await", "async", "yield", "lock"},
    "ruby": {"if", "elsif", "else", "unless", "while", "until", "for", "do", "return",
             "class", "module", "begin", "rescue", "ensure", "raise", "yield", "require",
             "include", "extend", "attr_reader", "attr_writer", "attr_accessor"},
    "php": {"if", "else", "elseif", "for", "foreach", "while", "switch", "case", "return",
            "new", "throw", "catch", "try", "finally", "class", "interface", "trait",
            "namespace", "use", "echo", "print", "include", "require", "isset", "unset",
            "empty", "array", "list"},
    "kotlin": {"if", "else", "for", "while", "when", "return", "throw", "try", "catch",
               "finally", "class", "object", "interface", "fun", "val", "var", "import",
               "package", "is", "as", "in", "super", "this"},
    "swift": {"if", "else", "for", "while", "switch", "case", "return", "throw", "try",
              "catch", "class", "struct", "enum", "protocol", "import", "guard", "defer",
              "repeat", "break", "continue", "where", "is", "as", "super", "self"},
    "scala": {"if", "else", "for", "while", "match", "case", "return", "throw", "try",
              "catch", "finally", "class", "object", "trait", "import", "package",
              "new", "yield", "super", "this", "type", "val", "var", "def"},
    "dart": {"if", "else", "for", "while", "switch", "case", "return", "throw", "try",
             "catch", "finally", "class", "extends", "implements", "import", "new",
             "await", "async", "yield", "super", "this", "is", "as"},
    "lua": {"if", "then", "else", "elseif", "end", "for", "while", "do", "repeat",
            "until", "return", "local", "function", "require", "type", "pairs", "ipairs",
            "next", "select", "unpack", "error", "pcall", "xpcall"},
    "r": {"if", "else", "for", "while", "repeat", "return", "function", "library",
          "require", "source", "print", "cat", "paste", "class", "is", "as"},
}


def scan_file_generic(repo_root: Path, file_path: Path, lang: str) -> list[FunctionNode]:
    """Scan a non-Python source file using regex patterns."""
    module = module_name_from_path(repo_root, file_path)
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        print(f"  [WARN] Could not read {file_path}: {e}")
        return []

    lines = source.split("\n")
    patterns = FUNC_DEF_PATTERNS.get(lang, [])
    keywords = LANG_KEYWORDS.get(lang, set())

    # Find all function definitions
    functions: list[FunctionNode] = []

    for pattern in patterns:
        for match in pattern.finditer(source):
            name = match.group("name")
            if name in keywords or name.startswith("__"):
                continue
            lineno = source[:match.start()].count("\n") + 1
            fn = FunctionNode(
                module=module,
                name=name,
                qualified=f"{module}.{name}",
                lineno=lineno,
            )
            functions.append(fn)

    # Deduplicate by (name, lineno)
    seen = set()
    unique_functions = []
    for fn in functions:
        key = (fn.name, fn.lineno)
        if key not in seen:
            seen.add(key)
            unique_functions.append(fn)
    functions = unique_functions

    # Sort by line number
    functions.sort(key=lambda f: f.lineno)

    # Assign line ranges for call extraction
    func_ranges: list[tuple[int, int, FunctionNode]] = []
    for i, fn in enumerate(functions):
        start = fn.lineno
        end = functions[i + 1].lineno - 1 if i + 1 < len(functions) else len(lines)
        func_ranges.append((start, end, fn))

    # Extract calls within each function body
    for start, end, fn in func_ranges:
        body = "\n".join(lines[start:end])
        for call_match in CALL_PATTERN.finditer(body):
            callee = call_match.group("name")
            if callee not in keywords and callee != fn.name:
                fn.calls.append(callee)

    return functions


SUPPORTED_EXTENSIONS = {".py"} | set(EXTENSION_TO_LANG.keys())

SKIP_DIRS = {"__pycache__", ".venv", "venv", "env", "node_modules", ".git",
             "migrations", ".next", "dist", "build", ".tox", ".mypy_cache",
             ".pytest_cache", "vendor", "target", "bin", "obj", ".gradle",
             "site-packages", ".eggs", "egg-info"}


def scan_repo(repo_root: str) -> list[FunctionNode]:
    root = Path(repo_root).resolve()
    all_functions: list[FunctionNode] = []

    # Collect all supported source files
    source_files: list[tuple[Path, str]] = []  # (path, ext)
    for f in sorted(root.rglob("*")):
        if not f.is_file():
            continue
        if any(part in SKIP_DIRS for part in f.parts):
            continue
        ext = f.suffix.lower()
        if ext in SUPPORTED_EXTENSIONS:
            source_files.append((f, ext))

    # Group by language for summary
    lang_counts: dict[str, int] = {}
    for _, ext in source_files:
        lang = EXTENSION_TO_LANG.get(ext, "python") if ext != ".py" else "python"
        lang_counts[lang] = lang_counts.get(lang, 0) + 1

    total = len(source_files)
    breakdown = ", ".join(f"{count} {lang}" for lang, count in sorted(lang_counts.items()))
    print(f"Found {total} source files under {root} ({breakdown})\n")

    python_functions: list[FunctionNode] = []
    generic_functions: list[FunctionNode] = []
    symbols: dict[str, ModuleSymbols] = {}
    for file_path, ext in source_files:
        if ext == ".py":
            visitor = parse_python_file(root, file_path)
            symbols[visitor.module_name] = visitor.symbols
            fns = visitor.functions
            python_functions.extend(fns)
        else:
            lang = EXTENSION_TO_LANG[ext]
            fns = scan_file_generic(root, file_path, lang)
            generic_functions.extend(fns)
        all_functions.extend(fns)

    link_python_calls(python_functions, symbols)
    link_generic_calls(generic_functions)
    return all_functions

def write_edges_csv(functions: list[FunctionNode], output_path: str):
    """
    edges.csv schema:
        caller_module, caller_function, callee_function, callee_module
    One row per (caller -> callee) edge. callee_module is "external" for
    functions that are not defined in the scanned repo.
    """
    modules = {fn.qualified: fn.module for fn in functions}
    rows_written = 0
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["caller_module", "caller_function", "callee_function", "callee_module"])
        for fn in functions:
            for callee in fn.calls:
                writer.writerow([fn.module, fn.qualified, callee, modules.get(callee, "external")])
                rows_written += 1
    print(f"edges.csv  -> {rows_written} edges written to {output_path}")


def write_nodes_csv(functions: list[FunctionNode], output_path: str):
    """
    nodes.csv schema:
        module, function, qualified_name, lineno, call_count
    One row per function definition.
    """
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["module", "function", "qualified_name", "lineno", "call_count"])
        for fn in functions:
            writer.writerow([fn.module, fn.name, fn.qualified, fn.lineno, len(fn.calls)])
    print(f"nodes.csv  -> {len(functions)} nodes written to {output_path}")


def write_graph_json(functions: list[FunctionNode], output_path: str):
    """
    graph.json - full adjacency list, handy for quick D3 / vis debugging.
    """
    graph = {
        fn.qualified: {
            "module": fn.module,
            "lineno": fn.lineno,
            "calls": fn.calls,
        }
        for fn in functions
    }
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(graph, f, indent=2)
    print(f"graph.json -> {len(graph)} nodes written to {output_path}")

def print_summary(functions: list[FunctionNode]):
    total_edges = sum(len(fn.calls) for fn in functions)
    modules = {fn.module for fn in functions}

    top = sorted(functions, key=lambda fn: len(fn.calls), reverse=True)[:10]

    print("\n" + "=" * 55)
    print("  CALL GRAPH SUMMARY")
    print("=" * 55)
    print(f"  Modules scanned  : {len(modules)}")
    print(f"  Functions found  : {len(functions)}")
    print(f"  Call edges       : {total_edges}")
    print(f"  Avg calls/fn     : {total_edges / max(len(functions), 1):.1f}")
    print()
    print("  Top 10 callers (most outgoing calls):")
    for fn in top:
        print(f"    {fn.qualified:<55} -> {len(fn.calls)} calls")
    print("=" * 55 + "\n")

def main():
    parser = argparse.ArgumentParser(
        description="Phase 1: Build a call-graph from a source codebase."
    )
    parser.add_argument("repo", help="Path to the repository root")
    parser.add_argument("--output-dir", default=".", help="Directory for output files (default: cwd)")
    parser.add_argument("--json", action="store_true", help="Also emit graph.json")
    args = parser.parse_args()

    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)

    print(f"\nScanning: {args.repo}")
    functions = scan_repo(args.repo)

    write_edges_csv(functions, str(out / "edges.csv"))
    write_nodes_csv(functions, str(out / "nodes.csv"))
    if args.json:
        write_graph_json(functions, str(out / "graph.json"))

    print_summary(functions)
