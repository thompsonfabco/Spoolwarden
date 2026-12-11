"""RTA-X0107 and RTA-X0196: photo bytes on the predict path.

X0107: pillow-heif is a declared dependency, but both tiers decoded bytes with cv2.imdecode only, which cannot read
HEIC/HEIF (what phones send): the CPU tier refused the photo as "Invalid or empty image".
X0196: the GPU tier passed cv2.imdecode's None for corrupt bytes straight to cv2.cvtColor (an OpenCV assertion
instead of the tier's own refusal). Both tiers now decode through one helper and refuse undecodable bytes with
ValueError."""
from __future__ import annotations

import io
import sys
import types

import pytest
from PIL import Image

from spoolwarden_vision.cpu_tier.pipeline import CPUHybridPipeline
from spoolwarden_vision.gpu_tier.pipeline import GPUVLMPipeline


def _heic() -> bytes:
    import pillow_heif

    pillow_heif.register_heif_opener()
    buf = io.BytesIO()
    Image.new("RGB", (320, 320), (30, 90, 200)).save(buf, format="HEIF")
    return buf.getvalue()


def test_cpu_tier_reads_a_heic_photo():
    data = _heic()
    assert data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftyphevc")  # a real HEIF container
    item = CPUHybridPipeline().predict_image(data)
    assert item.color_family  # it was read, not refused


def test_cpu_tier_still_refuses_bytes_that_are_no_image():
    with pytest.raises(ValueError):
        CPUHybridPipeline().predict_image(b"not an image at all")


def test_gpu_tier_refuses_corrupt_bytes_with_its_own_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", types.ModuleType("torch"))  # no CUDA stack needed to reach the decode
    with pytest.raises(ValueError, match="Invalid or empty image"):
        GPUVLMPipeline().predict_image(b"\xff\xd8\xff\xe0 corrupt jpeg")
