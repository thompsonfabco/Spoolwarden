"""Unit tests for tools/check_maintainability.py variable-declaration comment checks."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent  # repository root for importing tools/
TOOLS_DIR = REPO_ROOT / "tools"  # directory containing check_maintainability.py
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import check_maintainability as cm  # noqa: E402  # target module under test


def _write(tmp_path: Path, rel: str, content: str) -> Path:
    """Write a UTF-8 fixture file under tmp_path and return its Path."""
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def test_python_var_comments_and_exclusions(tmp_path: Path) -> None:
    """Verify Python module/class var comments, pragmas, docstrings, dunders, and locals."""
    src = _write(
        tmp_path,
        "sample.py",
        '''"""Sample Python module."""

__all__ = ["Config", "MAX_RETRIES"]

MAX_RETRIES = 3  # upper bound for transient RPC retries

# Timeout in seconds for Moonraker HTTP calls.
HTTP_TIMEOUT_S = 10

PEP257_CONST = "ok"
"""Attribute docstring explaining PEP257_CONST."""

MULTILINE_OPEN = (  # comment on opening line
    1,
    2,
)

MULTILINE_CLOSE = (
    3,
    4,
)  # comment on closing line

PRAGMA_ONLY = 42  # noqa: E501
TYPE_IGNORE_ONLY = "x"  # type: ignore[assignment]
PRAGMA_PLUS_TEXT = 99  # noqa: E501 dynamic fallback limit
UNCOMMENTED_MOD = "missing"


class Config:
    """Sample class with fields."""

    __slots__ = ("port",)
    port: int = 8080  # HTTP listen port
    host: str
    """Host address attribute docstring."""
    uncommented_field: int = 1

    def helper(self) -> int:
        local_var = 123
        return local_var


if __name__ == "__main__":
    main_local = 456
''',
    )

    report = cm.analyze_python_file(src, "sample.py")
    issue_names = [(issue.name, issue.kind) for issue in report.uncommented_var_decls]
    assert ("PRAGMA_ONLY", "module") in issue_names
    assert ("TYPE_IGNORE_ONLY", "module") in issue_names
    assert ("UNCOMMENTED_MOD", "module") in issue_names
    assert ("uncommented_field", "class") in issue_names
    assert len(issue_names) == 4
    assert report.var_decls_total == 12


def test_kotlin_var_comments(tmp_path: Path) -> None:
    """Verify Kotlin top-level, class, data class primary constructor, and @Annotation handling."""
    src = _write(
        tmp_path,
        "Sample.kt",
        """package com.example

const val MAX_TAPS = 5 // max NFC tap retries

// Shared tag prefix above annotation.
@JvmField
val TAG_PREFIX = "sw:"

val UNCOMMENTED_TOP = 1

data class SpoolRecord(
    val id: String, // unique spool identifier
    /** Weight in grams. */
    @Volatile
    var weightGrams: Int,
    val missingComment: Boolean,
) {
    /**
     * Multi-line KDoc for class property.
     */
    var active: Boolean = true
    private var missingProp: Int = 0

    fun compute(arg: Int): Int {
        val localTemp = arg + 1
        return localTemp
    }
}
""",
    )

    report = cm.analyze_brace_file(src, "Sample.kt")
    issue_names = [(issue.name, issue.kind) for issue in report.uncommented_var_decls]
    assert issue_names == [
        ("UNCOMMENTED_TOP", "module"),
        ("missingComment", "class"),
        ("missingProp", "class"),
    ]
    assert report.var_decls_total == 8


def test_javascript_and_mjs_var_comments(tmp_path: Path) -> None:
    """Verify JS/MJS top-level variables vs arrow/function assignments and locals."""
    src = _write(
        tmp_path,
        "module.mjs",
        """export const POLL_MS = 2500; // hub polling interval

// Cached websocket handle.
let socketHandle = null;

var UNCOMMENTED_GLOBAL = 1;

export const formatLabel = (name) => name.trim();
const onReady = function () {
    const insideFn = 42;
    return insideFn;
};

