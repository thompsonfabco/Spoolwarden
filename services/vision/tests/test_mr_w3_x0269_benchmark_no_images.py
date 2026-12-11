"""RTA-X0269 (benchmark part): _eval_samples took p95 of an empty latency list when no sample's image was on disk
(seed photos not fetched): IndexError instead of a report of zero samples."""
from __future__ import annotations

from spoolwarden_vision.evaluation.benchmark import _eval_samples
from spoolwarden_vision.xml_io import AnnotatedSample, FilamentItem


class _NeverCalled:
    def predict_image(self, path):
        raise AssertionError("no image is on disk, so nothing is predicted")


def test_benchmark_with_no_images_on_disk_reports_zero_samples():
    s = AnnotatedSample(sample_id="s1", image_path="data/not-fetched/s1.jpg", split="gold",
                        item=FilamentItem(vendor="Bambu Lab", material="PLA", line="PLA Basic", color_name="Red"))
    assert _eval_samples([s], _NeverCalled(), "cpu-hybrid-gold") == {"tier": "cpu-hybrid-gold", "samples": 0}
