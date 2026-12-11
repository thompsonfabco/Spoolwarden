"""RTA-X0339: launch_review_ui opened samples[0] of an annotation file with no samples (IndexError); it now refuses the
file with ValueError before it imports Gradio."""
from __future__ import annotations

import pytest


def test_review_ui_refuses_an_empty_annotation_file(tmp_path):
    from spoolwarden_vision.service.review_ui import launch_review_ui

    xml = tmp_path / "empty.xml"
    xml.write_text('<?xml version="1.0" encoding="utf-8"?>\n<filament-dataset/>\n', encoding="utf-8")
    with pytest.raises(ValueError, match="no <sample>"):
        launch_review_ui(xml)
