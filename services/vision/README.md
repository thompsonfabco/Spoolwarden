# Spoolwarden Vision

Local recognition service for filament spool and box labels, used by Spoolwarden. Its API accepts Spoolman-compatible filament and vendor records. Supports CPU (ONNX) and optional GPU (vision-language model) inference.

Licensed under **GNU General Public License v3.0 (GPL-3.0-or-later)** — see [LICENSE](LICENSE) and [THIRD-PARTY.md](THIRD-PARTY.md).

> **Important:** Review recognition results before saving inventory records. This project is an independent open-source tool and is not affiliated with or endorsed by any filament manufacturer.

## Features

- **CPU Hybrid Tier (`cpu`):** Runs without PyTorch or CUDA using `RF-DETR-N` (Apache-2.0 ONNX) + `RapidOCR` (with circular polar unwarping for spool flange labels) + `MobileNetV3-Large` multi-head classifier (ONNX) + CIE LAB color-space hex estimator + catalog-constrained matching. Automatically uses ONNX Runtime hardware acceleration (`CUDAExecutionProvider`, `OpenVINOExecutionProvider`, `DmlExecutionProvider`, `ROCMExecutionProvider`, `CoreMLExecutionProvider`) when available, falling back to multi-threaded `CPUExecutionProvider`.
- **GPU VLM Tier (`gpu`):** `Qwen/Qwen2.5-VL-7B-Instruct` (Apache-2.0, pinned by revision and SHA-256 in `base-model.json`) quantized in 4-bit NF4 (`bitsandbytes`) with fine-tuned LoRA adapters for 6 GB+ CUDA GPUs, automatically unloading from VRAM after idle timeout.
- **HTTP API Contract v1:** Localhost REST daemon (`127.0.0.1:7915` by default) serving `GET /v1/health`, `POST /v1/read`, and `POST /v1/revise` with Spoolman-aligned item schemas, per-item `confidence`, and `field_confidence` (see [docs/api-contract.md](docs/api-contract.md)).
- **XML-Native Storage:** Catalogs (`data/catalog/filament_catalog.xml`), configs (`configs/*.xml`), and internal representations use UTF-8 XML.

## Training Data & Held-Out Accuracy

Models were trained on a private corpus combining spool and box photos supplied by the maintainer, public product/community photos, and algorithmically generated synthetic label renders. None of the training or evaluation photos are redistributed in this repository or in release assets.

Evaluated on a held-out real-world test split (excluded from all training sets):

| Tier | Samples | Vendor Exact | Base Material | Product Line | Sealed State | Mean Latency |
|---|---|---|---|---|---|---|
| **CPU Hybrid** (`RF-DETR-N` + `MobileNetV3-Large` + `RapidOCR`) | 44 | 84.09% | 95.45% | 93.18% | 79.55% | 6.16 s |
| **GPU VLM** (`Qwen2.5-VL-7B-Instruct` 4-bit NF4 LoRA) | 24 | 91.67% | 91.67% | 95.83% | 83.33% | 42.65 s (incl. cold load) |

Source development lives in `services/vision/` in the Spoolwarden repository.
The [existing Vision releases](https://github.com/thompsonfabco/spoolwarden-vision/releases) continue to serve
Hub-managed and standalone installs. See the [source and release migration guide](../../docs/architecture/VISION_REPOSITORY_MOVE.md)
for packaging and release maintenance.

## Installation (Ubuntu Linux)

For a reader managed by an existing Spoolwarden Hub, run `sudo spoolwarden local-intake install` and follow the [Hub setup instructions](../../docs/user-guide.md). For standalone installation from this source tree, run the following from `services/vision/`:

```bash
sudo bash install/spoolwarden-vision.sh \
  --tier auto \
  --port 7915 \
  --bind 127.0.0.1 \
  --user spoolwarden-vision \
  --prefix /opt/spoolwarden-vision
```

Installer flags:
- `--tier <cpu|gpu|auto>`: Inference tier (`auto` detects `nvidia-smi`; `cpu` detects ONNX Runtime accelerators such as OpenVINO or CUDA runtime and falls back to CPU).
- `--port <PORT>`: HTTP listen port (default `7915`).
- `--bind <ADDRESS>`: Bind address (default `127.0.0.1`).
- `--user <USER>`: System user to run the systemd service.
- `--prefix <DIR>`: Install directory (default `/opt/spoolwarden-vision`).
- `--assets <DIR>`: Directory of pre-downloaded and verified model assets.
- `--uninstall`: Stop and remove the systemd unit and install directory.

## Local Development & CLI

From `services/vision/` on Linux:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"

# Run unit and daemon tests
pytest -v

# Start HTTP daemon
spoolwarden-vision serve --tier auto --host 127.0.0.1 --port 7915

# Check daemon health
spoolwarden-vision status

# Predict on a local photo
spoolwarden-vision predict path/to/spool.jpg --tier cpu
```

## Release Signing & Model Artifact Security

Release manifests (`SHA256SUMS`) are signed with RFC 8032 Ed25519 (`SHA256SUMS.sig`) via `tools/sign_release.py`.

> **Security Note (`text_parser.npz`):** All CPU model weights (`detector_rfdetr_n.onnx`, `visual_multihead.onnx`, and `text_parser.npz`) are stored in pickle-free formats (`ONNX` and NumPy `.npz` loaded strictly with `allow_pickle=False`). All release assets are verified against `SHA256SUMS.sig` (Ed25519 signature) and `SHA256SUMS` (SHA-256 digest) before installation.

## Training Feedback & Privacy

- **Off by default:** Run `spoolwarden-vision config --feedback-opt-in true` to enable queuing of training feedback.
- **No automatic uploads:** Corrections are queued locally in the external state folder (`SPOOLWARDEN_VISION_STATE_DIR`, e.g. `/var/lib/spoolwarden-vision`) and are uploaded only after an explicit submission of the reviewed entries (`POST /v1/feedback/submit/reviewed`).
- **Sanitized contents:** Queued images are stripped of all EXIF, GPS, and APP metadata and resized to at most `1024px` on the longest side before being stored as `pending_feedback.xml` + JPEGs.
- **Per-installation signing key:** On opt-in, the service generates an unique per-installation Ed25519 key pair (`install_ed25519.pem` / `install_ed25519.pub`) in the state folder to sign each submitted bundle alongside a lightweight SHA-256 Proof-of-Work.
- **Maintainer review:** Submitted bundles land in a write-only quarantine folder and are verified (signature, PoW, and ZIP shape) and reviewed by maintainers via `spoolwarden-vision ingest-feedback` (with `--drop-key` support) before training.

## Offline Training Tools (`data_engine/`)

The `src/spoolwarden_vision/data_engine/` package contains offline dataset harvesting, augmentation, and training-prep scripts used by maintainers. It is **not** imported or executed by the runtime recognition daemon (`spoolwarden-vision serve`).

## Project overview

See the [Spoolwarden README](../../README.md) for features and documentation.
