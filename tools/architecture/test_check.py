"""Offline controls for the checked-in workflow and its two enforcement layers."""
from pathlib import Path
import re
import subprocess
import unittest
from unittest.mock import Mock, patch

import check

SERVER_CONTEXT = re.compile(
    r"""^ *(?:name: +)?['"]?spoolwarden-server-required['"]? *:?(?: *#.*)?$""", re.M
)


def workflow_contract(text):
    header, jobs = text.split("\njobs:\n", 1)
    for line in ("  pull_request:", "  workflow_call:", "  push:",
                 "    branches: [main, unstable, unstable-crowpanel-p4]",
                 "    tags: ['**', '!v*']", "  contents: read"):
        if line not in header.splitlines():
            raise ValueError(line)
    if re.search(r"^ +(?:paths|paths-ignore|branches-ignore):", header, re.M):
        raise ValueError("filtered trigger")
    if "continue-on-error" in jobs:
        raise ValueError("masked failure")
    architecture = jobs.split("  architecture:\n", 1)[1].split("\n  server-shard:", 1)[0]
    for token in ("runs-on: [self-hosted, Linux, X64, testbox-linux]",
                  "persist-credentials: false", "fetch-depth: 0", "set -euo pipefail",
                  "github.event.pull_request.base.sha", "github.event.before",
                  "vars.SW_ARCHITECTURE_REVIEW", '[[ -z "$previous" ]]',
                  '[[ "$ARCH_REVIEW" == "$ARCH_BASE:$tree" ]]',
                  'git show "$ARCH_BASE:tools/architecture/check.py" | python -I -B - --guard',
                  "if: " + "$" + "{{ !cancelled() && steps.architecture_python.outcome == 'success' }}",
                  "run: python -B tools/architecture/check.py"):
        if not any(line.strip() == token if token.startswith(("git ", "run:", "if:", "[["))
                   else token in line for line in architecture.splitlines()):
            raise ValueError(token)
    if re.search(r"^    if:", architecture, re.M):
        raise ValueError("conditional job")
    if jobs.count("\n  test:\n") != 1:
        raise ValueError("missing or duplicate Server aggregate")
    gate = re.split(r"^  \S", jobs.split("\n  test:\n", 1)[1], maxsplit=1, flags=re.M)[0]
    names = re.findall(r"^    name:.*$", gate, re.M)
    if names != ["    name: spoolwarden-server-required"]:
        raise ValueError("unexpected Server check name")
    if len(SERVER_CONTEXT.findall(jobs)) != 1:
        raise ValueError("duplicate Server check name")
    if ("needs: [server-shard, server-audit, other-suites, architecture]" not in gate
            or "always()" not in gate or "needs.*.result" not in gate
            or '[ "$r" = success ] || exit 1' not in gate):
        raise ValueError("missing gate")


class Workflow(unittest.TestCase):
    def test_real_workflow_and_broken_variants(self):
        text = Path(check.WORKFLOW).read_text(encoding="utf-8")
        workflow_contract(text)
        for other in Path(check.WORKFLOW).parent.glob("*.y*ml"):
            if other != Path(check.WORKFLOW):
                self.assertNotRegex(other.read_text(encoding="utf-8"), SERVER_CONTEXT, str(other))
        name = "    name: spoolwarden-server-required"
        for old, new in ((name, ""), (name, name + "-changed"),
                         (name, name + "\n" + name),
                         ("  architecture:\n", "  architecture:\n" + name + "\n"),
                         ("  pull_request:", "  pull_request:\n    paths: ['src/**']"),
                         ("  workflow_call:", ""), ("  push:", ""),
                         ("other-suites, architecture]", "other-suites]"),
                         ("--guard", "--guard || true"),
                         ("  architecture:\n", "  architecture:\n    if: false\n"),
                         ("persist-credentials: false", "persist-credentials: true"),
                         ("python -B tools/architecture/check.py", "true"),
                         ("$ARCH_BASE:$tree", "$tree"),
                         ("exit 1", "exit 0")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                workflow_contract(text.replace(old, new))


class TrustedSelection(unittest.TestCase):
    """Run just the workflow selector with synthetic history and no Git process."""

    parent = "a" * 40
    head = "b" * 40
    later = "c" * 40

    def select(self, ref, *, main="", unstable="", parent=parent, ancestor=True,
               before="0" * 40, event="push", expected=True):
        text = Path(check.WORKFLOW).read_text(encoding="utf-8")
        selector = text.split("# Begin trusted base selection\n", 1)[1].split(
            "# End trusted base selection", 1)[0]
        # Only shell builtins are available to the snippet. Never consult a
        # checkout, network, credentials or the test runner's real refs.
        stubs = r"""
set -euo pipefail
git() {
  case "$*" in
    "rev-parse --verify HEAD^{commit}"|"rev-parse --verify $GITHUB_SHA^{commit}")
      echo "$GITHUB_SHA" ;;
    "rev-parse --verify HEAD^1") [[ -n "$PARENT" ]] && echo "$PARENT" ;;
    "rev-list --first-parent refs/remotes/origin/main") printf '%s\n' "$MAIN" ;;
    "rev-list --first-parent refs/remotes/origin/unstable") printf '%s\n' "$UNSTABLE" ;;
    "cat-file -e $PARENT^{commit}") return 0 ;;
    "merge-base --is-ancestor $PARENT HEAD") [[ "$ANCESTOR" == yes ]] ;;
    *) return 96 ;;
  esac
}
grep() {
  [[ "$1" == -Fx ]] || return 97
  local line found=1
  while read -r line; do
    if [[ "$line" == "$2" ]]; then found=0; fi
  done
  return "$found"
}
"""
        result = subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-c",
             stubs + selector + '\nprintf "%s" "$ARCH_BASE"'],
            capture_output=True, text=True, timeout=5,
            env={"PATH": "/dev/null", "GITHUB_EVENT_NAME": event,
                 "GITHUB_REF": ref, "GITHUB_SHA": self.head, "PR_BASE": self.parent,
                 "BEFORE": before, "MAIN": main, "UNSTABLE": unstable,
                 "PARENT": parent, "ANCESTOR": "yes" if ancestor else "no"})
        if expected:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, self.parent)
        else:
            self.assertNotEqual(result.returncode, 0)

    def test_reviewed_tags_ignore_later_cleanup(self):
        for ref in ("refs/tags/v1", "refs/tags/snapshot"):
            self.select(ref, main=self.head, unstable=self.later)
            self.select(ref, main=self.later + "\n" + self.head, unstable="")
        self.select("refs/tags/snapshot", unstable=self.later + "\n" + self.head)

    def test_untrusted_and_unrelated_history(self):
        self.select("refs/tags/v1", unstable=self.head, expected=False)
        self.select("refs/tags/snapshot", main=self.later, expected=False)
        self.select("refs/tags/v1", main=self.head, parent="", expected=False)
        self.select("refs/tags/v1", main=self.head, ancestor=False, expected=False)

    def test_branch_creation_needs_independent_parent(self):
        self.select("refs/heads/unstable", main=self.parent)
        self.select("refs/heads/main", unstable=self.parent)
        self.select("refs/heads/unstable", unstable=self.parent, expected=False)
        self.select("refs/heads/unstable-crowpanel-p4", unstable=self.parent)
        self.select("refs/heads/unstable", before=self.parent)
        self.select("refs/pull/7/merge", event="pull_request")