function processItems() {
    let localCount = 0;
    return localCount;
}
""",
    )

    report = cm.analyze_brace_file(src, "module.mjs")
    issue_names = [(issue.name, issue.kind) for issue in report.uncommented_var_decls]
    assert issue_names == [("UNCOMMENTED_GLOBAL", "module")]
    assert report.var_decls_total == 3


def test_cpp_var_comments(tmp_path: Path) -> None:
    """Verify C/C++ #define constants, include-guard exclusion, struct fields, and prototypes."""
    src = _write(
        tmp_path,
        "reader.h",
        """#ifndef READER_H
#define READER_H

#define MAX_UID_LEN 10 // max PN532 UID bytes
#define UNCOMMENTED_MACRO 99

int initReader(int baudRate);

struct ReaderConfig {
    int baudRate; // UART baud rate
    int missingField;
};

static inline void resetReader() {
    int localCounter = 0;
}

#endif
""",
    )

    report = cm.analyze_brace_file(src, "reader.h")
    issue_names = [(issue.name, issue.kind) for issue in report.uncommented_var_decls]
    assert issue_names == [
        ("UNCOMMENTED_MACRO", "define"),
        ("missingField", "struct"),
    ]
    assert report.var_decls_total == 4


def test_kotlin_scope_and_single_line_data_class(tmp_path: Path) -> None:
    """Verify Kotlin scope-stack filtering (run/init/get/buildList) and single-line data class."""
    src = _write(
        tmp_path,
        "Scopes.kt",
        """package com.example

data class OneLiner(val x: Int, val y: Int)

val items = buildList { // top-level list builder
    val localItem = 1
    add(localItem)
}

class Holder(val id: String) { // primary-constructor property commented
    val computed: Int
        get() {
            val innerGet = 10
            return innerGet
        }

    init {
        val localInit = 20
    }

    fun singleExpr() = run {
        val localRun = 30
        localRun
    }
}
""",
    )

    report = cm.analyze_brace_file(src, "Scopes.kt")
    issue_names = [(issue.name, issue.kind) for issue in report.uncommented_var_decls]
    assert issue_names == [
        ("x", "class"),
        ("y", "class"),
        ("computed", "class"),
    ]
    assert report.var_decls_total == 5


def test_javascript_arrows_destructuring_and_multi_declarator(tmp_path: Path) -> None:
    """Verify JS nested-paren/multiline arrows, destructuring, and multi-declarator statements."""
    src = _write(
        tmp_path,
        "advanced.mjs",
        """export const leaveText = (list = dirtyGroups()) => list.map((g) => g.id).join(",");

const multiArrow = (
    firstArg,
    secondArg
) => {
    const insideArrow = firstArg + secondArg;
    return insideArrow;
};

let width = 1280, scheme = "light"; // viewport width and color scheme
const { alpha, beta: renamedBeta } = configObj;
let first, second = 2;

const EMPTY_STR = ""
const RE = /abc/
const TPL = `hello`
const helper = () => 1
function nextFn() {}
""",
    )

    report = cm.analyze_brace_file(src, "advanced.mjs")
    issue_names = [(issue.name, issue.kind) for issue in report.uncommented_var_decls]
    assert issue_names == [
        ("alpha", "module"),
        ("renamedBeta", "module"),
        ("first", "module"),
        ("second", "module"),
        ("EMPTY_STR", "module"),
        ("RE", "module"),
        ("TPL", "module"),
    ]
    assert report.var_decls_total == 9


