"""Guard test: no unbounded `request.json()`, `request.body()`, `request.form()`, or `request.stream()` outside `http_body.py`."""
from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG = ROOT / "server" / "spoolwarden"

# Dated exception list (2026-11-23): only bounded multipart form() calls with explicit max_files/max_fields
# or the login form (web/auth.py). No request.json() or request.body() is allowed outside http_body.py.
BOUNDED_FORM_FILES = {
    "server/spoolwarden/api/routes_intake.py",  # request.form(max_files=intake.MAX_PHOTOS, max_fields=10)
    "server/spoolwarden/web/intake/upload.py", # request.form(max_files=intake.MAX_PHOTOS, max_fields=10)
}
AUTH_FORM_FILE = "server/spoolwarden/web/auth.py"  # login form; Starlette default multipart cap

# Known bounded request.stream() consumers outside http_body.py.
STREAM_EXCEPTIONS = {
    ("server/spoolwarden/api/routes_spools.py", "_import_csv"),
    ("server/spoolwarden/profiles_api.py", "_read_capped"),
    ("server/spoolwarden/profiles_api.py", "_StreamReader.__init__"),
    ("server/spoolwarden/setup_console/backup_tab.py", "upload_zip"),
    ("server/spoolwarden/setup_console/history_tab.py", "_import_csv"),
    ("server/spoolwarden/setup_console/inventory_tab.py", "upload"),  # inventory file upload, capped at MAX_UPLOAD
}


def _is_request_annotation(ann: ast.expr | None) -> bool:
    if ann is None:
        return False
    if isinstance(ann, ast.Name):
        return ann.id == "Request"
    if isinstance(ann, ast.Attribute):
        return ann.attr == "Request"
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        return ann.value == "Request" or ann.value.endswith(".Request")
    return False


class _BodyReadVisitor(ast.NodeVisitor):
    def __init__(self, rel: str):
        self.rel = rel
        self.scope: list[tuple[str, str]] = []
        self.req_stack: list[set[str]] = [{"request", "req"}]
        self.bad: list[str] = []

    def _current_fn(self) -> str:
        if len(self.scope) >= 2 and self.scope[-2][0] == "class" and self.scope[-1][0] == "func":
            return f"{self.scope[-2][1]}.{self.scope[-1][1]}"
        for kind, name in reversed(self.scope):
            if kind == "func":
                return name
        return "<module>"

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef):
        req_names = set(self.req_stack[-1])
        all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        if node.args.vararg is not None:
            all_args.append(node.args.vararg)
        if node.args.kwarg is not None:
            all_args.append(node.args.kwarg)
        for arg in all_args:
            if _is_request_annotation(arg.annotation):
                req_names.add(arg.arg)
            elif arg.arg not in ("request", "req"):
                req_names.discard(arg.arg)
        self.scope.append(("func", node.name))
        self.req_stack.append(req_names)
        self.generic_visit(node)
        self.req_stack.pop()
        self.scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef):
        self.scope.append(("class", node.name))
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._visit_fn(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._visit_fn(node)

    def visit_Assign(self, node: ast.Assign):
        if isinstance(node.value, ast.Name) and node.value.id in self.req_stack[-1]:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.req_stack[-1].add(target.id)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        if isinstance(node.target, ast.Name) and (
            _is_request_annotation(node.annotation)
            or (isinstance(node.value, ast.Name) and node.value.id in self.req_stack[-1])
        ):
            self.req_stack[-1].add(node.target.id)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("json", "body", "form", "stream"):
            target = node.func.value
            name = (
                target.id if isinstance(target, ast.Name)
                else target.attr if isinstance(target, ast.Attribute)
                else None
            )
            if name in self.req_stack[-1]:
                attr = node.func.attr
                if attr == "form":
                    if self.rel == AUTH_FORM_FILE:
                        pass
                    elif self.rel in BOUNDED_FORM_FILES:
                        kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
                        if not {"max_files", "max_fields"}.issubset(kw_names):
                            self.bad.append(
                                f"{self.rel}:{node.lineno}: {name}.form() missing max_files/max_fields"
                            )
                    else:
                        self.bad.append(f"{self.rel}:{node.lineno}: {name}.form()")
                elif attr == "stream":
                    fn = self._current_fn()
                    if (self.rel, fn) not in STREAM_EXCEPTIONS:
                        self.bad.append(f"{self.rel}:{node.lineno}: {name}.stream() in {fn}")
                else:
                    self.bad.append(f"{self.rel}:{node.lineno}: {name}.{attr}()")
        self.generic_visit(node)


def test_no_unbounded_request_body_reads_outside_http_body():
    bad = []
    for p in sorted(PKG.rglob("*.py")):
        if "_vendor" in p.parts or p.name == "http_body.py":
            continue
        rel = p.relative_to(ROOT).as_posix()
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
        visitor = _BodyReadVisitor(rel)
        visitor.visit(tree)
        bad.extend(visitor.bad)
    assert not bad, "Unbounded request body reads outside http_body.py:\n" + "\n".join(bad)


def test_nested_closure_inherits_outer_request_alias():
    src = (
        "async def outer(r: Request):\n"
        "    async def inner():\n"
        "        return await r.json()\n"
        "    return await inner()\n"
    )
    visitor = _BodyReadVisitor("server/spoolwarden/example.py")
    visitor.visit(ast.parse(src, filename="example.py"))
    assert visitor.bad == ["server/spoolwarden/example.py:3: r.json()"]
