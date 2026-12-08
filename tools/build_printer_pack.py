"""Build the signed-bootstrap tarball and Moonraker's flat ZIP from one payload."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import zipfile

REPO = "thompsonfabco/Spoolwarden"
ASSET = "spoolwarden-printer-pack.zip"


def _split(text: str, header: str) -> tuple[str, str]:
    before, marker, after = text.partition(header)
    if not marker:
        raise ValueError(f"missing printer pack config section: {header}")
    return before, marker + after


def build(source: Path, output: Path, version: str) -> None:
    if not re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:[-.][A-Za-z0-9.-]+)?", version):
        raise ValueError("invalid printer pack release tag")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="spoolwarden-pack-") as tmp:
        pack = Path(tmp) / "fk-printer-pack"
        shutil.copytree(source, pack, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))
        for document in ("LICENSE", "THIRD-PARTY.md"):
            legal = source.resolve().parent / document
            if legal.is_file():
                shutil.copyfile(legal, pack / document)
        runtime = pack / "runtime"
        runtime.mkdir()
        source_cfg = pack / "cfg"
        spool = (source_cfg / "fk_spool.cfg").read_text(encoding="utf-8")
        before, feedback = _split(spool, "[gcode_macro _SW_SCAN_OK]")
        feedback, after = _split(feedback, "[gcode_macro _SW_ON_SPOOL_SET]")
        (runtime / "fk_spool.cfg").write_text(before + after, encoding="utf-8")
        (runtime / "fk_scan_feedback.cfg").write_text(feedback, encoding="utf-8")
        for name, header in (("fk_spool_check", "[gcode_macro SW_SPOOL_CHECK]"),
                             ("fk_load_temp", "[gcode_macro _SW_LOAD_LOOKUP]")):
            glue, macros = _split((source_cfg / (name + ".cfg")).read_text(encoding="utf-8"), header)
            (runtime / (name + ".cfg")).write_text(macros, encoding="utf-8")
            (runtime / (name + "_command.cfg")).write_text(glue, encoding="utf-8")
        owner, project = REPO.split("/")
        (pack / "release_info.json").write_text(json.dumps({
            "project_name": project, "project_owner": owner,
            "version": "v" + version.removeprefix("v"), "asset_name": ASSET,
        }, indent=2) + "\n", encoding="utf-8")

        def portable(info: tarfile.TarInfo) -> tarfile.TarInfo:
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o755 if info.isdir() or info.mode & 0o100 else 0o644
            return info

        with tarfile.open(output / "fk-printer-pack.tar.gz", "w:gz") as archive:
            archive.add(pack, arcname="fk-printer-pack", filter=portable)
        with zipfile.ZipFile(output / ASSET, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(pack.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(pack).as_posix())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("printer-pack"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    build(args.source, args.output, args.version)
