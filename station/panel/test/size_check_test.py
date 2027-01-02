"""Tests for ../size_check.py: python -I test/size_check_test.py (from station/panel).

The script is what stops a build whose program no longer fits the panel's app slot; build.sh runs it as these do.
"""
import os
import struct
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "size_check.py")  # under test
SLOT = 1310720  # the panel's app slot, bytes
NVS = (0x01, 0x02, 0x5000)  # a data partition: type, subtype, size
FACTORY = (0x00, 0x00, SLOT)  # the first app slot of a table without OTA
OTA_0 = (0x00, 0x10, SLOT)  # the first app slot of a table with OTA
OTA_1 = (0x00, 0x11, 4 * SLOT)  # the second OTA slot, which must not be measured against
MD5 = b"\xeb\xeb" + b"\xff" * 30  # the entry that ends a real table


def table(*entries):
    """A binary partition table: one 32-byte entry per (type, subtype, size)."""
    return b"".join(struct.pack("<HBBII16sI", 0x50AA, t, s, 0x10000, size, b"x", 0) for t, s, size in entries)


class SizeCheck(unittest.TestCase):
    def run_check(self, used, partitions, limit=None, args=None):
        """Runs the script on a program of `used` bytes and that table; `args` replaces the two file names."""
        with tempfile.TemporaryDirectory() as work:
            program, parts = os.path.join(work, "firmware.bin"), os.path.join(work, "partitions.bin")
            if used is not None:
                with open(program, "wb") as f:
                    f.truncate(used)
            if partitions is not None:
                with open(parts, "wb") as f:
                    f.write(partitions)
            env = dict(os.environ)
            env.pop("SPOOLWARDEN_PANEL_MAX_PERCENT", None)
            if limit is not None:
                env["SPOOLWARDEN_PANEL_MAX_PERCENT"] = limit
            names = [program, parts] if args is None else args
            return subprocess.run([sys.executable, "-I", SCRIPT, *names], env=env, capture_output=True, text=True,
                                  timeout=60)

    def test_limit_at_one_under_and_one_over(self):
        # 95 % of the slot is 1245184 bytes exactly
        for used, code in ((0, 0), (1245183, 0), (1245184, 0), (1245185, 1), (SLOT, 1), (SLOT + 1, 1)):
            with self.subTest(used=used):
                done = self.run_check(used, table(NVS, FACTORY))
                self.assertEqual(done.returncode, code, done.stderr)

    def test_the_fill_is_printed_either_way(self):
        ok = self.run_check(655360, table(FACTORY))
        self.assertIn("655360 of 1310720 bytes", ok.stdout)
        self.assertIn("50.0%", ok.stdout)
        self.assertTrue(ok.stdout.startswith("ok:"))
        over = self.run_check(SLOT, table(FACTORY))
        self.assertIn("FAIL", over.stderr)
        self.assertIn("100.0%", over.stderr)
        self.assertEqual(over.stdout, "")

    def test_limit_from_the_environment(self):
        for used, limit, code in ((655360, "50", 0), (655361, "50", 1), (SLOT, "100", 0), (1, "0", 1)):
            with self.subTest(used=used, limit=limit):
                self.assertEqual(self.run_check(used, table(FACTORY), limit).returncode, code)

    def test_the_first_app_slot_is_measured(self):
        for name, parts in (("factory", table(NVS, FACTORY, OTA_1)), ("ota_0", table(NVS, OTA_0, OTA_1)),
                            ("ota_1 listed first", table(OTA_1, OTA_0))):
            with self.subTest(name):
                done = self.run_check(1000, parts)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("of %d bytes" % SLOT, done.stdout)

    def test_bad_input_is_exit_2_not_a_pass(self):
        padding = b"\xff" * 64
        cases = {
            "no app partition": (1, table(NVS) + padding),
            "only ota_1": (1, table(OTA_1)),
            "empty table": (1, b""),
            "half an entry": (1, table(FACTORY)[:31]),
            "entry after the end marker": (1, table(NVS) + MD5 + table(FACTORY)),
            "no table file": (1, None),
            "no program file": (None, table(FACTORY)),
        }
        for name, (used, parts) in cases.items():
            with self.subTest(name):
                done = self.run_check(used, parts)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn("size check:", done.stderr)

    def test_bad_limit_and_bad_arguments(self):
        self.assertEqual(self.run_check(1, table(FACTORY), "most").returncode, 2)
        for args in ([], ["one"], ["a", "b", "c"]):
            with self.subTest(args=args):
                self.assertEqual(self.run_check(1, table(FACTORY), args=args).returncode, 2)


if __name__ == "__main__":
    unittest.main()
