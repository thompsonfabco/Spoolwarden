"""Exercise the existing release format from a component inside a larger repository."""

import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[1]


def test_nested_checkout_builds_component_only_bundle(tmp_path):
    repository = tmp_path / "hub"
    reader = repository / "services" / "vision"
    reader.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repository)], check=True)

    for name in ("tools/build_release.py", "tools/sign_release.py", "install/spoolwarden-vision.sh",
                 "configs/base-model.json", "LICENSE", "THIRD-PARTY.md"):
        dest = reader / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(COMPONENT / name, dest)

    (repository / "hub-only.txt").write_text("not a reader file", encoding="utf-8")
    subprocess.run(["git", "-C", str(repository), "add", "--", "."], check=True)

    # Inputs are inert fixtures: no weights, private data or release key are needed.
    assets = ("detector_rfdetr_n.onnx", "visual_multihead.onnx", "text_parser.npz")
    cpu = reader / "models" / "cpu"
    cpu.mkdir(parents=True)
    for name in assets:
        (cpu / name).write_bytes(b"fixture")
    gpu = reader / "models" / "gpu" / "qwen25_vl_7b_filament_lora"
    gpu.mkdir(parents=True)
    (gpu / "adapter_model.safetensors").write_bytes(b"fixture")
    (reader / "private photo.jpg").write_bytes(b"not a release input")

    subprocess.run(
        [sys.executable, "-c", "from build_release import build_release; build_release('9.8.7')"],
        cwd=reader / "tools",
        check=True,
    )
    release = reader / "release" / "v9.8.7"
    code_name = "spoolwarden-vision-9.8.7.tar.gz"
    with tarfile.open(release / code_name) as archive:
        assert set(archive.getnames()) == {
            f"spoolwarden-vision-9.8.7/{relative}" for relative in (
                "tools/build_release.py", "tools/sign_release.py", "install/spoolwarden-vision.sh",
                "configs/base-model.json", "LICENSE", "THIRD-PARTY.md",
            )
        }

    manifest = json.loads((release / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "9.8.7"
    assert manifest["tiers"]["cpu"]["assets"] == [code_name, *assets]
    assert manifest["tiers"]["gpu"]["assets"] == [
        code_name, "qwen25_vl_7b_filament_lora.tar.gz", "base-model.json",
    ]
    for line in (release / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, path = line.split("  ", 1)
        assert hashlib.sha256((release / path).read_bytes()).hexdigest() == digest
