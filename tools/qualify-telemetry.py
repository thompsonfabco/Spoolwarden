"""Measure the durable history store on a chosen filesystem with synthetic samples."""
import argparse
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from spoolwarden import datastore_mode, telemetry
from spoolwarden.telemetry_history import CAPACITY, TelemetryHistory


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


def qualify_projection(path, count, devices, capacity):
    """Measure one durable projection write per paired observation followed by a verified clean reopen."""
    from spoolwarden.plugins.environment_monitoring.metrics import METRIC

    registry = telemetry.build_registry((telemetry.MetricSpec(METRIC, "%", 0, 100),))
    history = TelemetryHistory(registry, path=path, capacity=capacity)
    first = time() - math.ceil(count / devices) * 300
    sources = [f"station:fixture-{number}" for number in range(devices)]
    epoch = "00000000-0000-4000-8000-000000000001"
    latencies = []
    started = perf_counter()
    for index in range(count):
        device, seq = index % devices, index // devices
        rh = 40 + seq % 20
        data = {"receiver": f"fixture-{device}", "location": f"box-{device}", "quality": "valid",
                "humidity_pct": rh, "temperature_c": 20, "binding_revision": 1, "policy_revision": 1,
                "observed_at_estimate": first + seq * 300}
        before = perf_counter()
        saved = history.record_observation(METRIC, sources[device], rh, data, epoch=epoch, sequence=seq,
                                           aggregate_value=rh, retain_projection=True)
        if saved != 1:
            raise ValueError("Projection write was not acknowledged")
        latencies.append(perf_counter() - before)
    elapsed = perf_counter() - started
    before = perf_counter()
    reopened = TelemetryHistory(registry, path=path, capacity=capacity)
    rows = reopened.projection_evidence(METRIC, sources, first, time())
    expected = {(f"fixture-{i % devices}", i // devices, 40 + (i // devices) % 20) for i in range(count)}
    actual = {(r["receiver"], r["sequence"], r["humidity_pct"]) for r in rows}
    raw = reopened.read(METRIC, limit=capacity)
    if actual != expected or len(raw) != min(capacity, count) or len(rows) != count:
        raise ValueError("Reopened projection or raw history differs from the acknowledged writes")
    recovery = perf_counter() - before
    return {"mode": "projection", "observations": count, "sources": devices, "raw_capacity": capacity,
            "samples_per_second": count / elapsed, "write_p95_ms": 1000 * sorted(latencies)[math.ceil(.95 * count) - 1],
            "recovery_ms": 1000 * recovery, "raw_retained": len(raw), "projection_verified": len(rows),
            "bytes_on_disk": sum(p.stat().st_size for p in path.parent.iterdir() if p.is_file())}


def refusal() -> str:
    """Why this machine's Hub must not be measured on: with its readings in PostgreSQL the store writes there, whatever
    folder is given, and the made-up samples push the real readings out. "" when it may."""
    state = datastore_mode.read_mode()
    if state.mode == datastore_mode.ENTERPRISE_PG:
        return "this Hub's readings are in PostgreSQL: the made-up samples would push them out"
    if state.reason == "record_unreadable":
        return f"the Hub's database record cannot be read ({state.detail}), so its readings may be in PostgreSQL"
    return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, help="parent for a temporary isolated history")
    parser.add_argument("--samples", type=int, default=20000)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--min-samples-per-second", type=float, help="required sustained write throughput")
    parser.add_argument("--max-recovery-ms", type=float, help="deadline to reopen and verify all retained samples")
    parser.add_argument("--projection-devices", type=int, help="exercise paired observation writes across 1–256 fixture sources")
    parser.add_argument("--projection-raw-capacity", type=int, default=CAPACITY, help="raw capacity for projection mode")
    args = parser.parse_args()
    if args.projection_devices is not None:
        if not 1 <= args.projection_devices <= min(256, args.samples) or not 1 <= args.projection_raw_capacity <= CAPACITY:
            parser.error("invalid projection device count or raw capacity")
        if args.samples > min(64000, 1024 * args.projection_devices):
            parser.error("projection fixture exceeds the supported verified read or per-source daily capacity")
    if args.samples < 1 or not 1 <= args.batch_size <= 1000:
        parser.error("samples must be positive and batch size must be between 1 and 1000")
    for target in (args.min_samples_per_second, args.max_recovery_ms):
        if target is not None and (not math.isfinite(target) or target <= 0):
            parser.error("performance targets must be positive and finite")
    if why := refusal():
        parser.exit(1, f"Nothing was written: {why}. Measure on a machine whose Hub is not on PostgreSQL.\n")
    with TemporaryDirectory(dir=args.directory, prefix="telemetry-qualification-") as scratch:
        path = Path(scratch) / "history.json"
        result = (qualify(path, args.samples, args.batch_size) if args.projection_devices is None else
                  qualify_projection(path, args.samples, args.projection_devices, args.projection_raw_capacity))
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
