"""Synthetic quotations and frozen Git comparisons. No product imports."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import check
from references import expand, inventory


class Sources(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.folder = self.root / "tools/architecture/hub"
        self.folder.mkdir(parents=True)
        self.table = self.folder / "references.json"
        self.source = self.root / "source"
        self.token = r"whole\1"
        self.source.write_bytes(("\ufeffheader\r\n🌐" + self.token + "!").encode())
        self.anchor = dict(path="source", line=2, column=2, length=len(self.token),
                           sha256=sha256(self.token.encode()).hexdigest())
        self.write()

    def write(self, **changes):
        self.table.write_text(json.dumps({"role": {**self.anchor, **changes}}), encoding="utf-8")

    def test_unicode_repeated_literal_slots_and_display(self):
        raw = {"[[ref:role]]": ["[[ref:role]]+[[ref:role]]", None, 3]}
        expected = {self.token: [self.token + "+" + self.token, None, 3]}
        self.assertEqual(expand(raw, self.folder), expected)
        (self.folder / "policy.json").write_text(json.dumps(raw), encoding="utf-8")
        view = inventory(self.folder)
        self.assertEqual(view["declarations"]["policy.json"], expected)
        self.assertEqual(view["references"]["role"], {**self.anchor, "uses": 3, "value": self.token})

    def test_missing_changed_or_short_source(self):
        for content in ("header\n🌐other", "header\n🌐whole\\2!", "header"):
            self.source.write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError):
                expand("[[ref:role]]", self.folder)
        self.source.unlink()
        with self.assertRaises(ValueError):
            expand("[[ref:role]]", self.folder)

    def test_redirected_source_and_parent(self):
        (self.root / "alias").symlink_to(self.source)
        (self.root / "link").symlink_to(self.root, target_is_directory=True)
        for path in ("alias", "link/source"):
            self.write(path=path)
            with self.assertRaises(ValueError):
                expand("[[ref:role]]", self.folder)

    def test_invalid_anchor(self):
        for changes in (dict(line=True), dict(column=0), dict(length=-1), dict(length=100),
                        dict(sha256="A" * 64), dict(extra="field"), dict(column=1),
                        dict(path="../source"), dict(path="./source"), dict(path="/source"),
                        dict(path="tools/architecture/hub/references.json")):
            self.write(**changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                expand("[[ref:role]]", self.folder)

    def test_missing_unknown_and_unused(self):
        for text in ("[[ref:none]]", "[[ref:Role]]", "[[ref:role]"):
            with self.assertRaises(ValueError):
                expand(text, self.folder)
        with self.assertRaisesRegex(ValueError, "unused"):
            inventory(self.folder)
        self.table.unlink()
        with self.assertRaises(ValueError):
            expand([], self.folder)

    def test_duplicate_raw_and_expanded_keys(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            expand({"[[ref:role]]": 1, self.token: 2}, self.folder)
        (self.folder / "policy.json").write_text('{"x":0,"x":1}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            inventory(self.folder)
        self.table.write_text('{"role":{},"role":{}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            expand({}, self.folder)


class TrustedBindings(unittest.TestCase):
    def test_approval_cannot_rebind_or_drop_a_retained_slot(self):
        base, tree = "a" * 40, "b" * 40
        original = {"role": {"sha256": "c" * 64}}
        approval = base + ":" + tree

        def read(*args):
            if args[0] == "cat-file":
                return b"commit\n"
            if args[0] == "show":
                if args[1].endswith("/exceptions.json"):
                    return b'[{"site":"[[ref:role]]"}]'
                return json.dumps(candidate if args[1] == "HEAD:" + path else original).encode()
            if args[0] == "diff":
                return path.encode() + b"\0"
            if args[0] == "rev-parse":
                return tree.encode()
            self.fail(args)

        with patch.object(check, "git", side_effect=read):
            for owner in check.OWNERS:
                path = f"tools/architecture/{owner}/references.json"
                candidate = original
                check.guard(base, approval)
                with self.assertRaisesRegex(ValueError, "review required"):
                    check.guard(base, "")
                for candidate in ({}, {"role": {"sha256": "d" * 64}}):
                    with self.assertRaises(ValueError):
                        check.guard(base, approval)
