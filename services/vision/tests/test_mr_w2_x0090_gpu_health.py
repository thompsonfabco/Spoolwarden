"""RTA-X0090: a GPU tier that fails to load or run is shown in /health, not hidden behind "usable".

/health reported the GPU tier usable whenever torch saw a CUDA device, so a model that could not be downloaded or
loaded stayed invisible: every escalation fell back to the CPU result and the Hub showed a healthy GPU tier. The
recognizer now keeps the last GPU failure; /health marks the tier unusable with that reason (the existing keys) until
a GPU read succeeds again."""
from __future__ import annotations

import io
import threading

from PIL import Image

from spoolwarden_vision.service.daemon import LocalIntakeClient, start_daemon


class _BrokenGPU:
    """Stands in for GPUVLMPipeline whose model cannot be loaded."""

    _model = None  # never loaded

    def predict(self, images, cpu_priors=None):
        raise OSError("base model download failed: read-only cache")


class _WorkingGPU:
    """Stands in for GPUVLMPipeline that loads and answers."""

    _model = object()  # loaded

    def __init__(self, cpu):
        self.cpu = cpu  # the CPU pipeline whose answer this stand-in returns

    def predict(self, images, cpu_priors=None):
        return self.cpu.predict(images)


def _photo() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 320), (225, 190, 50)).save(buf, format="JPEG")
    return buf.getvalue()


def _serve(tier):
    server = start_daemon(host="127.0.0.1", port=0, tier=tier)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    rec = server.RequestHandlerClass.recognizer
    rec._gpu_available = True  # a CUDA device is present
    return server, rec, LocalIntakeClient(base_url=f"http://127.0.0.1:{server.server_address[1]}")


def test_a_failed_gpu_read_shows_in_health_and_clears_after_a_good_one():
    server, rec, client = _serve("gpu")
    try:
        assert client.health()["tiers"]["gpu"]["usable"] is True
        rec._gpu_pipeline = _BrokenGPU()
        try:
            client.read_labels([_photo()], tier="gpu")
        except Exception:
            pass
        h = client.health()
        assert h["tiers"]["gpu"]["usable"] is False
        assert "read-only cache" in h["tiers"]["gpu"]["reason"]
        assert h["status"] == "degraded"
        rec._gpu_pipeline = _WorkingGPU(rec.cpu_pipeline)
        client.read_labels([_photo()], tier="gpu")
        h = client.health()
        assert h["tiers"]["gpu"]["usable"] is True
        assert h["tiers"]["gpu"]["reason"] == ""
        assert h["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()


def test_a_failed_escalation_shows_in_health():
    server, rec, client = _serve("auto")
    try:
        rec._gpu_pipeline = _BrokenGPU()
        out = client.read_labels([_photo()], tier="auto")  # an unknown brand escalates
        assert out["reader"]["tier_used"] == "cpu"
        gpu = client.health()["tiers"]["gpu"]
        assert gpu["usable"] is False
        assert "read-only cache" in gpu["reason"]
    finally:
        server.shutdown()
        server.server_close()
