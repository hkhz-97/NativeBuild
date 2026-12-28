"""Run the agent tests once and report which routes and recovery cases have passing evidence.

This is local evidence only. A passing report never replaces the open live checks it lists.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent

# Every row of the recovery matrix in docs/agent-integration.md. `native` runs
# real processes. `simulated` replaces the Apple Container CLI.
RECOVERY = {
    "client disconnects during a test beside a service": ("simulated", (
        "test_runtime.Lifecycle.test_disconnect_ends_only_the_owned_test", "test_runs.Runs.test_disconnect")),
    "guest generation changes after an exec review": ("simulated", (
        "test_service.Guest.test_exec_needs_the_reviewed_generation",)),
    "stack startup fails after a migration": ("simulated", (
        "test_stack.Jobs.test_unknown_job_outcome_blocks_a_rerun",)),
    "controller exits around a replacement commit": ("simulated", (
        "test_stack.Recovery.test_restore", "test_stack.Recovery.test_retire",
        "test_stack.Recovery.test_reviewed_identity_changes")),
    "volume changes after a removal review": ("simulated", (
        "test_volumes.Volumes.test_backup_restore_and_removal",)),
    "installation changes while connected": ("native", ("test_mcp.Discovery.test_catalog_replacement",)),
    "client upgrade fails": ("native", (
        "test_install.Install.test_failed_upgrade_restores_the_prior_installation",)),
}
# Evidence that no local test can supply. Remove a line only with its recorded trial.
OPEN = (
    "Apple Container on the release build and an unloaded host through MCP",
    "Prompt trials in OpenCode, and automatic selection in Codex",
    "Requests and approval in OpenCode, and any check in Cursor",
    "Networked services with DNS",
    "Cold start on a second Mac",
    "Agent checks on a clean hosted Mac",
    "Session latency limit for isolated tests and watches",
)


class Evidence(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes = {}

    def record(self, test, outcome):
        # Subtests report failures before their parent test stops.
        if hasattr(test, "id") and self.outcomes.get(test.id()) != "failed":
            self.outcomes[test.id()] = outcome

    def addSuccess(self, test):
        super().addSuccess(test)
        self.record(test, "passed")

    def addError(self, test, err):
        super().addError(test, err)
        self.record(test, "failed")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.record(test, "failed")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.record(test, "blocked")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            self.record(test, "failed")


def identity(reference):
    """Turn tests/agent/test_x.py::Case.test_y into the name that unittest reports."""
    path, _, case = reference.partition("::")
    return f"{Path(path).stem}.{case}"


def assess(rows, outcomes):
    """Count routes by the outcome of their registered test. A skipped test is not a pass."""
    counts = Counter(mapped=0, exercised=0, passed=0, failed=0, blocked=0, missing=0, local=0)
    gaps = []
    for key, row in rows.items():
        if row["state"] == "local":
            counts["local"] += 1
            continue
        outcome = outcomes.get(identity(row["test"]), "missing") if row["state"] == "covered" else "missing"
        counts["mapped"] += row["state"] == "covered"
        counts["exercised"] += outcome in ("passed", "failed")
        counts[outcome] += 1
        if outcome != "passed":
            gaps.append(f"{key}: {outcome}")
    recovery = {}
    for name, (evidence, tests) in RECOVERY.items():
        results = [outcomes.get(test, "missing") for test in tests]
        worst = next((state for state in ("failed", "missing", "blocked") if state in results), "passed")
        recovery[name] = dict(evidence=evidence, result=worst)
        if worst != "passed":
            gaps.append(f"{name}: {worst}")
    return dict(counts), recovery, gaps


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", action="store_true", help="Also fail while live evidence is missing")
    args = parser.parse_args()
    suite = unittest.defaultTestLoader.discover(str(HERE))
    result = unittest.TextTestRunner(resultclass=Evidence).run(suite)
    rows = json.loads((HERE / "routes.json").read_text())["routes"]
    routes, recovery, gaps = assess(rows, result.outcomes)
    local = result.wasSuccessful() and not gaps
    print(json.dumps(dict(routes=routes, recovery=recovery, gaps=gaps, local=local, live_open=OPEN,
                          release=local and not OPEN)))
    return int(not local or (args.release and bool(OPEN)))


if __name__ == "__main__":
    sys.exit(main())
