"""RTA-X0105: concurrent PC Sync queue commands must not overwrite each other's journal.json changes.

Two processes stage and update records in one submit queue at the same time (as `submit-queue watch` beside
`submit --queue-offline` does). Every record each one wrote must survive, and the item quota must hold across them.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from sw_sync import submit_store

PCSYNC = Path(__file__).resolve().parents[1]  # pc-sync root, put on the children's sys.path
ROUNDS = 40  # records each child stages (and updates) while the other does the same

CHILD = r"""
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from sw_sync import submit_store
base, tag, rounds, max_items, go = Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), int(sys.argv[5]), Path(sys.argv[6])
dirs = submit_store.SubmitDirs.from_base(base)
src = base / f"src-{tag}.gcode"
src.write_bytes(b"G1 X1\n")
while not go.exists():
    time.sleep(0.005)
made = refused = 0
for i in range(rounds):
    try:
        rec = submit_store.stage_submission(
            dirs, src, artifact_sha256="ab" * 32, size_bytes=6, idempotency_key=f"{tag}-{i}",
            admission_context_id="ctx", admission_epoch="ep", context_issued_at="2026-12-11T00:00:00Z",
            max_items=max_items)
    except submit_store.QuotaExceeded:
        refused += 1
        continue
    made += 1
    def bump(r):
        r.attempts += 1
        r.last_error = tag
    submit_store.update_record(dirs, rec.queue_id, bump)
print(made, refused)
"""  # one concurrent writer: stages `rounds` submissions and updates each one it staged


def _race(tmp_path: Path, max_items: int) -> tuple[list[tuple[int, int]], list]:
    base = tmp_path / "data"
    submit_store.SubmitDirs.from_base(base).ensure()
    child = tmp_path / "child.py"
    child.write_text(CHILD, encoding="utf-8")
    go = tmp_path / "go"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    procs = [subprocess.Popen([sys.executable, "-I", str(child), str(PCSYNC), str(base), tag, str(ROUNDS),
                               str(max_items), str(go)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env=env) for tag in ("a", "b")]
    time.sleep(0.5)
    go.write_text("go")
    counts = []
    for p in procs:
        out, err = p.communicate(timeout=300)
        assert p.returncode == 0, err[-2000:]
        made, refused = out.split()
        counts.append((int(made), int(refused)))
    rows = json.loads(submit_store.SubmitDirs.from_base(base).journal_file.read_text(encoding="utf-8"))
    return counts, rows


def test_two_writers_keep_every_record_and_every_update(tmp_path):
    counts, rows = _race(tmp_path, max_items=10_000)
    assert counts == [(ROUNDS, 0), (ROUNDS, 0)]
    assert len(rows) == 2 * ROUNDS, f"{2 * ROUNDS - len(rows)} journal entries were lost"
    assert all(r["attempts"] == 1 and r["last_error"] in ("a", "b") for r in rows), "an update was lost"


def test_two_writers_cannot_pass_the_item_quota_together(tmp_path):
    counts, rows = _race(tmp_path, max_items=ROUNDS)
    assert sum(made for made, _ in counts) == ROUNDS
    assert len(rows) == ROUNDS
