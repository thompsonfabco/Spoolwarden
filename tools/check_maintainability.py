#!/usr/bin/env python3
"""Advisory codebase maintainability & readability scanner for Spoolwarden.

Scans Python, JavaScript, Kotlin, and C/C++ source files under the repository
root, reporting file/function LOC against advisory thresholds, Python nesting
and docstring coverage, inline magic literals, and non-Python comment density.
Always exits 0 (advisory report, never a blocking gate).
"""
from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import tokenize
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

FILE_LOC_TARGET = 500  # advisory target max lines per source file
FILE_LOC_FLAG = 750  # advisory flag threshold for oversized files
FUNC_LOC_TARGET = 60  # advisory target max lines per function/method
FUNC_LOC_FLAG = 100  # advisory flag threshold for oversized functions

SUPPORTED_EXTENSIONS = frozenset({".py", ".js", ".kt", ".cpp", ".h"})  # default scanned file extensions

# Directory names excluded from repository walks.
SKIP_DIR_NAMES = frozenset({
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "build",
    ".gradle",
    "__pycache__",
    "_vendor",
    "segno",
})

# Vendored or generated bundle filenames excluded from maintainability scans.
SKIP_FILE_NAMES = frozenset({
    "strings.js",
    "esptool.bundle.js",
    "hls.min.js",
})

# Generated or synced asset path prefix excluded from variable-comment checks.
GENERATED_SYNCED_PREFIX = "server/spoolwarden/shared_static/"

# Generated or synced filenames excluded from variable-comment checks.
GENERATED_SYNCED_FILENAMES = frozenset({
    "strings.js",
    "tokens.css",
    "tokens.js",
    "theme-init.js",
    "SpoolwardenTokens.kt",
    "SecurityTable.kt",
    "Tokens.kt",
    "Strings.kt",
    "esptool.bundle.js",
    "hls.min.js",
})

# Relative path prefixes treated as test suites (excluded unless --include-tests is passed).
TEST_DIR_PREFIXES = (
    "tests/",
    "server/tests/",
    "android/app/src/test/",
    "android/app/src/androidTest/",
    "pc-sync/tests/",
    "reader/tests/",
    "station/tests/",
    "printer-pack/tests/",
)

ROLE_LITERALS = frozenset({"administrator", "operator", "viewer", "sync"})  # RBAC role strings tracked as magic literals
OCTAL_MODE_RE = re.compile(r"^0[oO][0-7]{3,4}$")  # matches inline octal file/dir permission literals
DUNDER_NAME_RE = re.compile(r"^__\w+__$")  # matches Python dunder attributes such as __all__ or __slots__

