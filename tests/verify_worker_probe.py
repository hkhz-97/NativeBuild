"""Time a single Vitest thread pool in a disposable verification session."""
import json
from pathlib import Path
import secrets
from statistics import median

from measure_preflight import quick_app, require


ENTRY = b"#!/usr/bin/env node\nimport './dist/cli.js'\n"
CLOCKS = ("spawn", "online", "started", "run", "finished", "stopped", "exit")


def issue(ticket):
    with ticket.open("x") as f:
        f.write(secrets.token_hex(16))


def install(project, root):
    require(root.name.startswith("nativebuild-quick-") and project == root / "app"
            and project.is_absolute() and project.resolve() == project, "Expected a disposable quick app")
    entry = project / "node_modules/vitest/vitest.mjs"
    require(quick_app.fixture.regular(entry) == ENTRY, "Unexpected Vitest launcher")
    marker = root / "workers.json"
    require(not marker.exists() and not marker.is_symlink(), "Stale Vitest worker marker")
    with (root / "verify_worker_probe.cjs").open("xb") as f:
        f.write(Path(__file__).with_suffix(".cjs").read_bytes())
    issue(marker.with_suffix(".ticket"))
    entry.write_bytes(ENTRY.replace(b"import ", b"import '../../../verify_worker_probe.cjs'\nimport "))
    return marker


def read(marker, workers, suite_files, native_imports):
    """Return only elapsed milliseconds. Reject missing thread exits and replayed markers."""
    ticket = marker.with_suffix(".ticket")
    data = json.loads(quick_app.fixture.regular(marker))
    require(data["ticket"] == quick_app.fixture.regular(ticket).decode(), "Stale Vitest worker marker")
    rows, total = data["rows"], data["total"]
    require(data["clean"] is True and data["files"] == len(rows) == suite_files
            and type(total) is int and total > 0, "Incomplete Vitest worker evidence")
    events = []
    for row in rows:
        require(row.get("workers") == workers and row.get("vite") is (not native_imports),
                "Unexpected Vitest worker settings")
        require(all(type(row.get(key)) is int for key in (*CLOCKS, "start")),
                "Missing Vitest worker lifecycle event")
        times = [0, *(row[key] for key in CLOCKS), total]
        require(all(a < b for a, b in zip(times, times[1:]))
                and row["spawn"] < row["start"] < row["started"], "Unordered Vitest worker events")
        # A new isolated file can start while the previous thread is still stopping.
        events.extend(((row["spawn"], 1), (row["finished"], -1)))
    peak = assigned = 0
    for _, delta in sorted(events):
        assigned += delta
        peak = max(peak, assigned)
    require(peak == min(suite_files, workers), "Unexpected Vitest worker concurrency")
    spawn = min(row["spawn"] for row in rows)
    run = min(row["run"] for row in rows)
    finish = max(row["finished"] for row in rows)
    marker.unlink()
    ticket.unlink()
    issue(ticket)
    return dict(entry_to_spawn=spawn / 1e6, first_spawn_to_run=(run - spawn) / 1e6,
                run_window=(finish - run) / 1e6, finish_to_exit=(total - finish) / 1e6,
                median_startup=median(r["started"] - r["spawn"] for r in rows) / 1e6,
                median_shutdown=median(r["exit"] - r["finished"] for r in rows) / 1e6,
                total=total / 1e6)
