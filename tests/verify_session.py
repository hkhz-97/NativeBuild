"""Time one fresh approval and a complete verify-session reply, including failures."""
import re
import time

from measure_app import VERIFY_STAGES, verify_event
from measure_in_place import INTERVAL_MS, TYPECHECK_CLOCKS, VERIFY
from measure_preflight import require
from measure_preflight_session import PreflightSession
from verify_type_failure import DIAGNOSTIC, failed_event
import verify_suite


def split_compiler_rss(sample, tree, compiler):
    pid, start = compiler
    process = tree.get(pid)
    if process is None or process.exit or process.start != start:
        sample.update(compiler_rss_bytes=None, other_rss_bytes=None)
    else:
        sample.update(compiler_rss_bytes=process.rss, other_rss_bytes=sample["rss_bytes"] - process.rss)


def build_processes(tree, root, compiler):
    """The serial build runs Next as the only direct child alongside the retained compiler."""
    pid, start = compiler
    live = {p: state for p, state in tree.items() if not state.exit}
    if root not in live or pid not in live or live[pid].start != start or live[pid].parent_pid != root:
        return None
    children = [p for p, state in live.items() if p != pid and state.parent_pid == root]
    if len(children) != 1:
        return None
    main = children[0]
    # _tree visits parents first. Reject an incomplete branch or a compiler child.
    branch = {main}
    workers = []
    for p, state in live.items():
        if p in (root, pid, main):
            continue
        if state.parent_pid not in branch:
            return None
        branch.add(p)
        workers.append(state.rss)
    return dict(cli_rss_bytes=live[root].rss, next_rss_bytes=live[main].rss, descendants=len(workers),
                descendants_rss_bytes=sum(workers), largest_descendant_rss_bytes=max(workers, default=0))


def build_peak(samples, wall_ms, stages, process_split=None):
    """Bound the final serial stage even when all unaccounted time precedes or follows it."""
    latest_start = wall_ms - stages["build"]
    earliest_end = sum(stages.values())
    inside = []
    for i, current in enumerate(samples[1:], 1):
        if latest_start < samples[i - 1]["elapsed_ms"] and current["elapsed_ms"] < earliest_end:
            if process_split is not None:
                current["build_processes"] = process_split(i)
            inside.append(current)
    if not inside:
        return None
    peak = max(inside, key=lambda sample: sample["rss_bytes"])
    result = dict(samples=len(inside), rss_bytes=peak["rss_bytes"], compiler_rss_bytes=peak["compiler_rss_bytes"],
                  other_rss_bytes=peak["other_rss_bytes"])
    if process_split is not None:
        result["build_processes"] = peak["build_processes"]
    return result


def check_result(stdout, source, seen, reused, phase, workers=2, *, threads=False, native_imports=False, suite_files=2):
    if phase == "error":
        end = failed_event(stdout, source, seen)
    else:
        end = verify_event(stdout, VERIFY, source, seen)
        details = end["details"]
        require(end["exit_code"] == 0 and end["artifact"] == f"builds/{end['run_id']}"
                and details.get("native_imports", False) is native_imports
                and details.get("pool", "forks") == ("threads" if threads else "forks"),
                "Expected fresh publication and matching test workers")
        stages = details["durations_ms"]
        require(stages.keys() == set(VERIFY_STAGES)
                and all(end["checks"][k] == "passed" and details["completed"][k] is True
                        and type(stages[k]) is int and stages[k] >= 0 for k in VERIFY_STAGES),
                "Incomplete verification session")
        verify_suite.check(details["tests"], suite_files)
    details = end["details"]
    require(details.get("verify_session") is True and details.get("session_reused") is reused
            and details["application"] is True and details["in_place"] is True
            and details.get("workers") == workers
            and details["typecheck_cache_restored"] is (phase != "cold")
            and details["workspace_cache_present"] is (phase != "cold")
            and not {"cache_restored", "modules_ms", "reused_from_run_id"}.intersection(details),
            "Unexpected compiler or checkout reuse")
    require(type(details.get("queue_ms")) is int and details["queue_ms"] >= 0,
            "Missing verification admission time")
    require(details.get("queued_ms", 0) == 0 and details.get("wait_reason") is None,
            "Unexpected scheduler wait")
    return end


def vitest_stage_timings(details):
    clocks = details.get("vitest_timings_ns")
    keys = ("vitest", "recheck", "report", "to_build")
    stages = details["durations_ms"]
    require(isinstance(clocks, dict) and clocks.keys() == set(keys)
            and all(type(ns) is int and ns >= 0 for ns in clocks.values())
            and clocks["vitest"] > 0
            and clocks["recheck"] + clocks["report"] <= clocks["to_build"]
            and clocks["vitest"] + clocks["recheck"] + clocks["report"] < (stages["test"] + 1) * 1_000_000
            and clocks["vitest"] + clocks["to_build"] < (stages["test"] + stages["build"] + 2) * 1_000_000,
            "Invalid verification test timings")
    return {key: clocks[key] / 1e6 for key in keys}


