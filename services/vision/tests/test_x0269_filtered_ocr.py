"""X0269: preserve detection identity across crop-first OCR and fallback."""

from unittest.mock import Mock

import numpy as np
import pytest

from spoolwarden_vision.cpu_tier import pipeline
from spoolwarden_vision.xml_io import BoundingBox, FilamentItem


@pytest.mark.parametrize("right_confidence", [0.8, 0.4])
def test_filtered_label_crops_read_once(monkeypatch, right_confidence):
    image = np.zeros((200, 400, 3), dtype=np.uint8)
    image[:, :200] = 10
    image[:, 200:] = 20
    detections = [
        BoundingBox(label="spool_flange", x1=0, y1=0, x2=1, y2=1, confidence=0.99),
        BoundingBox(label="box_label", x1=0.1, y1=0.2, x2=0.3, y2=0.8, confidence=0.9),
        BoundingBox(label="box_label", x1=0.7, y1=0.2, x2=0.9, y2=0.8, confidence=right_confidence),
    ]
    cpu = pipeline.CPUHybridPipeline.__new__(pipeline.CPUHybridPipeline)
    cpu.ocr = object()
    cpu.visual_session = cpu.text_parser = None
    cpu.matcher = Mock()
    cpu.matcher.enrich_item.side_effect = lambda item: item
    monkeypatch.setattr(cpu, "_detect_regions", lambda img: detections)
    monkeypatch.setattr(pipeline, "unwarp_circular_spool_label", lambda img: [])
    monkeypatch.setattr(pipeline, "parse_ocr_heuristic", Mock(return_value=(FilamentItem(), None)))

    calls = []

    def multi_angle(img, engine):
        calls.append("full" if img is image else int(img[0, 0, 0]))
        return [], []  # Force the full-image fallback.

    def single_angle(engine, crop):
        calls.append(int(crop[0, 0, 0]))
        return []

    monkeypatch.setattr(pipeline, "extract_multi_angle_ocr_and_boxes", multi_angle)
    monkeypatch.setattr(pipeline, "run_rapidocr", single_angle)
    cpu.predict_image(image)

    # A weak right label still needs its first read during fallback.
    assert calls == ([10, 20, "full"] if right_confidence >= 0.55 else [10, "full", 20])
