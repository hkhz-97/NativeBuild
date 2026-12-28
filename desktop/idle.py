"""Measure one five-minute macOS desktop idle interval with an open project."""

import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from process_usage import _ticks, _tree


def sample(pid):
    tree = _tree(pid)
    if pid not in tree:
        raise RuntimeError("Cannot sample the entire app process tree")
    cpu = sum(p.system + p.user + p.child_system + p.child_user for p in tree.values())
    return _ticks(), cpu, sum(p.rss for p in tree.values()) / 1048576, len(tree)


def measure(pid):
    start = time.monotonic()
    rows = [sample(pid)]
    for i in range(1, 301):
        time.sleep(max(0, start + i - time.monotonic()))
        rows.append(sample(pid))
    print("Wall seconds", time.monotonic() - start)
    print("Maximum processes", max(row[3] for row in rows))
    cpu = [100 * (b[1] - a[1]) / (b[0] - a[0]) for a, b in zip(rows, rows[1:])]
    rss = [row[2] for row in rows]
    print("Mean CPU %", 100 * (rows[-1][1] - rows[0][1]) / (rows[-1][0] - rows[0][0]))
    for name, series in [("CPU %", cpu), ("RSS MiB", rss)]:
        print(name, "low / median / peak", min(series), statistics.median(series), max(series))


if __name__ == "__main__":
    measure(int(sys.argv[1]))