def test_cpp_scopes_pointers_initializers_and_multi_var(tmp_path: Path) -> None:
    """Verify C/C++ pointer return funcs, ctor init lists, namespaces, brace inits, and multi-vars."""
    src = _write(
        tmp_path,
        "advanced.h",
        """const uint8_t *readPacket(const uint8_t *buf, int len) {
    int localPacketLen = len;
    return buf;
}

class Reader {
    int pin_; // GPIO chip-select pin
public:
    Reader(int p) : pin_{p} {
        int localCtor = 1;
    }
};

namespace ns {
int globalInNs = 1;
}

static const uint8_t ARR[] = {
    1,
    2
};

int braceInit{0};
uint32_t due = 0, retryMs = 1;
*rawPtr = false;

enum Out : uint8_t { OUT_USB, OUT_NET };
enum class LookupState : uint8_t { IDLE, BUSY };
enum UiState { UI_HOME, UI_SCAN };
struct Empty {};
struct Point { int x = 0; };
union Word { uint16_t u16; };
struct S { int x; } inst;
""",
    )

    report = cm.analyze_brace_file(src, "advanced.h")
    issue_names = [(issue.name, issue.kind) for issue in report.uncommented_var_decls]
    assert issue_names == [
        ("globalInNs", "module"),
        ("ARR", "module"),
        ("braceInit", "module"),
        ("due", "module"),
        ("retryMs", "module"),
        ("inst", "module"),
    ]
    assert report.var_decls_total == 7


def test_generated_and_synced_paths_excluded(tmp_path: Path) -> None:
    """Generated and synced paths must not be flagged for missing variable comments."""
    shared = _write(
        tmp_path,
        "server/spoolwarden/shared_static/app.js",
        "const GENERATED_VAL = 1;\n",
    )
    strings_js = _write(tmp_path, "strings/strings.js", "const STRINGS = {};\n")
    tokens_kt = _write(tmp_path, "android/Tokens.kt", "val TOKEN = 1\n")
    tokens_js = _write(tmp_path, "web-shared/tokens.js", "export const COLOR = '#fff';\n")
    sw_tokens = _write(tmp_path, "android/SpoolwardenTokens.kt", "val SW_TOKEN = 1\n")
    sec_table = _write(tmp_path, "android/SecurityTable.kt", "val SEC_MODE = 1\n")
    theme_init = _write(tmp_path, "tokens/theme-init.js", "const THEME = 'dark';\n")

    assert cm.analyze_brace_file(shared, "server/spoolwarden/shared_static/app.js").uncommented_var_decls == []
    assert cm.analyze_brace_file(strings_js, "strings/strings.js").uncommented_var_decls == []
    assert cm.analyze_brace_file(tokens_kt, "android/Tokens.kt").uncommented_var_decls == []
    assert cm.analyze_brace_file(tokens_js, "web-shared/tokens.js").uncommented_var_decls == []
    assert cm.analyze_brace_file(sw_tokens, "android/SpoolwardenTokens.kt").uncommented_var_decls == []
    assert cm.analyze_brace_file(sec_table, "android/SecurityTable.kt").uncommented_var_decls == []
    assert cm.analyze_brace_file(theme_init, "tokens/theme-init.js").uncommented_var_decls == []


