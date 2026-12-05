"""Measure the durable history store on a chosen filesystem with synthetic samples."""
import argparse
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from filament_kit import telemetry
from filament_kit.telemetry_history import CAPACITY, TelemetryHistory


def qualify(path, count, batch_size):
    registry = telemetry.build_registry((telemetry.MetricSpec("sequence", "count"),))
    history = TelemetryHistory(registry, path=path)
    latencies = []
    start = perf_counter()
    for first in range(0, count, batch_size):
        rows = [("sequence", "fixture", i) for i in range(first, min(first + batch_size, count))]
        before = perf_counter()
        history.record_many(rows)
        latencies.append(perf_counter() - before)
    elapsed = perf_counter() - start
    recovery_start = perf_counter()
    reopened = TelemetryHistory(registry, path=path)
    before = perf_counter()
    latest = reopened.read("sequence", limit=1)
    latest_time = perf_counter() - before
    before = perf_counter()
    retained = reopened.read("sequence", limit=CAPACITY)
    read_time = perf_counter() - before
    expected = range(max(0, count - CAPACITY), count)
    if ([s.value for s in latest] != [count - 1] or
            [s.value for s in retained] != list(expected)):
        raise ValueError("reopened history differs from the acknowledged sequence")
    recovery_ms = 1000 * (perf_counter() - recovery_start)
    latencies.sort()
    return {"samples": count, "batch_size": batch_size, "batches": len(latencies),
            "samples_per_second": count / elapsed, "recovery_ms": recovery_ms,
            "batch_p95_ms": round(1000 * latencies[math.ceil(0.95 * len(latencies)) - 1], 3),
            "latest_read_ms": round(1000 * latest_time, 3), "retained_read_ms": round(1000 * read_time, 3),
            "retained_verified": len(retained)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, help="parent for a temporary isolated history")
    parser.add_argument("--samples", type=int, default=20000)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--min-samples-per-second", type=float, help="required sustained write throughput")
    parser.add_argument("--max-recovery-ms", type=float, help="deadline to reopen and verify all retained samples")
    args = parser.parse_args()
    if args.samples < 1 or not 1 <= args.batch_size <= 1000:
        parser.error("samples must be positive and batch size must be between 1 and 1000")
    for target in (args.min_samples_per_second, args.max_recovery_ms):
        if target is not None and (not math.isfinite(target) or target <= 0):
            parser.error("performance targets must be positive and finite")
    with TemporaryDirectory(dir=args.directory, prefix="telemetry-qualification-") as scratch:
        result = qualify(Path(scratch) / "history.json", args.samples, args.batch_size)
    print(json.dumps(result))
    failures = []
    if args.min_samples_per_second is not None and result["samples_per_second"] < args.min_samples_per_second:
        failures.append("write throughput below minimum")
    if args.max_recovery_ms is not None and result["recovery_ms"] > args.max_recovery_ms:
        failures.append("recovery exceeded deadline")
    if failures:
        parser.exit(1, ", ".join(failures) + "\n")


if __name__ == "__main__":
    main()