class Policy(unittest.TestCase):
    base = "a" * 40
    tree = "b" * 40
    old = b'[{"edge":"old","owner":"A"}]'

    def compare(self, candidate, *, change=b"", review="", owner=0):
        def read(*args):
            if args[0] == "cat-file":
                return b"commit\n"
            if args[0] == "show":
                if args[1].endswith("/references.json"):
                    return b"{}"
                if args[1] == "HEAD:" + check.EXCEPTIONS[owner]:
                    return candidate
                return self.old
            if args[0] == "diff":
                return change + b"\0"
            if args == ("rev-parse", "HEAD^{tree}"):
                return self.tree.encode()
            self.fail(args)
        with patch.object(check, "git", side_effect=read):
            check.guard(self.base, review)

    def test_removals_and_key_order(self):
        for index, name in enumerate(check.EXCEPTIONS):
            self.compare(b"[]", change=name.encode(), owner=index)
            self.compare(b'[{"owner":"A","edge":"old"}]', owner=index)

    def test_new_or_modified_records_cannot_be_approved(self):
        for index in range(2):
            for content in (b'[{"edge":"*","owner":"A"}]',
                            b'[{"edge":"old","owner":"A"},{"edge":"new"}]'):
                with self.assertRaises(ValueError):
                    self.compare(content, owner=index, review=self.base + ":" + self.tree)

    def test_genuine_reintroduction_after_parent_removed_record(self):
        removed = self.old
        self.old = b"[]"
        with self.assertRaisesRegex(ValueError, "new or changed"):
            self.compare(removed, review=self.base + ":" + self.tree)

    def test_bad_records(self):
        for content in (b"{}", b"[{}]", b"[null]", b'[{"a":1,"a":2}]',
                        b'[{"a":1},{"a":1}]', b'[{"a":NaN}]', b"\xff"):
            with self.assertRaises(ValueError):
                check.records(content)

    def test_review_bound_to_base_and_full_tree(self):
        for path in (check.WORKFLOW, "tools/architecture/hub.py",
                     "tools/architecture/surfaces/policy.json"):
            for wrong in ("", self.tree, self.tree + ":" + self.base):
                with self.assertRaises(ValueError):
                    self.compare(self.old, change=path.encode(), review=wrong)
            self.compare(self.old, change=path.encode(), review=self.base + ":" + self.tree)

    def test_unavailable_base(self):
        with self.assertRaises(ValueError):
            check.guard("0" * 40, "")
        with patch.object(check, "git", side_effect=subprocess.CalledProcessError(1, "git")):
            with self.assertRaises(subprocess.CalledProcessError):
                check.guard(self.base, "")


class Runner(unittest.TestCase):
    def test_required_inputs(self):
        check.validate()
        for name in check.REQUIRED:
            with patch.object(Path, "is_file", lambda path: path != Path(name)):
                with self.assertRaises(ValueError):
                    check.validate()

    def test_no_short_circuit(self):
        for failure in (None, 0, 1, 2, 3):
            returns = [Mock(returncode=int(failure == i)) for i in range(3)]
            error = ValueError("missing data") if failure == 3 else None
            with patch.object(check, "validate", side_effect=error), \
                    patch.object(check.subprocess, "run", side_effect=returns) as run, \
                    patch.object(check.sys, "stderr"):
                self.assertEqual(check.main(), int(failure is not None))
            self.assertEqual([call.args[0] for call in run.call_args_list], [
                [check.sys.executable, "-B", str(check.ROOT / "hub.py")],
                [check.sys.executable, "-B", str(check.ROOT / "surfaces.py")],
                [check.sys.executable, "-B", "-m", "unittest", "discover",
                 "-s", str(check.ROOT), "-p", "test_*.py"],
            ])