def failure_timings(details, row, observed_ticks):
    """Align compiler dispatch with receipt of the complete diagnostic on the same Mach clock."""
    from process_usage import _TICK_MS

    start = details.get("compiler_start_mach_ticks")
    clocks = details.get("failed_typecheck_timings_ns")
    stages = details["durations_ms"]
    require(type(start) is int and 0 < start <= observed_ticks
            and isinstance(clocks, dict) and clocks.keys() == {"typegen", "validate", "restore", "tsc"}
            and all(type(ns) is int and ns >= 0 for ns in clocks.values())
            and clocks["typegen"] > 0 and clocks["tsc"] > 0
            and sum(clocks.values()) < (stages["typecheck"] + 1) * 1_000_000,
            "Invalid failed type check timings")
    timings = {key: ns / 1e6 for key, ns in clocks.items()}
    delay = (observed_ticks - start) * _TICK_MS
    dispatch = row["first_error_ms"] - delay
    before = row["inspect_ms"] + stages["lint"] + sum(timings[k] for k in ("typegen", "validate", "restore"))
    require(before <= dispatch and dispatch + timings["tsc"] <= row["wall_ms"]
            and row["first_error_ms"] <= row["wall_ms"], "Invalid diagnostic window")
    return dict(timings, dispatch_to_error=delay, after_error=row["wall_ms"] - row["first_error_ms"])


def build_timings(details, wall_ms):
    """Keep the two compiler spans inside the build and publication outside it."""
    stages = details["durations_ms"]
    publication = details.get("publication_ns")
    require(type(publication) is int and 0 < publication / 1e6 <= wall_ms - sum(stages.values()),
            "Invalid verification publication time")
    result = dict(publication_ms=publication / 1e6)
    if "typecheck_timings_ns" in details:
        clocks = details["typecheck_timings_ns"]
        require(isinstance(clocks, dict) and clocks.keys() == set(TYPECHECK_CLOCKS)
                and all(type(value) is int and value >= 0 for value in clocks.values())
                and sum(clocks.values()) - clocks["handoff"] < (stages["typecheck"] + 1) * 1e6
                and clocks["handoff"] < (stages["build"] + 1) * 1e6,
                "Invalid project type check timings")
        result["typecheck_timings_ms"] = {key: ns / 1e6 for key, ns in clocks.items()}
    if "next_show_config" in details:
        calls = details.get("next_compiler_timings_ns")
        require(isinstance(calls, dict) and calls.keys() == {"show_config", "no_emit"}
                and all(type(value) is int and value > 0 for value in calls.values())
                and sum(calls.values()) < (stages["build"] + 1) * 1e6,
                "Invalid shared compiler timings")
        result["next_compiler_ms"] = {key: ns / 1e6 for key, ns in calls.items()}
    return result


