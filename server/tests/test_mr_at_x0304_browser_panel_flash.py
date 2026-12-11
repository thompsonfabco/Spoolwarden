"""MR-AT-X0304 / RTA-X0304: the browser's "Flash a device" write of the intake panel keeps the panel's Wi-Fi set-up (NVS)
when the panel already runs this image's layout (station/panel_flash.py does the same from the panel's version).

The page's own writeFirmwareToPort (setup_flash_serial.js) runs in node against a fake esptool loader that holds a 4 MiB
flash: readFlash returns its bytes, writeFlash erases the 4 KiB sectors it covers and writes, like the real stub. The image
is the bundled station/panel/firmware/intake-panel.bin. No device."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]                       # the checkout
STATIC = ROOT / "server" / "spoolwarden" / "setup_static"          # the setup page's scripts
PANEL = ROOT / "station" / "panel" / "firmware"                    # the bundled panel images

# node script: the page's writeFirmwareToPort against a fake loader with a 4 MiB flash
DRIVER = r"""
const fs = require("fs");
let src = fs.readFileSync(process.argv[2], "utf8")
  .replace(/^\s*import\s+[\s\S]*?from\s+["'][^"']+["'];\s*/gm, "")
  .replace(/^\s*export\s+(?=(?:const|let|var|function|async\s+function|class)\b)/gm, "")
  .replace('await import("/setup/esptool.bundle.js")', "globalThis.FAKE_ESPTOOL");
const image = new Uint8Array(fs.readFileSync(process.argv[3]));
const sc = JSON.parse(process.argv[4]);
const flash = new Uint8Array(4 << 20).fill(0xff);
if (sc.board !== "blank") flash.set(image, 0);                       // a panel programmed with this image
const NVS = [0x9000, 0xe000];
if (sc.board !== "blank") for (let i = NVS[0]; i < NVS[0] + 64; i++) flash[i] = 0x5a;   // its saved Wi-Fi set-up
if (sc.board === "other_layout") flash[0x8000 + 32 + 4] ^= 0x01;     // a partition table of another layout
const writes = [];
globalThis.SW = { t: (k) => k };
globalThis.FAKE_ESPTOOL = {
  Transport: class { constructor() {} async disconnect() {} },
  ESPLoader: class {
    async main() {}
    async readFlash(addr, size) { if (sc.read_fails) throw new Error("read"); return flash.slice(addr, addr + size); }
    async writeFlash(o) {
      for (const f of o.fileArray) {
        writes.push({ address: f.address, length: f.data.length });
        const a = f.address & ~0xfff, b = (f.address + f.data.length + 0xfff) & ~0xfff;
        flash.fill(0xff, a, b); flash.set(f.data, f.address);
        o.reportProgress(0, f.data.length, f.data.length);
      }
    }
    async after() {}
  },
};
eval(src + `
(async () => {
  await writeFirmwareToPort({}, image, () => {}, () => {}, () => {}, () => {}, sc.keep);
  const nvsKept = flash.subarray(NVS[0], NVS[0] + 64).every((x) => x === 0x5a);
  const program = image.subarray(0x10000);
  const programOk = flash.subarray(0x10000, 0x10000 + program.length).every((x, i) => x === program[i]);
  const headOk = flash.subarray(0, 0x9000).every((x, i) => x === image[i]);
  console.log(JSON.stringify({ writes, nvsKept, programOk, headOk }));
})();`);
"""


def _run(tmp_path, **scenario) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.fail("node is required for this test (the page's own flash code runs in it)")
    driver = tmp_path / "driver.js"
    driver.write_text(DRIVER, encoding="utf-8")
    out = subprocess.run([node, str(driver), str(STATIC / "setup_flash_serial.js"), str(PANEL / "intake-panel.bin"),
                          json.dumps(scenario)], capture_output=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_x0304_reflash_of_a_programmed_panel_keeps_its_wifi_setup(tmp_path):
    r = _run(tmp_path, board="programmed", keep=True)
    assert r["writes"] == [{"address": 0x10000, "length": (PANEL / "intake-panel-program.bin").stat().st_size}]
    assert r["nvsKept"] and r["programOk"] and r["headOk"]


def test_x0304_blank_board_gets_the_whole_image(tmp_path):
    r = _run(tmp_path, board="blank", keep=True)
    assert r["writes"] == [{"address": 0, "length": (PANEL / "intake-panel.bin").stat().st_size}]
    assert r["programOk"] and r["headOk"]


def test_x0304_other_layout_gets_the_whole_image(tmp_path):
    r = _run(tmp_path, board="other_layout", keep=True)
    assert r["writes"][0]["address"] == 0 and r["headOk"] and not r["nvsKept"]


def test_x0304_unreadable_board_falls_back_to_the_whole_image(tmp_path):
    r = _run(tmp_path, board="programmed", keep=True, read_fails=True)
    assert r["writes"][0]["address"] == 0 and r["programOk"]


def test_x0304_printer_station_path_is_unchanged(tmp_path):
    r = _run(tmp_path, board="programmed", keep=False)                   # the Tag Reader: whole image, then FK-SET
    assert r["writes"] == [{"address": 0, "length": (PANEL / "intake-panel.bin").stat().st_size}]


def test_the_program_image_is_the_whole_image_from_0x10000():
    whole, program = (PANEL / "intake-panel.bin").read_bytes(), (PANEL / "intake-panel-program.bin").read_bytes()
    assert whole[0x10000:] == program