# Linter/formatter pragma directives that do not count as variable purpose comments.
_PRAGMA_DIRECTIVE_RE = re.compile(
    r"""
    (?:
        noqa(?:\s*:\s*[A-Za-z0-9_-]+(?:\s*,\s*[A-Za-z0-9_-]+)*)? |
        type\s*:\s*ignore(?:\[[^\]]*\])? |
        pragma\s*:\s*no\s+cover |
        fmt\s*:\s*\w+ |
        pylint\s*:\s*[\w=-]+(?:\s*,\s*[\w=-]+)* |
        eslint-disable(?:-next-line|-line)?(?:\s+[A-Za-z0-9_/@-]+(?:\s*,\s*[A-Za-z0-9_/@-]+)*)? |
        noinspection(?:\s+[A-Za-z0-9_,]+)? |
        @?Suppress(?:Warnings)?(?:\([^)]*\)|\s*:\s*[A-Za-z0-9_,-]+)? |
        clang-format\s+(?:off|on)
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Keywords that look like function calls in brace languages but are control/type constructs.
CONTROL_KEYWORDS = frozenset({
    "if",
    "else",
    "for",
    "while",
    "switch",
    "catch",
    "try",
    "finally",
    "with",
    "do",
    "when",
    "synchronized",
    "namespace",
    "class",
    "struct",
    "enum",
    "union",
    "interface",
    "object",
    "return",
    "sizeof",
    "decltype",
})

# Matches top-level or exported JS function declarations.
JS_FUNC_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("
)
# Matches JS arrow function assignments.
JS_ARROW_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
)
# Matches JS function expression assignments.
JS_ASSIGN_FUNC_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?function\b"
)
# Matches JS class/object method headers.
JS_METHOD_RE = re.compile(
    r"^(?:static\s+)?(?:async\s+)?(?:get\s+|set\s+)?([A-Za-z_$][\w$]*)\s*\([^;]*\)\s*\{"
)
# Matches top-level JS variable declarations.
JS_VAR_DECL_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\b"
)
# Matches Kotlin function headers with optional modifiers and receiver types.
KT_FUNC_RE = re.compile(
    r"^(?:(?:public|private|internal|protected|override|open|final|abstract|suspend|inline|tailrec|operator|infix|external)\s+)*"
    r"fun\s+(?:<[^>]+>\s*)?(?:[A-Za-z_][\w.<>?]*\.)?([A-Za-z_][\w]*)\s*\("
)
# Matches Kotlin val/var property or primary-constructor field declarations.
KT_VAR_DECL_RE = re.compile(
    r"^(?:(?:private|public|internal|protected|override|const|lateinit|open|final|abstract|actual|expect)\s+)*"
    r"(?:val|var)\s+([A-Za-z_]\w*)\b"
)
# Matches Kotlin class, interface, or object declarations for scope classification.
KT_CLASS_HEADER_RE = re.compile(r"\b(?:class|interface|object)\b")
# Matches Kotlin anonymous object expressions (object : SuperType).
KT_OBJECT_EXPR_RE = re.compile(r"\bobject\s*:")
# Matches Kotlin primary-constructor class headers on a single line.
KT_CLASS_PRIMARY_CTOR_RE = re.compile(
    r"^(?:(?:data|value|inline|inner|sealed|open|abstract|enum|annotation|private|public|internal|protected|actual|expect)\s+)*"
    r"class\s+[A-Za-z_]\w*(?:<[^>]*>)?\s*(?:(?:private|public|internal|protected)\s+constructor\s*)?\("
)
# Matches C/C++ function/method definitions, including attached pointer/ref returns and member initializers.
CPP_FUNC_RE = re.compile(
    r"^(?:[\w:<>*&\s~]+?[\s*&]+)?([A-Za-z_~][\w:]*(?:::[A-Za-z_~][\w]*)?)\s*\([^;]*\)"
    r"(?:\s*(?:const|noexcept|override|final|volatile))*(?:\s*:\s*[^;{]+)?\s*\{"
)
# Matches C/C++ type definitions/forward declarations (enum, struct, class, union).
CPP_TYPE_DEF_RE = re.compile(
    r"^(?:typedef\s+)?(?:enum(?:\s+(?:class|struct))?|struct|class|union)\b"
)
# Matches JS ASI statement boundary keywords during multi-line variable/arrow lookahead.
_JS_ASI_BOUNDARY_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var|function|class|import)\b"
)
# Matches C/C++ namespace declarations for scope classification.
CPP_NAMESPACE_RE = re.compile(r"\bnamespace\b")
# Matches C/C++ struct, class, or union declarations for scope classification.
CPP_STRUCT_RE = re.compile(r"\b(?:struct|class|union)\b")
# Matches C/C++ #define object-like constant macros with a replacement value.
CPP_DEFINE_RE = re.compile(r"^#\s*define\s+([A-Za-z_]\w*)\s+\S+")
# Matches C/C++ #ifndef directives used to detect header include guards.
CPP_IFNDEF_RE = re.compile(r"^#\s*ifndef\s+([A-Za-z_]\w*)\b")
# Matches C/C++ non-variable statements or forward declarations to exclude from field checks.
CPP_NON_VAR_DECL_RE = re.compile(
    r"^(?:(?:typedef|using|namespace|friend|return|break|continue|goto|template|static_assert)\b"
    r"|(?:public|private|protected)\s*:"
    r"|(?:struct|class|enum|union)\s+[A-Za-z_]\w*\s*;)"
)


@dataclass
class FunctionMetric:
    """LOC and nesting metric for a single function or method."""

    name: str  # qualified function or method name
    start_line: int  # 1-based opening line number
    end_line: int  # 1-based closing line number
    loc: int  # total line span of the function
    nested_closures: int = 0  # count of nested def/async def inside this function


@dataclass
class MagicLiteralCounts:
    """Counts of inline magic literals detected in a Python file."""

    timeout_numbers: int = 0  # hardcoded timeout=<number> keyword args
    kb_multiplies: int = 0  # hardcoded <N> * 1024 byte-size expressions
    octal_modes: int = 0  # inline 0o... file/directory permission modes
    role_strings: int = 0  # inline RBAC role string literals

    @property
    def total(self) -> int:
        return (
            self.timeout_numbers
            + self.kb_multiplies
            + self.octal_modes
            + self.role_strings
        )


@dataclass
class VarDeclIssue:
    """Uncommented module, class, or struct variable/field declaration."""

    name: str  # declared identifier name
    line: int  # 1-based source line number
    kind: str  # declaration scope: "module", "class", "struct", or "define"


@dataclass
class FileReport:
    """Maintainability metrics collected for a single source file."""

    path: str  # repository-relative POSIX file path
    language: str  # detected language ("python", "javascript", "kotlin", "cpp")
    loc: int  # total line count in file
    comment_lines: int = 0  # count of comment-only lines (non-Python files)
    functions: list[FunctionMetric] = field(default_factory=list)  # measured functions/methods
    max_func_loc: int = 0  # maximum LOC among functions in this file
    max_nested_closures: int = 0  # maximum nested closure count in this file
    module_docstring: bool | None = None  # whether Python module has a docstring
    top_level_funcs: int = 0  # count of top-level Python functions
    top_level_funcs_with_docstring: int = 0  # count of top-level Python functions with docstrings
    magic_literals: MagicLiteralCounts = field(default_factory=MagicLiteralCounts)  # inline magic literal counts
    uncommented_var_decls: list[VarDeclIssue] = field(default_factory=list)  # missing variable purpose comments
    var_decls_total: int = 0  # total checked module/class/struct variable declarations
    parse_error: str | None = None  # Python syntax error message if parsing failed

    @property
    def file_status(self) -> str:
        return classify_loc(self.loc, FILE_LOC_TARGET, FILE_LOC_FLAG)

    @property
    def docstring_coverage_pct(self) -> float | None:
        if self.module_docstring is None:
            return None
        total = 1 + self.top_level_funcs
        covered = (1 if self.module_docstring else 0) + self.top_level_funcs_with_docstring
        return round((covered / total) * 100.0, 1)


def classify_loc(value: int, target: int, flag: int) -> str:
    """Classify a LOC measurement as ok, warn, or flag."""
    if value > flag:
        return "flag"
    if value > target:
        return "warn"
    return "ok"


def _is_generated_or_synced_path(rel_path: Path) -> bool:
    """Return True if the relative path is a generated or synced asset."""
    if rel_path.name in GENERATED_SYNCED_FILENAMES:
        return True
    return rel_path.as_posix().startswith(GENERATED_SYNCED_PREFIX)


def should_skip_path(rel_path: Path, include_tests: bool) -> bool:
    """Return True if the relative path matches an excluded directory, file, or test root."""
    if rel_path.name in SKIP_FILE_NAMES:
        return True
    if any(part in SKIP_DIR_NAMES for part in rel_path.parts[:-1]):
        return True
    if not include_tests:
        rel_posix = rel_path.as_posix()
        for prefix in TEST_DIR_PREFIXES:
            if rel_posix.startswith(prefix):
                return True
    return False


def _has_explanatory_comment(comment_text: str) -> bool:
    """Return True if comment_text contains real explanatory text beyond pragma directives."""
    stripped_lines: list[str] = []
    for raw_line in comment_text.splitlines():
        segment = raw_line.strip()
        segment = segment.replace("/*", " ").replace("*/", " ")
        segment = re.sub(r"^(?://|#|\*+)+\s*", "", segment)
        segment = re.sub(r"\s*(?://|#)\s*", " ", segment)
        if segment:
            stripped_lines.append(segment)
    cleaned = " ".join(stripped_lines)
    if not cleaned:
        return False
    without_pragmas = _PRAGMA_DIRECTIVE_RE.sub(" ", cleaned)
    return re.search(r"[A-Za-z0-9]", without_pragmas) is not None


def iter_source_files(
    root: Path,
    include_tests: bool,
    include_mjs: bool = False,
) -> Iterable[Path]:
    """Yield supported source files under root, sorted by relative POSIX path."""
    allowed_exts = SUPPORTED_EXTENSIONS | {".mjs"} if include_mjs else SUPPORTED_EXTENSIONS
    candidates: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        dir_path = Path(dirpath)
        for fname in filenames:
            path = dir_path / fname
            if path.suffix.lower() not in allowed_exts:
                continue
            rel = path.relative_to(root)
            if should_skip_path(rel, include_tests):
                continue
            candidates.append(path)
    candidates.sort(key=lambda p: p.relative_to(root).as_posix())
    return candidates


def _is_numeric_constant(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and not isinstance(node.value, bool)
    )


def _is_1024_constant(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
        and node.value == 1024
    )


def _count_nested_closures(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Count nested function definitions inside a single function body."""
    count = 0
    for child in ast.iter_child_nodes(func_node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            count += 1 + _count_nested_closures(child)
        elif not isinstance(child, ast.ClassDef):
            count += _count_nested_closures_in_block(child)
    return count


def _count_nested_closures_in_block(node: ast.AST) -> int:
    count = 0
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            count += 1 + _count_nested_closures(child)
        elif not isinstance(child, ast.ClassDef):
            count += _count_nested_closures_in_block(child)
    return count


def _collect_python_functions(
    node: ast.AST,
    prefix: str = "",
) -> list[FunctionMetric]:
    """Walk AST scopes to collect function/method LOC and nested closure counts."""
    metrics: list[FunctionMetric] = []
    body = getattr(node, "body", ())
    for child in body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual_name = f"{prefix}.{child.name}" if prefix else child.name
            end_line = child.end_lineno or child.lineno
            loc = max(1, end_line - child.lineno + 1)
            nested = _count_nested_closures(child)
            metrics.append(
                FunctionMetric(
                    name=qual_name,
                    start_line=child.lineno,
                    end_line=end_line,
                    loc=loc,
                    nested_closures=nested,
                )
            )
            metrics.extend(_collect_python_functions(child, qual_name))
        elif isinstance(child, ast.ClassDef):
            qual_name = f"{prefix}.{child.name}" if prefix else child.name
            metrics.extend(_collect_python_functions(child, qual_name))
    return metrics


def _count_octal_modes(source: str) -> int:
    """Count 0o[0-7]{3,4} numeric tokens in Python source, ignoring comments/strings."""
    count = 0
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok_type, tok_str, _, _, _ in tokens:
            if tok_type == tokenize.NUMBER and OCTAL_MODE_RE.match(tok_str):
                count += 1
    except tokenize.TokenError:
        pass
    return count


def _mark_mult_descendants(node: ast.AST, skip_ids: set[int]) -> None:
    """Record descendant Mult BinOp node ids so chained 4 * 1024 * 1024 counts once."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        skip_ids.add(id(node))
        _mark_mult_descendants(node.left, skip_ids)
        _mark_mult_descendants(node.right, skip_ids)


def _collect_magic_literals(tree: ast.AST, source: str) -> MagicLiteralCounts:
    """Detect inline magic literals in a parsed Python AST."""
    counts = MagicLiteralCounts(octal_modes=_count_octal_modes(source))
    skip_kb_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "timeout" and _is_numeric_constant(kw.value):
                    counts.timeout_numbers += 1
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            if id(node) in skip_kb_ids:
                continue
            matched = False
            if _is_1024_constant(node.right) and (
                _is_numeric_constant(node.left) or isinstance(node.left, ast.BinOp)
            ):
                matched = True
            elif _is_1024_constant(node.left) and (
                _is_numeric_constant(node.right) or isinstance(node.right, ast.BinOp)
            ):
                matched = True
            if matched:
                counts.kb_multiplies += 1
                _mark_mult_descendants(node.left, skip_kb_ids)
                _mark_mult_descendants(node.right, skip_kb_ids)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in ROLE_LITERALS:
                counts.role_strings += 1
    return counts


def _extract_python_target_names(target: ast.AST) -> list[str]:
    """Extract declared variable identifier names from an assignment target."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_extract_python_target_names(elt))
        return names
    return []


def _is_string_expr_stmt(stmt: ast.AST) -> bool:
    """Return True if stmt is a standalone string expression (PEP 257 attribute docstring)."""
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _collect_python_var_decl_issues(
    tree: ast.Module,
    source: str,
) -> tuple[int, list[VarDeclIssue]]:
    """Collect uncommented module-level and class-level variable/field declarations."""
    inline_comment_lines: set[int] = set()
    above_comment_lines: set[int] = set()
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok_type, tok_str, start, _, line_text in tokens:
            if tok_type == tokenize.COMMENT and _has_explanatory_comment(tok_str):
                line_no = start[0]
                inline_comment_lines.add(line_no)
                if not line_text[: start[1]].strip():
                    above_comment_lines.add(line_no)
    except tokenize.TokenError:
        pass

    total = 0
    issues: list[VarDeclIssue] = []

    def walk_body(body: list[ast.stmt], kind: str) -> None:
        nonlocal total
        for idx, stmt in enumerate(body):
            if isinstance(stmt, ast.ClassDef):
                walk_body(stmt.body, "class")
                continue
            if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                continue

            if isinstance(stmt, ast.AnnAssign):
                raw_names = _extract_python_target_names(stmt.target)
            else:
                raw_names = []
                for target in stmt.targets:
                    raw_names.extend(_extract_python_target_names(target))

            names = [
                name
                for name in raw_names
                if name != "_" and not DUNDER_NAME_RE.match(name)
            ]
            if not names:
                continue

            end_line = stmt.end_lineno or stmt.lineno
            has_inline = (
                stmt.lineno in inline_comment_lines
                or end_line in inline_comment_lines
            )
            has_above = (stmt.lineno - 1) in above_comment_lines
            has_attr_doc = (
                idx + 1 < len(body) and _is_string_expr_stmt(body[idx + 1])
            )
            is_commented = has_inline or has_above or has_attr_doc

            for name in names:
                total += 1
                if not is_commented:
                    issues.append(VarDeclIssue(name=name, line=stmt.lineno, kind=kind))

    walk_body(tree.body, "module")
    return total, issues


def analyze_python_file(path: Path, rel_path: str) -> FileReport:
    """Analyze a Python file using ast.parse and tokenize."""
    source = path.read_text(encoding="utf-8", errors="replace")
    lines = source.splitlines()
    report = FileReport(path=rel_path, language="python", loc=len(lines))

    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        report.parse_error = f"SyntaxError: {exc.msg} (line {exc.lineno})"
        return report

    report.module_docstring = ast.get_docstring(tree) is not None
    top_funcs = [
        n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    report.top_level_funcs = len(top_funcs)
    report.top_level_funcs_with_docstring = sum(
        1 for fn in top_funcs if ast.get_docstring(fn) is not None
    )

    functions = _collect_python_functions(tree)
    report.functions = functions
    if functions:
        report.max_func_loc = max(fn.loc for fn in functions)
        report.max_nested_closures = max(fn.nested_closures for fn in functions)

    report.magic_literals = _collect_magic_literals(tree, source)
    if not _is_generated_or_synced_path(Path(rel_path)):
        var_total, var_issues = _collect_python_var_decl_issues(tree, source)
        report.var_decls_total = var_total
        report.uncommented_var_decls = var_issues
    return report


_DECL_KEYWORD_RE = re.compile(r"\b(?:fun|function|class|interface|object|struct)\b")  # brace-language scope opener keywords
_JS_REGEX_PRECEDE_CHARS = frozenset("=([,:!&|?;{}")  # punctuation that can precede a JS regex literal '/'
_JS_REGEX_PRECEDE_WORDS = re.compile(r"(?:^|[^A-Za-z0-9_$])(?:return|throw|case)$")  # keywords that can precede a JS regex literal


@dataclass
class _BraceLexerState:
    """Cross-line lexer state for JS, Kotlin, and C/C++ files."""

    in_block_comment: bool = False  # inside /* ... */ block comment
    in_template: bool = False  # inside JS backtick template literal
    in_triple_quote: bool = False  # inside Kotlin """...""" raw string
    template_expr_braces: list[int] = field(default_factory=list)  # brace nesting stack for JS ${...}


def _is_js_regex_start(out: list[str]) -> bool:
    """Return True if '/' at the current position begins a JS regex literal."""
    prev = "".join(out).rstrip()
    if not prev:
        return True
    if prev[-1] in _JS_REGEX_PRECEDE_CHARS or prev.endswith("=>"):
        return True
    return _JS_REGEX_PRECEDE_WORDS.search(prev) is not None


def _scan_js_regex(line: str, start: int) -> int:
    """Advance past a JS regex literal starting at '/', respecting escapes and [...]."""
    i = start + 1
    n = len(line)
    in_char_class = False
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            in_char_class = True
        elif ch == "]":
            in_char_class = False
        elif ch == "/" and not in_char_class:
            i += 1
            while i < n and line[i].isalpha():
                i += 1
            return i
        i += 1
    return i


def _extract_code_and_comment(
    line: str,
    state: _BraceLexerState,
    language: str = "javascript",
) -> tuple[str, str]:
    """Return (code_only, comment_text) for one line while updating lexer state."""
    out: list[str] = []
    comment_parts: list[str] = []
    i = 0
    n = len(line)
    in_quote: str | None = None

    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""

        if state.in_block_comment:
            if ch == "*" and nxt == "/":
                state.in_block_comment = False
                i += 2
            else:
                comment_parts.append(ch)
                i += 1
            continue

        if state.in_triple_quote:
            if line[i : i + 3] == '"""':
                end = i + 3
                while end < n and line[end] == '"':
                    end += 1
                state.in_triple_quote = False
                i = end
            else:
                i += 1
            continue

        if state.in_template:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "$" and nxt == "{":
                state.in_template = False
                state.template_expr_braces.append(1)
                i += 2
                continue
            if ch == "`":
                state.in_template = False
            i += 1
            continue

        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue

        if ch == "/" and nxt == "/":
            if comment_parts:
                comment_parts.append(" ")
            comment_parts.append(line[i + 2 :])
            break
        if ch == "/" and nxt == "*":
            state.in_block_comment = True
            i += 2
            continue
        if language == "javascript" and ch == "/" and _is_js_regex_start(out):
            i = _scan_js_regex(line, i)
            continue
        if language == "kotlin" and line[i : i + 3] == '"""':
            state.in_triple_quote = True
            i += 3
            continue
        if ch == "`" and language == "javascript":
            state.in_template = True
            i += 1
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
            i += 1
            continue

        if language == "javascript" and state.template_expr_braces:
            if ch == "{":
                state.template_expr_braces[-1] += 1
            elif ch == "}":
                state.template_expr_braces[-1] -= 1
                if state.template_expr_braces[-1] == 0:
                    state.template_expr_braces.pop()
                    state.in_template = True
                    i += 1
                    continue

        out.append(ch)
        i += 1

    return "".join(out), "".join(comment_parts)


def _strip_comments_and_strings(
    line: str,
    state: _BraceLexerState,
    language: str = "javascript",
) -> str:
    """Return code-only characters while updating cross-line lexer state."""
    code, _ = _extract_code_and_comment(line, state, language=language)
    return code


def _strip_kotlin_annotations(cleaned: str) -> str:
    """Strip leading Kotlin @Annotation and @Annotation(...) prefixes."""
    s = cleaned.lstrip()
    while s.startswith("@"):
        i = 1
        n = len(s)
        while i < n and (s[i].isalnum() or s[i] in "_.:"):
            i += 1
        while i < n and s[i].isspace():
            i += 1
        if i < n and s[i] == "(":
            depth = 1
            i += 1
            while i < n and depth > 0:
                if s[i] == "(":
                    depth += 1
                elif s[i] == ")":
                    depth -= 1
                i += 1
            while i < n and s[i].isspace():
                i += 1
        s = s[i:]
    return s


def _match_function_header(header: str, language: str) -> str | None:
    """Match a function header candidate against language-specific patterns."""
    cleaned = " ".join(header.strip().split())
    if not cleaned or cleaned.startswith("#"):
        return None

    if language == "javascript":
        patterns = (JS_FUNC_RE, JS_ARROW_RE, JS_ASSIGN_FUNC_RE, JS_METHOD_RE)
    elif language == "kotlin":
        cleaned = _strip_kotlin_annotations(cleaned)
        patterns = (KT_FUNC_RE,)
    else:
        patterns = (CPP_FUNC_RE,)

    for pattern in patterns:
        match = pattern.match(cleaned)
        if match:
            name = match.group(1)
            short_name = name.split("::")[-1].lstrip("~")
            if short_name in CONTROL_KEYWORDS or name in CONTROL_KEYWORDS:
                return None
            return name
    return None


def _language_for_suffix(suffix: str) -> str:
    ext = suffix.lower()
    if ext in (".js", ".mjs"):
        return "javascript"
    if ext == ".kt":
        return "kotlin"
    return "cpp"


def _pop_header_scope(header_buf: list[tuple[int, str, int]], paren_depth: int) -> None:
    """Discard header candidates belonging to the current or deeper paren scopes."""
    while header_buf and header_buf[-1][2] >= paren_depth:
        header_buf.pop()


def _has_above_comment(
    idx: int,
    explanatory_comment_lines: set[int],
    raw_lines: list[str],
    skip_kotlin_annotations: bool = False,
) -> bool:
    """Return True if an explanatory comment sits immediately above line idx (1-based)."""
    check_line = idx - 1
    while check_line >= 1:
        if check_line in explanatory_comment_lines:
            return True
        stripped = raw_lines[check_line - 1].lstrip()
        if skip_kotlin_annotations and stripped.startswith("@"):
            check_line -= 1
            continue
        if stripped.startswith("*/") or stripped.startswith("*"):
            # Walk up through a multi-line block comment (e.g. KDoc/JSDoc) to find its text.
            k_line = check_line - 1
            while k_line >= 1:
                if k_line in explanatory_comment_lines:
                    return True
                k_stripped = raw_lines[k_line - 1].lstrip()
                if k_stripped.startswith("/*"):
                    break
                if not k_stripped.startswith("*"):
                    break
                k_line -= 1
            return False
        break
    return False


def _prev_nonblank_line(raw_lines: list[str], idx: int) -> str:
    """Return the nearest non-blank line before 1-based line idx, or empty string."""
    for pos in range(idx - 2, -1, -1):
        candidate = raw_lines[pos].strip()
        if candidate:
            return candidate
    return ""


def _split_top_level(
    text: str,
    sep: str = ",",
    track_angles: bool = False,
) -> list[str]:
    """Split text on sep outside (), [], {}, and optionally <>."""
    parts: list[str] = []
    paren = 0
    bracket = 0
    brace = 0
    angle = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket = max(0, bracket - 1)
        elif ch == "{":
            brace += 1
        elif ch == "}":
            brace = max(0, brace - 1)
        elif track_angles and ch == "<":
            angle += 1
        elif track_angles and ch == ">":
            angle = max(0, angle - 1)
        elif ch == sep and paren == 0 and bracket == 0 and brace == 0 and angle == 0:
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts


def _find_top_level_char(text: str, target: str) -> int:
    """Return index of first target char outside (), [], {}, or -1."""
    paren = 0
    bracket = 0
    brace = 0
    for idx, ch in enumerate(text):
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket = max(0, bracket - 1)
        elif ch == "{":
            brace += 1
        elif ch == "}":
            brace = max(0, brace - 1)
        elif ch == target and paren == 0 and bracket == 0 and brace == 0:
            return idx
    return -1


def _js_decl_is_function(
    code_stripped: str,
    raw_lines: list[str],
    idx: int,
    lexer_state: _BraceLexerState,
) -> bool:
    """Return True if a JS const/let/var declaration initializes a function or arrow."""
    eq_pos = _find_top_level_char(code_stripped, "=")
    if eq_pos == -1:
        return False

    lookahead_state = _BraceLexerState(
        in_block_comment=lexer_state.in_block_comment,
        in_template=lexer_state.in_template,
        in_triple_quote=lexer_state.in_triple_quote,
        template_expr_braces=list(lexer_state.template_expr_braces),
    )

    paren = 0
    brace = 0
    bracket = 0

    def _iter_segments():
        yield code_stripped[eq_pos + 1 :]
        for raw_line in raw_lines[idx:]:
            yield _strip_comments_and_strings(raw_line, lookahead_state, language="javascript")

    for line_offset, seg in enumerate(_iter_segments()):
        if (
            line_offset > 0
            and paren == 0
            and brace == 0
            and bracket == 0
            and _JS_ASI_BOUNDARY_RE.match(seg.lstrip())
        ):
            return False
        seg_len = len(seg)
        for pos, ch in enumerate(seg):
            if ch == "(":
                paren += 1
            elif ch == ")":
                paren = max(0, paren - 1)
            elif ch == "[":
                bracket += 1
            elif ch == "]":
                bracket = max(0, bracket - 1)
            elif ch == "{":
                brace += 1
            elif ch == "}":
                brace = max(0, brace - 1)
            elif paren == 0 and brace == 0 and bracket == 0:
                if ch == ";":
                    return False
                if seg[pos : pos + 2] == "=>":
                    return True
                if (
                    seg[pos : pos + 8] == "function"
                    and (pos == 0 or not (seg[pos - 1].isalnum() or seg[pos - 1] in "_$"))
                    and (pos + 8 == seg_len or not (seg[pos + 8].isalnum() or seg[pos + 8] in "_$"))
                ):
                    return True
        if paren == 0 and brace == 0 and bracket == 0:
            tail = seg.rstrip()
            if line_offset == 0 and not tail and idx - 1 < len(raw_lines):
                raw_eq = _find_top_level_char(raw_lines[idx - 1], "=")
                if raw_eq != -1:
                    raw_rhs = raw_lines[idx - 1][raw_eq + 1 :].lstrip()
                    if raw_rhs.startswith(('"', "'", "`")) or (
                        raw_rhs.startswith("/") and not raw_rhs.startswith(("//", "/*"))
                    ):
                        return False
            if tail and not (tail.endswith("=") or tail.endswith("async") or tail.endswith(",")):
                return False
    return False


def _extract_js_pattern_names(pattern: str) -> list[str]:
    """Extract bound identifier names from a JS identifier or destructuring pattern."""
    s = pattern.strip()
    if not s:
        return []
    if s.startswith("{") and s.endswith("}"):
        names: list[str] = []
        for elem in _split_top_level(s[1:-1]):
            item = elem.strip()
            if not item:
                continue
            if item.startswith("..."):
                item = item[3:].strip()
            eq_pos = _find_top_level_char(item, "=")
            if eq_pos != -1:
                item = item[:eq_pos].strip()
            colon_pos = _find_top_level_char(item, ":")
            if colon_pos != -1:
                item = item[colon_pos + 1 :].strip()
            names.extend(_extract_js_pattern_names(item))
        return names
    if s.startswith("[") and s.endswith("]"):
        names = []
        for elem in _split_top_level(s[1:-1]):
            item = elem.strip()
            if not item:
                continue
            if item.startswith("..."):
                item = item[3:].strip()
            eq_pos = _find_top_level_char(item, "=")
            if eq_pos != -1:
                item = item[:eq_pos].strip()
            names.extend(_extract_js_pattern_names(item))
        return names
    match = re.match(r"^([A-Za-z_$][\w$]*)$", s)
    return [match.group(1)] if match else []


def _extract_js_var_names(code_stripped: str) -> list[str]:
    """Extract all declared variable names from a JS/MJS const/let/var statement."""
    match = re.match(r"^(?:export\s+)?(?:const|let|var)\s+(.+)$", code_stripped)
    if not match:
        return []
    rest = match.group(1).rstrip(";").strip()
    names: list[str] = []
    for declarator in _split_top_level(rest):
        decl = declarator.strip()
        if not decl:
            continue
        eq_pos = _find_top_level_char(decl, "=")
        lhs = decl[:eq_pos].strip() if eq_pos != -1 else decl
        names.extend(_extract_js_pattern_names(lhs))
    return names


def _extract_kotlin_var_decls(
    code_stripped: str,
    kotlin_scope_stack: list[str],
    paren_depth: int,
) -> list[tuple[str, str]]:
    """Extract Kotlin top-level, class-body, or primary-constructor val/var declarations."""
    kt_cleaned = _strip_kotlin_annotations(code_stripped)
    match = KT_VAR_DECL_RE.match(kt_cleaned)
    if match:
        kind = "class" if ("class" in kotlin_scope_stack or paren_depth > 0) else "module"
        return [(match.group(1), kind)]

    ctor_match = KT_CLASS_PRIMARY_CTOR_RE.match(kt_cleaned)
    if not ctor_match:
        return []
    open_idx = kt_cleaned.find("(", ctor_match.start())
    if open_idx == -1:
        return []
    depth = 0
    close_idx = -1
    for pos in range(open_idx, len(kt_cleaned)):
        if kt_cleaned[pos] == "(":
            depth += 1
        elif kt_cleaned[pos] == ")":
            depth -= 1
            if depth == 0:
                close_idx = pos
                break
    if close_idx == -1:
        return []
    params_text = kt_cleaned[open_idx + 1 : close_idx]
    results: list[tuple[str, str]] = []
    for param in _split_top_level(params_text, track_angles=True):
        param_cleaned = _strip_kotlin_annotations(param.strip())
        param_match = KT_VAR_DECL_RE.match(param_cleaned)
        if param_match:
            results.append((param_match.group(1), "class"))
    return results


def _extract_cpp_var_names(code_stripped: str) -> list[str]:
    """Extract variable or struct/class field names from a C/C++ declaration line."""
    if (
        code_stripped.startswith("#")
        or code_stripped.startswith("}")
        or code_stripped == ";"
    ):
        return []
    is_multiline_brace_init = (
        not code_stripped.endswith(";")
        and "=" in code_stripped
        and "{" in code_stripped
        and code_stripped.find("=") < code_stripped.find("{")
    )
    if not code_stripped.endswith(";") and not is_multiline_brace_init:
        return []
    if CPP_NON_VAR_DECL_RE.match(code_stripped):
        return []

    if CPP_TYPE_DEF_RE.match(code_stripped):
        has_brace = "{" in code_stripped
        brace_before_eq = "=" not in code_stripped or (
            has_brace and code_stripped.find("{") < code_stripped.find("=")
        )
        if has_brace and brace_before_eq:
            if "}" not in code_stripped:
                return []
            after_brace = code_stripped.rsplit("}", 1)[-1].strip()
            if after_brace in ("", ";"):
                return []
            decl_text = after_brace.rstrip(";").strip()
            names: list[str] = []
            for seg in _split_top_level(decl_text, track_angles=True):
                head = seg.strip().split("=", 1)[0]
                head = re.sub(r"\[[^\]]*\]", "", head).strip()
                tokens = head.replace("*", " ").replace("&", " ").split()
                if tokens and re.match(r"^[A-Za-z_]\w*$", tokens[-1]):
                    names.append(tokens[-1])
            return names
        if not has_brace:
            if (
                "=" not in code_stripped
                and "*" not in code_stripped
                and "&" not in code_stripped
                and (
                    code_stripped.startswith("enum")
                    or len(code_stripped.rstrip(";").split()) <= 2
                )
            ):
                return []

    stmt = code_stripped.rstrip(";").strip()
    segments = _split_top_level(stmt, track_angles=True)
    names: list[str] = []
    for seg_idx, seg in enumerate(segments):
        part = seg.strip()
        if not part:
            continue
        head = part.split("=", 1)[0]
        if "{" in head:
            head = head.split("{", 1)[0]
        head = re.sub(r"\[[^\]]*\]", "", head)
        head = re.sub(r"\s*:\s*\d+\s*$", "", head).strip()
        if "(" in head:
            if seg_idx == 0:
                return []
            continue
        tokens = head.replace("*", " ").replace("&", " ").split()
        if seg_idx == 0 and len(tokens) < 2:
            return []
        if not tokens or not re.match(r"^[A-Za-z_]\w*$", tokens[-1]):
            if seg_idx == 0:
                return []
            continue
        names.append(tokens[-1])
    return names


def _detect_brace_var_decl(
    language: str,
    code_stripped: str,
    idx: int,
    raw_lines: list[str],
    brace_depth: int,
    paren_depth: int,
    in_func: bool,
    lexer_state: _BraceLexerState,
    kotlin_scope_stack: list[str],
    cpp_scope_stack: list[str],
) -> list[tuple[str, str]]:
    """Return list of (name, kind) for module/class/struct variable declarations."""
    if not code_stripped or in_func:
        return []

    if language == "kotlin":
        if "code" in kotlin_scope_stack:
            return []
        return _extract_kotlin_var_decls(code_stripped, kotlin_scope_stack, paren_depth)

    if language == "javascript":
        if brace_depth != 0 or paren_depth != 0:
            return []
        if not JS_VAR_DECL_RE.match(code_stripped) and not re.match(
            r"^(?:export\s+)?(?:const|let|var)\s*[\[{]", code_stripped
        ):
            return []
        if _js_decl_is_function(code_stripped, raw_lines, idx, lexer_state):
            return []
        return [(name, "module") for name in _extract_js_var_names(code_stripped)]

    # C/C++
    if "code" in cpp_scope_stack or paren_depth != 0:
        return []
    define_match = CPP_DEFINE_RE.match(code_stripped)
    if define_match:
        macro_name = define_match.group(1)
        prev_line = _prev_nonblank_line(raw_lines, idx)
        ifndef_match = CPP_IFNDEF_RE.match(prev_line)
        if ifndef_match and ifndef_match.group(1) == macro_name:
            return []
        return [(macro_name, "define")]

    cpp_names = _extract_cpp_var_names(code_stripped)
    if cpp_names:
        kind = "struct" if cpp_scope_stack and cpp_scope_stack[-1] == "struct" else "module"
        return [(name, kind) for name in cpp_names]
    return []


def analyze_brace_file(path: Path, rel_path: str) -> FileReport:
    """Analyze JS, Kotlin, or C/C++ files via brace tracking and comment counting."""
    source = path.read_text(encoding="utf-8", errors="replace")
    lines = source.splitlines()
    language = _language_for_suffix(path.suffix)
    report = FileReport(path=rel_path, language=language, loc=len(lines))
    check_var_comments = not _is_generated_or_synced_path(Path(rel_path))

    lexer_state = _BraceLexerState()
    brace_depth = 0
    paren_depth = 0
    header_buf: list[tuple[int, str, int]] = []  # (line_no, code, paren_depth_at_start)
    func_stack: list[tuple[str, int, int, int]] = []  # (name, start_line, brace_depth, paren_depth)
    kotlin_scope_stack: list[str] = []  # Kotlin brace scope stack ("class" or "code")
    cpp_scope_stack: list[str] = []  # C/C++ brace scope stack ("namespace", "struct", or "code")
    explanatory_comment_lines: set[int] = set()
    explanatory_comment_only_lines: set[int] = set()
    var_decl_candidates: list[tuple[int, str, str]] = []  # (line_no, name, kind)

    for idx, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
            report.comment_lines += 1

        code, comment_text = _extract_code_and_comment(
            raw_line, lexer_state, language=language
        )
        code_stripped = code.strip()
        if comment_text and _has_explanatory_comment(comment_text):
            explanatory_comment_lines.add(idx)
            if not code_stripped:
                explanatory_comment_only_lines.add(idx)
        if check_var_comments:
            decls = _detect_brace_var_decl(
                language=language,
                code_stripped=code_stripped,
                idx=idx,
                raw_lines=lines,
                brace_depth=brace_depth,
                paren_depth=paren_depth,
                in_func=bool(func_stack),
                lexer_state=lexer_state,
                kotlin_scope_stack=kotlin_scope_stack,
                cpp_scope_stack=cpp_scope_stack,
            )
            for decl_name, decl_kind in decls:
                var_decl_candidates.append((idx, decl_name, decl_kind))

        if code_stripped:
            header_buf.append((idx, code_stripped, paren_depth))
            if len(header_buf) > 32:
                header_buf.pop(0)

        code_len = len(code)
        for col, ch in enumerate(code):
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
            elif language == "kotlin" and ch == "=" and paren_depth == 0:
                prev_ch = code[col - 1] if col > 0 else ""
                next_ch = code[col + 1] if col + 1 < code_len else ""
                if prev_ch not in ("=", "!", "<", ">") and next_ch not in ("=", ">"):
                    header_buf.clear()
            elif ch == "{":
                fn_name = None
                start_line = idx
                matched_scope = False
                scope_parts: list[str] = []
                for buf_idx in range(len(header_buf) - 1, -1, -1):
                    entry_line, entry_text, entry_paren = header_buf[buf_idx]
                    if entry_paren < paren_depth:
                        break
                    if entry_paren > paren_depth:
                        continue
                    matched_scope = True
                    scope_parts.append(entry_text)
                    candidate = " ".join(text for _, text, _ in header_buf[buf_idx:])
                    matched = _match_function_header(candidate, language)
                    if matched is not None:
                        fn_name = matched
                        start_line = entry_line
                        break
                    if _DECL_KEYWORD_RE.search(entry_text):
                        break
                if fn_name is not None:
                    func_stack.append((fn_name, start_line, brace_depth, paren_depth))
                if language == "kotlin":
                    scope_header = " ".join(reversed(scope_parts))
                    if fn_name is not None:
                        kotlin_scope_stack.append("code")
                    elif KT_CLASS_HEADER_RE.search(scope_header) and (
                        "=" not in scope_header or KT_OBJECT_EXPR_RE.search(scope_header)
                    ):
                        kotlin_scope_stack.append("class")
                    else:
                        kotlin_scope_stack.append("code")
                elif language == "cpp":
                    scope_header = " ".join(reversed(scope_parts))
                    if fn_name is not None or func_stack:
                        cpp_scope_stack.append("code")
                    elif CPP_NAMESPACE_RE.search(scope_header):
                        cpp_scope_stack.append("namespace")
                    elif CPP_STRUCT_RE.search(scope_header) and not re.search(
                        r"\benum\b", scope_header
                    ):
                        cpp_scope_stack.append("struct")
                    else:
                        cpp_scope_stack.append("code")
                if matched_scope:
                    _pop_header_scope(header_buf, paren_depth)
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
                if language == "kotlin" and kotlin_scope_stack:
                    kotlin_scope_stack.pop()
                elif language == "cpp" and cpp_scope_stack:
                    cpp_scope_stack.pop()
                if (
                    func_stack
                    and brace_depth == func_stack[-1][2]
                    and paren_depth == func_stack[-1][3]
                ):
                    fn_name, start_line, _, _ = func_stack.pop()
                    loc = max(1, idx - start_line + 1)
                    report.functions.append(
                        FunctionMetric(
                            name=fn_name,
                            start_line=start_line,
                            end_line=idx,
                            loc=loc,
                        )
                    )
                _pop_header_scope(header_buf, paren_depth)
            elif ch == ";":
                _pop_header_scope(header_buf, paren_depth)

    if check_var_comments:
        report.var_decls_total = len(var_decl_candidates)
        skip_kt_ann = language == "kotlin"
        for line_no, name, kind in var_decl_candidates:
            has_inline = line_no in explanatory_comment_lines
            has_above = _has_above_comment(
                line_no,
                explanatory_comment_only_lines,
                lines,
                skip_kotlin_annotations=skip_kt_ann,
            )
            if not (has_inline or has_above):
                report.uncommented_var_decls.append(
                    VarDeclIssue(name=name, line=line_no, kind=kind)
                )

    if report.functions:
        report.max_func_loc = max(fn.loc for fn in report.functions)
    return report


def _rel_path_for_display(path: Path, root: Path) -> Path:
    """Return path relative to root when possible, otherwise path itself."""
    try:
        return path.resolve().relative_to(root.resolve())
    except ValueError:
        return path


def _get_changed_files(root: Path) -> set[Path]:
    """Return resolved Paths for modified or untracked files from git status."""
    resolved_root = root.resolve()
    top_proc = subprocess.run(
        ["git", "-C", str(resolved_root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if top_proc.returncode != 0 or not top_proc.stdout.strip():
        return set()
    git_root = Path(top_proc.stdout.strip()).resolve()

    proc = subprocess.run(
        ["git", "-C", str(resolved_root), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return set()
    tokens = proc.stdout.split(b"\x00")
    idx = 0
    changed: set[Path] = set()
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        status = entry[:2].decode("ascii", errors="replace")
        rel_str = entry[3:].decode("utf-8", errors="replace")
        if "R" in status or "C" in status:
            # Rename/copy emits new_path first, then orig_path as the next NUL token.
            if idx < len(tokens):
                idx += 1
        if "D" in status:
            continue
        candidate = (git_root / rel_str).resolve()
        if candidate.is_relative_to(resolved_root) and candidate.is_file():
            changed.add(candidate)
    return changed


def _collect_explicit_paths(
    root: Path,
    paths: list[Path],
    include_tests: bool,
) -> list[Path]:
    """Collect supported source files from explicit file or directory --paths."""
    allowed_exts = SUPPORTED_EXTENSIONS | {".mjs"}
    collected: dict[Path, None] = {}
    for raw_target in paths:
        if raw_target.is_absolute():
            target = raw_target
        else:
            candidate = root / raw_target
            target = candidate if candidate.exists() or not raw_target.exists() else raw_target
        target = target.resolve()
        if target.is_file():
            if target.suffix.lower() not in allowed_exts:
                continue
            rel = _rel_path_for_display(target, root)
            if should_skip_path(rel, include_tests):
                continue
            collected[target] = None
        elif target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
                dir_path = Path(dirpath)
                for fname in filenames:
                    file_path = (dir_path / fname).resolve()
                    if file_path.suffix.lower() not in allowed_exts:
                        continue
                    rel = _rel_path_for_display(file_path, root)
                    if should_skip_path(rel, include_tests):
                        continue
                    collected[file_path] = None
    return sorted(collected.keys(), key=lambda p: _rel_path_for_display(p, root).as_posix())


def scan_repository(
    root: Path,
    include_tests: bool,
    changed_only: bool = False,
    paths: list[Path] | None = None,
    include_mjs: bool = False,
) -> list[FileReport]:
    """Scan supported files in the repository and return FileReport list."""
    if paths:
        candidates = _collect_explicit_paths(root, paths, include_tests=include_tests)
    else:
        candidates = list(iter_source_files(root, include_tests, include_mjs=include_mjs))

    if changed_only:
        changed_set = _get_changed_files(root)
        candidates = [p for p in candidates if p.resolve() in changed_set]

    reports: list[FileReport] = []
    for path in candidates:
        rel_path = _rel_path_for_display(path, root).as_posix()
        if path.suffix.lower() == ".py":
            reports.append(analyze_python_file(path, rel_path))
        else:
            reports.append(analyze_brace_file(path, rel_path))
    return reports


def _is_banned_short_helper(name: str) -> bool:
    """Return True if a function's short name is 1-3 chars (excluding 'el')."""
    short_name = name.rsplit(".", 1)[-1]
    return short_name != "el" and 1 <= len(short_name) <= 3


def build_summary(
    reports: list[FileReport],
    top_n: int,
    include_var_comments: bool = False,
) -> dict:
    """Aggregate summary metrics and top-N offenders for JSON/Markdown output."""
    all_funcs = [
        (r.path, fn)
        for r in reports
        for fn in r.functions
    ]
    flagged_files = [r for r in reports if r.loc > FILE_LOC_FLAG]
    warn_files = [r for r in reports if FILE_LOC_TARGET < r.loc <= FILE_LOC_FLAG]
    flagged_funcs = [(p, fn) for p, fn in all_funcs if fn.loc > FUNC_LOC_FLAG]
    warn_funcs = [
        (p, fn) for p, fn in all_funcs if FUNC_LOC_TARGET < fn.loc <= FUNC_LOC_FLAG
    ]

    py_reports = [r for r in reports if r.language == "python" and r.module_docstring is not None]
    total_doc_items = sum(1 + r.top_level_funcs for r in py_reports)
    covered_doc_items = sum(
        (1 if r.module_docstring else 0) + r.top_level_funcs_with_docstring
        for r in py_reports
    )
    doc_pct = round((covered_doc_items / total_doc_items) * 100.0, 1) if total_doc_items else 0.0

    magic_totals = {
        "timeout_numbers": sum(r.magic_literals.timeout_numbers for r in py_reports),
        "kb_multiplies": sum(r.magic_literals.kb_multiplies for r in py_reports),
        "octal_modes": sum(r.magic_literals.octal_modes for r in py_reports),
        "role_strings": sum(r.magic_literals.role_strings for r in py_reports),
    }

    short_helpers = [
        {
            "path": r.path,
            "language": r.language,
            "name": fn.name,
            "start_line": fn.start_line,
            "loc": fn.loc,
        }
        for r in reports
        if r.language in ("python", "javascript")
        for fn in r.functions
        if _is_banned_short_helper(fn.name)
    ]

    top_files = sorted(reports, key=lambda r: r.loc, reverse=True)[:top_n]
    top_funcs = sorted(all_funcs, key=lambda item: item[1].loc, reverse=True)[:top_n]
    top_closures = sorted(
        [r for r in py_reports if r.max_nested_closures > 0],
        key=lambda r: r.max_nested_closures,
        reverse=True,
    )[:top_n]

    totals: dict = {
        "files_scanned": len(reports),
        "total_loc": sum(r.loc for r in reports),
        "functions_scanned": len(all_funcs),
        "files_flagged": len(flagged_files),
        "files_warn": len(warn_files),
        "functions_flagged": len(flagged_funcs),
        "functions_warn": len(warn_funcs),
        "python_docstring_coverage_pct": doc_pct,
        "magic_literals": magic_totals,
        "short_helper_functions": len(short_helpers),
    }

    summary: dict = {
        "thresholds": {
            "file_loc_target": FILE_LOC_TARGET,
            "file_loc_flag": FILE_LOC_FLAG,
            "func_loc_target": FUNC_LOC_TARGET,
            "func_loc_flag": FUNC_LOC_FLAG,
        },
        "totals": totals,
        "top_files": [
            {
                "path": r.path,
                "language": r.language,
                "loc": r.loc,
                "status": r.file_status,
                "max_func_loc": r.max_func_loc,
                "max_nested_closures": r.max_nested_closures,
                "comment_lines": r.comment_lines,
                "docstring_coverage_pct": r.docstring_coverage_pct,
                "magic_literals": asdict(r.magic_literals),
            }
            for r in top_files
        ],
        "top_functions": [
            {
                "path": path,
                "name": fn.name,
                "start_line": fn.start_line,
                "end_line": fn.end_line,
                "loc": fn.loc,
                "status": classify_loc(fn.loc, FUNC_LOC_TARGET, FUNC_LOC_FLAG),
                "nested_closures": fn.nested_closures,
            }
            for path, fn in top_funcs
        ],
        "top_nested_closures": [
            {
                "path": r.path,
                "max_nested_closures": r.max_nested_closures,
            }
            for r in top_closures
        ],
        "short_helper_functions": short_helpers,
    }

    if include_var_comments:
        var_decls_total = sum(r.var_decls_total for r in reports)
        uncommented_list = [
            {
                "path": r.path,
                "line": issue.line,
                "name": issue.name,
                "kind": issue.kind,
            }
            for r in reports
            for issue in r.uncommented_var_decls
        ]
        uncommented_total = len(uncommented_list)
        covered_total = var_decls_total - uncommented_total
        var_cov_pct = (
            round((covered_total / var_decls_total) * 100.0, 1)
            if var_decls_total > 0
            else 100.0
        )
        totals["var_decls_total"] = var_decls_total
        totals["uncommented_var_decls_total"] = uncommented_total
        totals["var_comment_coverage_pct"] = var_cov_pct
        summary["uncommented_var_decls"] = uncommented_list

    return summary


def format_markdown(summary: dict, top_n: int) -> str:
    """Render a concise Markdown summary suitable for REFACTOR_LOG.md."""
    t = summary["totals"]
    m = t["magic_literals"]
    lines = [
        "## Maintainability Scan Summary (Advisory)",
        "",
        f"- **Files scanned:** {t['files_scanned']} ({t['total_loc']} LOC) — "
        f"`{t['files_flagged']}` flagged (>{FILE_LOC_FLAG}), `{t['files_warn']}` warn (>{FILE_LOC_TARGET})",
        f"- **Functions scanned:** {t['functions_scanned']} — "
        f"`{t['functions_flagged']}` flagged (>{FUNC_LOC_FLAG}), `{t['functions_warn']}` warn (>{FUNC_LOC_TARGET})",
        f"- **Python docstring coverage (module + top-level funcs):** {t['python_docstring_coverage_pct']}%",
        f"- **Python inline magic literals:** `timeout=<N>`: {m['timeout_numbers']}, "
        f"`<N>*1024`: {m['kb_multiplies']}, `0o...`: {m['octal_modes']}, role strings: {m['role_strings']}",
        f"- **Short helper names (1-3 chars, excl. `el`, Python/JS):** {t['short_helper_functions']}",
    ]
    if "var_decls_total" in t:
        covered = t["var_decls_total"] - t["uncommented_var_decls_total"]
        lines.append(
            f"- **Module/class variable comments:** {covered}/{t['var_decls_total']} "
            f"({t['var_comment_coverage_pct']}%) — `{t['uncommented_var_decls_total']}` missing"
        )
    lines.extend([
        "",
        f"### Top {top_n} Largest Files",
        "",
        "| File | Lang | LOC | Status | Max Fn LOC | Closures / Comments | Doc % |",
        "| --- | --- | ---: | --- | ---: | ---: | ---: |",
    ])
    for f in summary["top_files"]:
        extra = (
            f"{f['max_nested_closures']} closures"
            if f["language"] == "python"
            else f"{f['comment_lines']} comments"
        )
        doc = f"{f['docstring_coverage_pct']}%" if f["docstring_coverage_pct"] is not None else "-"
        lines.append(
            f"| `{f['path']}` | {f['language']} | {f['loc']} | {f['status']} | "
            f"{f['max_func_loc']} | {extra} | {doc} |"
        )

    lines.extend([
        "",
        f"### Top {top_n} Largest Functions",
        "",
        "| File | Function | Lines | LOC | Status | Nested Closures |",
        "| --- | --- | --- | ---: | --- | ---: |",
    ])
    for fn in summary["top_functions"]:
        lines.append(
            f"| `{fn['path']}` | `{fn['name']}` | {fn['start_line']}-{fn['end_line']} | "
            f"{fn['loc']} | {fn['status']} | {fn['nested_closures']} |"
        )

    short_helpers = summary.get("short_helper_functions", [])
    if short_helpers:
        lines.extend([
            "",
            "### Short Helper Functions (1-3 chars, excl. `el`, Python/JS)",
            "",
            "| File | Lang | Function | Line | LOC |",
            "| --- | --- | --- | ---: | ---: |",
        ])
        for sh in short_helpers[:top_n]:
            lines.append(
                f"| `{sh['path']}` | {sh['language']} | `{sh['name']}` | {sh['start_line']} | {sh['loc']} |"
            )

    uncommented_vars = summary.get("uncommented_var_decls", [])
    if uncommented_vars:
        lines.extend([
            "",
            "### Uncommented Module/Class Variable Declarations",
            "",
            "| File | Line | Kind | Name |",
            "| --- | ---: | --- | --- |",
        ])
        for item in uncommented_vars:
            lines.append(
                f"| `{item['path']}` | {item['line']} | {item['kind']} | `{item['name']}` |"
            )
    return "\n".join(lines)


def format_text(summary: dict, top_n: int) -> str:
    """Render a compact terminal-friendly advisory report."""
    t = summary["totals"]
    m = t["magic_literals"]
    lines = [
        "Spoolwarden Maintainability Report (Advisory)",
        f"  Files: {t['files_scanned']} ({t['total_loc']} LOC) | "
        f"flagged >{FILE_LOC_FLAG}: {t['files_flagged']} | warn >{FILE_LOC_TARGET}: {t['files_warn']}",
        f"  Functions: {t['functions_scanned']} | "
        f"flagged >{FUNC_LOC_FLAG}: {t['functions_flagged']} | warn >{FUNC_LOC_TARGET}: {t['functions_warn']}",
        f"  Python docstring coverage: {t['python_docstring_coverage_pct']}%",
        f"  Python magic literals: timeout={m['timeout_numbers']}, "
        f"1024-mult={m['kb_multiplies']}, octal={m['octal_modes']}, roles={m['role_strings']}",
        f"  Short helper names (1-3 chars, excl. el, Py/JS): {t['short_helper_functions']}",
    ]
    if "var_decls_total" in t:
        covered = t["var_decls_total"] - t["uncommented_var_decls_total"]
        lines.append(
            f"  Variable declaration comments: {covered}/{t['var_decls_total']} "
            f"({t['var_comment_coverage_pct']}%) | missing: {t['uncommented_var_decls_total']}"
        )
    lines.extend([
        "",
        f"Top {top_n} files by LOC:",
    ])
    for f in summary["top_files"]:
        lines.append(
            f"  [{f['status']:4s}] {f['loc']:5d} LOC  (max fn {f['max_func_loc']:4d})  {f['path']}"
        )
    lines.append("")
    lines.append(f"Top {top_n} functions by LOC:")
    for fn in summary["top_functions"]:
        lines.append(
            f"  [{fn['status']:4s}] {fn['loc']:5d} LOC  {fn['path']}:{fn['start_line']} {fn['name']}"
        )
    uncommented_vars = summary.get("uncommented_var_decls", [])
    if uncommented_vars:
        lines.append("")
        lines.append("Uncommented module/class variable declarations:")
        for item in uncommented_vars:
            lines.append(
                f"  {item['path']}:{item['line']} [{item['kind']}] {item['name']}"
            )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Advisory codebase maintainability & readability scanner for Spoolwarden."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=default_root,
        help="Repository root to scan (default: parent of tools/).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Emit concise Markdown summary tables.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=15,
        help="Number of top files/functions to include (default: 15).",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Include test directories in the scan.",
    )
    parser.add_argument(
        "--var-comments",
        action="store_true",
        help="Report uncommented module/class/struct variable declarations.",
    )
    parser.add_argument(
        "--changed-only",
        action="store_true",
        help="Restrict scan to modified or untracked files from git status.",
    )
    parser.add_argument(
        "--paths",
        nargs="+",
        type=Path,
        help="Restrict scan to explicit files or directories (supports .mjs too).",
    )
    parser.add_argument(
        "--fail-on-var-comments",
        action="store_true",
        help="Exit 1 when uncommented module/class variable declarations are found.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the maintainability scan (exits 1 only when --fail-on-var-comments triggers)."""
    args = parse_args(argv)
    root = args.root.resolve()
    top_n = max(1, args.top)
    include_var_comments = args.var_comments or args.fail_on_var_comments

    reports = scan_repository(
        root,
        include_tests=args.include_tests,
        changed_only=args.changed_only,
        paths=args.paths,
        include_mjs=include_var_comments,
    )
    summary = build_summary(
        reports,
        top_n=top_n,
        include_var_comments=include_var_comments,
    )

    if args.json:
        print(json.dumps(summary, indent=2))
    elif args.markdown:
        print(format_markdown(summary, top_n=top_n))
    else:
        print(format_text(summary, top_n=top_n))

    if (
        args.fail_on_var_comments
        and summary.get("totals", {}).get("uncommented_var_decls_total", 0) > 0
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