def test_cli_changed_only_and_paths_in_git_repo(
    tmp_path: Path,
    capsys,
    monkeypatch,
) -> None:
    """Verify --changed-only (.mjs, R, D, untracked, --root subdir) and --root/--paths resolution."""
    def _git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test User")

    _write(tmp_path, "sub/keep.py", '"""Doc."""\nKEEP = 1  # ok\n')
    _write(tmp_path, "sub/to_delete.py", '"""Doc."""\nDEL = 1\n')
    _write(tmp_path, "sub/old_name.py", '"""Doc."""\nRENAMED = 1\n')
    _write(tmp_path, "sub/mod.mjs", "export const OK = 1; // ok\n")
    _write(tmp_path, "other/outside.py", '"""Doc."""\nOUTSIDE = 1\n')
    _git("add", ".")
    _git("commit", "-m", "initial")

    # Modify .mjs, rename old_name.py -> new_name.py, delete to_delete.py, add untracked.py.
    _write(tmp_path, "sub/mod.mjs", "export const MODIFIED_MJS = 2;\n")
    _git("mv", "sub/old_name.py", "sub/new_name.py")
    _git("rm", "sub/to_delete.py")
    _write(tmp_path, "sub/untracked.py", '"""Doc."""\nUNTRACKED = 3\n')

    # --root <subdir> --changed-only --var-comments must find mod.mjs, new_name.py, untracked.py.
    exit_sub = cm.main([
        "--root",
        str(tmp_path / "sub"),
        "--var-comments",
        "--changed-only",
        "--json",
    ])
    assert exit_sub == 0
    payload = json.loads(capsys.readouterr().out)
    issue_paths = {(item["path"], item["name"]) for item in payload["uncommented_var_decls"]}
    assert issue_paths == {
        ("mod.mjs", "MODIFIED_MJS"),
        ("new_name.py", "RENAMED"),
        ("untracked.py", "UNTRACKED"),
    }

    # Without --var-comments, .mjs is excluded for backward compatibility.
    exit_compat = cm.main([
        "--root",
        str(tmp_path / "sub"),
        "--changed-only",
        "--json",
    ])
    assert exit_compat == 0
    compat_payload = json.loads(capsys.readouterr().out)
    scanned_paths = {f["path"] for f in compat_payload["top_files"]}
    assert "mod.mjs" not in scanned_paths
    assert "new_name.py" in scanned_paths

    # --root <other> --paths <rel> resolves relative to --root even if CWD has a file of same name.
    monkeypatch.chdir(tmp_path / "other")
    _write(tmp_path, "other/target.py", '"""Doc."""\nIN_CWD = 1\n')
    _write(tmp_path, "sub/target.py", '"""Doc."""\nIN_ROOT = 1\n')
    exit_paths = cm.main([
        "--root",
        str(tmp_path / "sub"),
        "--var-comments",
        "--paths",
        "target.py",
        "--json",
    ])
    assert exit_paths == 0
    paths_payload = json.loads(capsys.readouterr().out)
    assert paths_payload["uncommented_var_decls"] == [
        {"path": "target.py", "line": 2, "name": "IN_ROOT", "kind": "module"}
    ]


def test_cli_var_comments_advisory_and_fail_modes(
    tmp_path: Path,
    capsys,
) -> None:
    """Verify CLI exit codes and JSON/Markdown outputs for --var-comments."""
    bad_file = _write(tmp_path, "bad.py", '"""Doc."""\nUNCOMMENTED = 1\n')
    good_file = _write(tmp_path, "good.py", '"""Doc."""\nCOMMENTED = 1  # purpose\n')

    # Advisory mode exits 0 even when uncommented declarations exist.
    exit_adv = cm.main(["--root", str(tmp_path), "--var-comments", "--paths", str(bad_file), "--json"])
    assert exit_adv == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["totals"]["var_decls_total"] == 1
    assert payload["totals"]["uncommented_var_decls_total"] == 1
    assert payload["totals"]["var_comment_coverage_pct"] == 0.0
    assert payload["uncommented_var_decls"] == [
        {"path": "bad.py", "line": 2, "name": "UNCOMMENTED", "kind": "module"}
    ]

    # Strict gate exits 1 on uncommented declarations and renders Markdown table.
    exit_fail = cm.main([
        "--root",
        str(tmp_path),
        "--var-comments",
        "--fail-on-var-comments",
        "--paths",
        str(bad_file),
        "--markdown",
    ])
    assert exit_fail == 1
    md_out = capsys.readouterr().out
    assert "### Uncommented Module/Class Variable Declarations" in md_out
    assert "`UNCOMMENTED`" in md_out

    # Strict gate exits 0 when all declarations are commented.
    exit_ok = cm.main([
        "--root",
        str(tmp_path),
        "--var-comments",
        "--fail-on-var-comments",
        "--paths",
        str(good_file),
    ])
    assert exit_ok == 0


def test_self_check_passes_cleanly() -> None:
    """The maintainability checker and this test file must pass with 0 missing comments."""
    exit_code = cm.main([
        "--root",
        str(REPO_ROOT),
        "--var-comments",
        "--include-tests",
        "--paths",
        "tools/check_maintainability.py",
        "tests/test_check_maintainability.py",
        "--fail-on-var-comments",
    ])
    assert exit_code == 0
