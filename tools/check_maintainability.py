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
import sys
import tokenize
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

FILE_LOC_TARGET = 500
FILE_LOC_FLAG = 750
FUNC_LOC_TARGET = 60
FUNC_LOC_FLAG = 100

SUPPORTED_EXTENSIONS = frozenset({".py", ".js", ".kt", ".cpp", ".h"})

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

SKIP_FILE_NAMES = frozenset({
    "strings.js",
    "esptool.bundle.js",
    "hls.min.js",
})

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

ROLE_LITERALS = frozenset({"administrator", "operator", "viewer", "sync"})
OCTAL_MODE_RE = re.compile(r"^0[oO][0-7]{3,4}$")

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

JS_FUNC_RE = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("
)
JS_ARROW_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
)
JS_ASSIGN_FUNC_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?function\b"
)
JS_METHOD_RE = re.compile(
    r"^(?:static\s+)?(?:async\s+)?(?:get\s+|set\s+)?([A-Za-z_$][\w$]*)\s*\([^;]*\)\s*\{"
)
KT_FUNC_RE = re.compile(
    r"^(?:(?:public|private|internal|protected|override|open|final|abstract|suspend|inline|tailrec|operator|infix|external)\s+)*"
    r"fun\s+(?:<[^>]+>\s*)?(?:[A-Za-z_][\w.<>?]*\.)?([A-Za-z_][\w]*)\s*\("
)
CPP_FUNC_RE = re.compile(
    r"^(?:[\w:<>*&\s~]+?\s+)?([A-Za-z_~][\w:]*(?:::[A-Za-z_~][\w]*)?)\s*\([^;]*\)"
    r"(?:\s*(?:const|noexcept|override|final|volatile))*\s*\{"
)


@dataclass
class FunctionMetric:
    """LOC and nesting metric for a single function or method."""

    name: str
    start_line: int
    end_line: int
    loc: int
    nested_closures: int = 0


@dataclass
class MagicLiteralCounts:
    """Counts of inline magic literals detected in a Python file."""

    timeout_numbers: int = 0
    kb_multiplies: int = 0
    octal_modes: int = 0
    role_strings: int = 0

    @property
    def total(self) -> int:
        return (
            self.timeout_numbers
            + self.kb_multiplies
            + self.octal_modes
            + self.role_strings
        )


@dataclass
class FileReport:
    """Maintainability metrics collected for a single source file."""

    path: str
    language: str
    loc: int
    comment_lines: int = 0
    functions: list[FunctionMetric] = field(default_factory=list)
    max_func_loc: int = 0
    max_nested_closures: int = 0
    module_docstring: bool | None = None
    top_level_funcs: int = 0
    top_level_funcs_with_docstring: int = 0
    magic_literals: MagicLiteralCounts = field(default_factory=MagicLiteralCounts)
    parse_error: str | None = None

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


def iter_source_files(root: Path, include_tests: bool) -> Iterable[Path]:
    """Yield supported source files under root, sorted by relative POSIX path."""
    candidates: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]
        dir_path = Path(dirpath)
        for fname in filenames:
            path = dir_path / fname
            if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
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
    return report


_DECL_KEYWORD_RE = re.compile(r"\b(?:fun|function|class|interface|object|struct)\b")
_JS_REGEX_PRECEDE_CHARS = frozenset("=([,:!&|?;{}")
_JS_REGEX_PRECEDE_WORDS = re.compile(r"(?:^|[^A-Za-z0-9_$])(?:return|throw|case)$")


@dataclass
class _BraceLexerState:
    """Cross-line lexer state for JS, Kotlin, and C/C++ files."""

    in_block_comment: bool = False
    in_template: bool = False
    in_triple_quote: bool = False
    template_expr_braces: list[int] = field(default_factory=list)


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


def _strip_comments_and_strings(
    line: str,
    state: _BraceLexerState,
    language: str = "javascript",
) -> str:
    """Return code-only characters while updating cross-line lexer state."""
    out: list[str] = []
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

    return "".join(out)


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
    if ext == ".js":
        return "javascript"
    if ext == ".kt":
        return "kotlin"
    return "cpp"


def _pop_header_scope(header_buf: list[tuple[int, str, int]], paren_depth: int) -> None:
    """Discard header candidates belonging to the current or deeper paren scopes."""
    while header_buf and header_buf[-1][2] >= paren_depth:
        header_buf.pop()


def analyze_brace_file(path: Path, rel_path: str) -> FileReport:
    """Analyze JS, Kotlin, or C/C++ files via brace tracking and comment counting."""
    source = path.read_text(encoding="utf-8", errors="replace")
    lines = source.splitlines()
    language = _language_for_suffix(path.suffix)
    report = FileReport(path=rel_path, language=language, loc=len(lines))

    lexer_state = _BraceLexerState()
    brace_depth = 0
    paren_depth = 0
    header_buf: list[tuple[int, str, int]] = []  # (line_no, code, paren_depth_at_start)
    func_stack: list[tuple[str, int, int, int]] = []  # (name, start_line, brace_depth, paren_depth)

    for idx, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
            report.comment_lines += 1

        code = _strip_comments_and_strings(raw_line, lexer_state, language=language)
        code_stripped = code.strip()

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
                for buf_idx in range(len(header_buf) - 1, -1, -1):
                    entry_line, entry_text, entry_paren = header_buf[buf_idx]
                    if entry_paren < paren_depth:
                        break
                    if entry_paren > paren_depth:
                        continue
                    matched_scope = True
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
                if matched_scope:
                    _pop_header_scope(header_buf, paren_depth)
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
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

    if report.functions:
        report.max_func_loc = max(fn.loc for fn in report.functions)
    return report


def scan_repository(root: Path, include_tests: bool) -> list[FileReport]:
    """Scan all supported files in the repository and return FileReport list."""
    reports: list[FileReport] = []
    for path in iter_source_files(root, include_tests):
        rel_path = path.relative_to(root).as_posix()
        if path.suffix.lower() == ".py":
            reports.append(analyze_python_file(path, rel_path))
        else:
            reports.append(analyze_brace_file(path, rel_path))
    return reports


def _is_banned_short_helper(name: str) -> bool:
    """Return True if a function's short name is 1-3 chars (excluding 'el')."""
    short_name = name.rsplit(".", 1)[-1]
    return short_name != "el" and 1 <= len(short_name) <= 3


def build_summary(reports: list[FileReport], top_n: int) -> dict:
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

    return {
        "thresholds": {
            "file_loc_target": FILE_LOC_TARGET,
            "file_loc_flag": FILE_LOC_FLAG,
            "func_loc_target": FUNC_LOC_TARGET,
            "func_loc_flag": FUNC_LOC_FLAG,
        },
        "totals": {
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
        },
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
        "",
        f"### Top {top_n} Largest Files",
        "",
        "| File | Lang | LOC | Status | Max Fn LOC | Closures / Comments | Doc % |",
        "| --- | --- | ---: | --- | ---: | ---: | ---: |",
    ]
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
        "",
        f"Top {top_n} files by LOC:",
    ]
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the advisory maintainability scan and always exit 0."""
    args = parse_args(argv)
    root = args.root.resolve()
    top_n = max(1, args.top)

    reports = scan_repository(root, include_tests=args.include_tests)
    summary = build_summary(reports, top_n=top_n)

    if args.json:
        print(json.dumps(summary, indent=2))
    elif args.markdown:
        print(format_markdown(summary, top_n=top_n))
    else:
        print(format_text(summary, top_n=top_n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
