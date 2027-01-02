"""Project alternatives to the full regular and browser audit matrices offline.

1. Supply the server test directory and optionally a trusted JUnit timing table.
2. Compare both projections and verify collected node ownership before any use.
"""

import math
import statistics
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

# The recipe imports these as top-level plugins. Limit lookup to the import.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "testenv_plugin"))
try:
    import sw_lanes
    import sw_shard
    import sw_timings
finally:
    sys.path.pop(0)


@dataclass(frozen=True)
class Projection:
    groups: tuple[tuple[str, ...], ...]  # whole names or regular slice tokens
    loads: tuple[float, ...]  # additive estimates, before worker parallelism
    unit: str  # compare only within the same lane and model

    @property
    def imbalance(self):
        """Largest excess over the mean, as a fraction of the mean."""
        mean = statistics.mean(self.loads)
        return max(self.loads) / mean - 1 if mean else 0.0


@dataclass(frozen=True)
class Comparison:
    original: Projection  # existing plugin placement under the same inputs
    candidate: Projection  # same tokens, redistributed within the lane


def _tokens(names, lane):
    if lane not in ("server", "audit"):
        raise ValueError("unknown lane")
    for name in names:
        if "#" in name:
            raise ValueError("ambiguous slice token")
        parts = sw_shard.SPLIT.get(name) if lane == "server" else None
        if parts:
            for index in range(1, parts + 1):
                yield f"{name}#{index}/{parts}"
        else:
            yield name


def _weights(test_dir, names, lane, times):
    lines = {}
    for name in names:
        data = (test_dir / name).read_bytes().replace(b"\r\n", b"\n")
        if lane == "server":
            eligible = sw_shard._weight(data + b"\n", name) > 0
        else:
            eligible = sw_lanes.is_browser_file(name) or b"browser_audit" in data
        if eligible or (lane == "audit" and name in times):
            lines[name] = max(1, data.count(b"\n"))
    rates = [times[name] / count for name, count in lines.items() if times.get(name, 0) > 0]
    rate = statistics.median(rates) if rates else 1
    weights = {}
    for token in _tokens(names, lane):
        name = token.partition("#")[0]
        cost = (times.get(name, 0) or rate * lines[name]) if name in lines else 0
        weights[token] = cost / (sw_shard.SPLIT[name] if "#" in token else 1)
    return weights, "estimated seconds" if rates else "lines"


def _project(groups, weights, unit):
    frozen = tuple(tuple(sorted(group)) for group in groups)
    if Counter(entry for group in frozen for entry in group) != Counter(weights.keys()):
        raise ValueError("missing, duplicated or unexpected assignment")
    loads = tuple(math.fsum(weights[token] for token in group) for group in frozen)
    return Projection(frozen, loads, unit)


def _balance(original, weights, lane):
    """Bound planning effort to twice the number of groups.

    Move only if the two affected loads get closer. Pin the demo and keep
    browser files away from it in the regular matrix, as the recipe does.
    """
    groups = [list(group) for group in original.groups]
    demo = "test_demo_sealed.py"
    for _ in range(len(groups) * 2):
        loads = [math.fsum(weights[token] for token in group) for group in groups]
        light = sorted(range(len(groups)), key=lambda i: (loads[i], i))
        for source in reversed(light):
            if len(groups[source]) < 2:
                continue
            move = _best_move(groups, loads, source, light, weights, lane, demo)
            if move:
                token, target = move
                groups[source].remove(token)
                groups[target].append(token)
                break
        else:
            if not _swap(groups, loads, light, weights, lane, demo):
                break
    return _project(groups, weights, original.unit)


def _best_move(groups, loads, source, light, weights, lane, demo):
    for target in light:
        gap = loads[source] - loads[target]
        if gap <= 0:
            break
        protected = lane == "server" and demo in groups[target]
        choices = [token for token in groups[source]
                   if token != demo and 0 < weights[token] < gap
                   and not (protected and sw_lanes.is_browser_file(token.partition("#")[0]))]
        if choices:
            return min(choices, key=lambda t: (abs(gap - 2 * weights[t]), t)), target
    return None


def _swap(groups, loads, light, weights, lane, demo):
    """Try one exchange across the extremes when no single move helps."""
    high, low = light[-1], light[0]
    gap = loads[high] - loads[low]
    if gap <= 0:
        return False

    def movable(group):
        return [t for t in group if weights[t] and t != demo
                and (lane == "audit" or not sw_lanes.is_browser_file(t.partition("#")[0]))]

    left, right = movable(groups[high]), movable(groups[low])
    options = ((abs(gap - 2 * (weights[a] - weights[b])), a, b)
               for a in left for b in right if 0 < weights[a] - weights[b] < gap)
    best = min(options, default=None)
    if best is None:
        return False
    _, a, b = best
    groups[high].remove(a)
    groups[low].remove(b)
    groups[high].append(b)
    groups[low].append(a)
    return True


def from_reports(test_dir, run_dirs, **counts):
    """Build the same first-attempt means as the committed timing generator."""
    return compare(test_dir, timings=sw_timings.build(run_dirs), **counts)


def compare(test_dir, regular=32, audit=12, *, timings=None):
    """Compare complete partitions. Pass sw_timings.build(run_dirs) for alternate data."""
    directory = Path(test_dir)
    names = sw_shard.all_files(directory)
    if not names or any(type(n) is not int or n < 1 for n in (regular, audit)):
        raise ValueError("need test files and positive shard counts")
    table = sw_shard.load_timings() if timings is None else timings
    results = {}
    for lane, count, partition in (("server", regular, sw_shard.shards),
                                   ("audit", audit, sw_shard.audit_shards)):
        times = table.get(lane, {})
        for value in times.values():
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("invalid timing")
        weights, unit = _weights(directory, names, lane, times)
        original = _project(partition(directory, count, timings=table), weights, unit)
        if len(original.groups) != count:
            raise ValueError("unexpected shard count")
        results[lane] = Comparison(original, _balance(original, weights, lane))
    return results


def route_nodes(comparisons, collected):
    """Map complete (pytest node ID, effective browser_audit flag) pairs to jobs.

    Markers come from collection. Never infer a mixed file's selected nodes
    from its source text. Keep the original node string intact for CRC32.
    """
    owners = {}
    for lane in ("server", "audit"):
        for index, group in enumerate(comparisons[lane].candidate.groups, 1):
            for token in group:
                if (lane, token) in owners:
                    raise ValueError("duplicate token")
                owners[lane, token] = index
    routes = {}
    for node, marked in collected:
        name, sep, case = node.partition("::")
        if not sep or not case or node in routes or type(marked) is not bool:
            raise ValueError("invalid collection")
        name = name.replace("\\", "/").split("/")[-1]
        lane = "audit" if marked or sw_lanes.is_browser_file(name) else "server"
        token = name
        if lane == "server" and name in sw_shard.SPLIT:
            parts = sw_shard.SPLIT[name]
            token = f"{name}#{sw_shard.slice_of(node, parts)}/{parts}"
        if (lane, token) not in owners:
            raise ValueError("unassigned node")
        routes[node] = (lane, owners[lane, token])
    return routes
