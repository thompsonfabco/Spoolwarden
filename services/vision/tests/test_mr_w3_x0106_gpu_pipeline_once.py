"""RTA-X0106: two reads that reach the GPU tier at the same time make one GPU pipeline, not two.

`_get_gpu_pipeline` checked for None and built the pipeline with no lock; the daemon answers on several threads, so two
cold reads could each build one (the model loaded twice on the GPU, the first copy orphaned and never unloaded)."""
from __future__ import annotations

import threading
import time

from spoolwarden_vision.service import daemon


class _SlowPipeline:
    """Stands in for GPUVLMPipeline: slow to build, counts how often it is built."""

    built = 0  # how many instances were made in this test
    built_lock = threading.Lock()  # guards `built`

    def __init__(self, idle_unload_seconds=300.0):
        time.sleep(0.2)  # a model load takes time: the window two threads race in
        with _SlowPipeline.built_lock:
            _SlowPipeline.built += 1


def test_two_cold_reads_build_one_gpu_pipeline(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "GPUVLMPipeline", _SlowPipeline)
    _SlowPipeline.built = 0
    rec = daemon.FilamentRecognizer(default_tier="cpu", state_dir=tmp_path)
    got: list = []
    start = threading.Barrier(4)

    def cold_read():
        start.wait()
        got.append(rec._get_gpu_pipeline())

    threads = [threading.Thread(target=cold_read) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert _SlowPipeline.built == 1
    assert len(got) == 4 and all(p is got[0] for p in got)