class VerifySession(PreflightSession):
    """Use the same review, approval and two-event framing as preflight-session."""

    def __init__(self, binary, project, env, workers, timeout, *, share_typescript=False, threads=False,
                 native_imports=False, suite_files=2, prime_vitest=False):
        super().__init__(binary, project, env)
        require(not native_imports or threads, "Native imports require isolated threads")
        require(not prime_vitest or (share_typescript and native_imports),
                "Vitest priming requires compiler sharing and native imports")
        self.suite_files = suite_files
        self.traced = env.get("NATIVEBUILD_MEASURE_SCHEDULER") == "1"
        self.argv = [binary, "verify-session", ".", "--workers", str(workers), "--idle-seconds", "300"]
        self.share_typescript = share_typescript
        if share_typescript:
            self.argv.append("--share-typescript")
        self.threads = threads
        if threads:
            self.argv.append("--threads")
        self.native_imports = native_imports
        if native_imports:
            self.argv.append("--native-imports")
        self.prime_vitest = prime_vitest
        if prime_vitest:
            self.argv.append("--prime-vitest")
        self.workers = workers
        self.interval = INTERVAL_MS / 1000
        self.timeout = timeout
        self.preview = True
        self.compiler = None

    def _measure(self, *, data=None, idle=None):
        from process_usage import _tree

        trees = []
        row = super()._measure(data=data, idle=idle, observe=trees.append)
        if data is not None:
            root = self.process.pid
            children = [(pid, state.start) for pid, state in _tree(root).items() if pid != root and not state.exit]
            require(len(children) == 1, "Expected only the compiler between verification requests")
            require(self.compiler is None or self.compiler == children[0], "Verification compiler changed")
            self.compiler = children[0]
        for sample, tree in zip(row["samples"], trees):
            split_compiler_rss(sample, tree, self.compiler)
        if data is not None and row["reply"]["exit_code"] == 0:
            stages = row["reply"]["details"]["durations_ms"]
            row["build_peak"] = build_peak(row["samples"], row["wall_ms"], stages,
                                           lambda i: build_processes(trees[i], root, self.compiler))
        return row

    def approve(self, review):
        require(review.get("event") == "review" and review.get("task") == VERIFY
                and review.get("workers") == self.workers and review.get("verify_session") is True
                and review.get("in_place") is True and review.get("node_compile_cache") is True
                and review.get("share_typescript", False) is self.share_typescript
                and review.get("native_imports", False) is self.native_imports
                and review.get("prime_vitest", False) is self.prime_vitest
                and review.get("pool", "forks") == ("threads" if self.threads else "forks")
                and review.get("session_reused") is bool(self.seen)
                and review.get("source_hash") == self.plan["source_hash"], "Unexpected verification review")
        approval = review["approval"]
        require(re.fullmatch("[0-9a-f]{64}", approval) and approval != self.plan["approval"]
                and approval not in self.approvals, "Expected a new session challenge")
        self.approvals.add(approval)
        self.source = review["source_hash"]
        reply = f"run {approval}\n".encode()
        require(self.process.stdin.write(reply) == len(reply), "Incomplete session approval")
        self.review_ms = (time.monotonic() - self.started) * 1000

    def _preview_chunk(self, row, chunk, elapsed_ms):
        if self.traced:
            from process_usage import _ticks
            observed_ticks = _ticks()
        *lines, self.preview_pending = (self.preview_pending + chunk).split(b"\n")
        require(len(self.preview_pending) <= 65536, "Oversized diagnostic")
        for line in lines:
            if re.search(rb"\bTS[0-9]+:", line):
                require(row is not None and self.phase == "error" and "first_error_ms" not in row
                        and line == DIAGNOSTIC.encode(), "Unexpected verification diagnostic")
                row.update(first_error_ms=elapsed_ms, diagnostic=DIAGNOSTIC)
                if self.traced:
                    row["diagnostic_ticks"] = observed_ticks

    def result(self):
        end = check_result(b"\n".join(self.events), self.source, self.seen, bool(self.seen), self.phase, self.workers,
                           threads=self.threads, native_imports=self.native_imports, suite_files=self.suite_files)
        if self.share_typescript and self.phase != "error":
            require(end["details"].get("next_typescript") == "shared", "Expected a shared Next.js compiler check")
        else:
            require("next_typescript" not in end["details"], "Unexpected Next.js compiler mode")
        if "next_show_config" in end["details"]:
            require(self.share_typescript and self.phase != "error" and end["details"]["next_show_config"] == "shared",
                    "Unexpected Next.js configuration mode")
        return end

    def request(self, phase, plan):
        self.plan, self.phase = plan, phase
        self.last_id = len(self.seen) + 1
        self.events, self.source = [], None
        self.started = time.monotonic()
        row = self._measure(data=b"inspect\n")
        end = row.pop("reply")
        details = end["details"]
        require(("first_error_ms" in row) is (phase == "error"), "Missing verification diagnostic")
        require(details["queue_ms"] <= row["wall_ms"], "Invalid verification admission time")
        row.update(queue_ms=details["queue_ms"], verify_session=True, session_reused=details["session_reused"],
                   inspect_ms=self.review_ms, returncode=end["exit_code"],
                   stages_ms=details["durations_ms"], unsampled=[])
        if "compiler_preloaded" in details:
            require(self.share_typescript and phase == "cold" and details["compiler_preloaded"] is True,
                    "Unexpected compiler preload")
            row["compiler_preloaded"] = True
        primed = self.prime_vitest and phase == "cold"
        require(details.get("vitest_primed", False) is primed, "Missing or unexpected Vitest priming")
        if primed:
            row["vitest_primed"] = True
        observed = row.pop("diagnostic_ticks", None)
        if {"compiler_start_mach_ticks", "failed_typecheck_timings_ns"}.intersection(details):
            require(phase == "error" and self.traced and observed is not None
                    and not {"publication_ns", "typecheck_timings_ns", "vitest_timings_ns"}.intersection(details),
                    "Unexpected failed type check timings")
            row["failed_typecheck_timings_ms"] = failure_timings(details, row, observed)
        if phase != "error":
            if self.traced:
                row["vitest_timings_ms"] = vitest_stage_timings(details)
                row.update(build_timings(details, row["wall_ms"]))
            if self.native_imports:
                row["native_imports"] = details["native_imports"]
            if self.threads:
                row["pool"] = details["pool"]
            if self.share_typescript:
                row["next_typescript"] = details["next_typescript"]
                if "next_show_config" in details:
                    row["next_show_config"] = details["next_show_config"]
            row.update(tests=details["tests"], workspace_cache_present=details["workspace_cache_present"],
                       typecheck_cache_restored=details["typecheck_cache_restored"])
        return row, end.get("artifact")
