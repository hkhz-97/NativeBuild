"""Compare equal independent workflow batches locally and over two explicit SSH connections."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import nullcontext
import gzip
import hashlib
import io
import ipaddress
import itertools
import json
import os
from pathlib import Path
from queue import SimpleQueue
import re
import select
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

import capacity as sensor
import job
import mixplan
from monitor import Monitor
import monitor
import planner
import runtime_store
import worker
from results import ROUTES, job_stats, summarize, summarize_adaptive, validate_reply

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from prepare_workflow_node import NODE_SHA256, VERSION, verify

PYTHON = "/usr/bin/python3"


def elapsed(start):
    return (time.monotonic() - start) * 1000


def host(value):
    match = re.fullmatch(r"[a-z_][a-z0-9_-]*@([0-9.]+)", value)
    if not match or ipaddress.IPv4Address(match[1]) not in ipaddress.ip_network("100.64.0.0/10"):
        raise ValueError("Expected a user and numeric tailnet IPv4 address")
    return value


def tool_paths(root):
    tools = {"node": root / "target" / f"workflow-node-{VERSION}" / "bin/node",
             "nativebuild": root / "target/release/nativebuild"}
    for path in tools.values():
        if path.resolve() != path or not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError("Expected ordinary executables")
    return tools


def identities(root):
    tools = tool_paths(root)
    verify(tools["node"])
    return dict(nativebuild=hashlib.sha256(tools["nativebuild"].read_bytes()).hexdigest(),
                node=NODE_SHA256)


def check_bundle(missing, application, dependency_cache, public_shards):
    if public_shards and (not dependency_cache or missing != ()):
        raise ValueError("Public shards require both caches")
    if dependency_cache and not application:
        raise ValueError("Only application workers can reuse dependencies")


def members(root, missing=None, *, application=False, dependency_cache=False, public_shards=False):
    # No project argument, recursive directory upload or archived host metadata.
    check_bundle(missing, application, dependency_cache, public_shards)
    tools = tool_paths(root)
    if missing is None:
        verify(tools["node"])
    if application:
        import app_worker
        names = worker.TOOLS + app_worker.modules(dependency_cache, public_shards)
        if dependency_cache:
            import app_bundle
            sources = app_bundle.reviewed_sources()
    else:
        names = worker.FILES
    for name in names:
        if missing is not None and name in tools and name not in missing:
            continue
        if dependency_cache and name.startswith(app_worker.SOURCE_PREFIX):
            yield name, sources[name[len(app_worker.SOURCE_PREFIX):]]
            continue
        path = tools.get(name, root / name)
        if path.resolve() != path or not path.is_file():
            raise ValueError("Expected ordinary bundle files")
        data = path.read_bytes()
        if name == "node" and hashlib.sha256(data).hexdigest() != NODE_SHA256:
            raise ValueError("Node changed during packaging")
        if name.startswith("fixtures/") and hashlib.sha256(data).hexdigest() != job.FILES[path.name]:
            raise ValueError("Changed fixture")
        yield name, data


def mixed_members(root):
    for name in job.MIXED_FILES:
        yield name, job.read_mixed(root, name, prepared=True)


class Bundle:
    """Share each immutable compressed frame with all senders as it is produced."""
    def __init__(self, count):
        self.streams = [SimpleQueue() for _ in range(count)]
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data):
        if not data:
            return 0
        self.size += len(data)
        if self.size > worker.MAX_BYTES:
            raise ValueError("Bundle too large")
        self.digest.update(data)
        frame = len(data).to_bytes(4, "big") + data
        for stream in self.streams:
            stream.put(frame)
        return len(data)


def package(output, missing=None, mixed=False, application=False, dependency_cache=False,
            *, public_shards=False):
    check_bundle(missing, application, dependency_cache, public_shards)
    if mixed and application:
        raise ValueError("Choose one worker protocol")
    with gzip.GzipFile(fileobj=output, mode="wb", compresslevel=1, mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w|", bufsize=262144) as archive:
        extra = mixed_members(ROOT) if mixed else ()
        base = (members(ROOT, missing, application=True, dependency_cache=dependency_cache,
                        public_shards=public_shards)
                if application else members(ROOT, missing))
        for name, data in itertools.chain(base, extra):
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))


def provision(sessions, missing=None):
    public_shards = any(getattr(s, "public_shards", False) for s in sessions)
    if public_shards and not all(getattr(s, "public_shards", False) and s.application
                                 and s.dependency_cache and s.admission_probe and not s.mixed
                                 for s in sessions):
        raise ValueError("Public shards require dedicated application admission sessions")
    if any(getattr(s, "admission_probe", False) for s in sessions) and missing != ():
        raise ValueError("Application admission cannot transfer runtime tools")
    started = time.monotonic()
    bundle = Bundle(len(sessions))
    with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
        futures = [pool.submit(session.start, stream)
                   for session, stream in zip(sessions, bundle.streams)]
        digest = None
        try:
            packaging = time.monotonic()
            package(bundle, missing, mixed=getattr(sessions[0], "mixed", False),
                    application=getattr(sessions[0], "application", False),
                    dependency_cache=getattr(sessions[0], "dependency_cache", False),
                    public_shards=public_shards)
            digest = bundle.digest.hexdigest()
            pack_ms = elapsed(packaging)
        finally:
            for stream in bundle.streams:
                stream.put(digest)
        ready = [future.result() for future in futures]
    return dict(bundle_bytes=bundle.size, ready_ms=ready, pack_ms=pack_ms,
                setup_ms=elapsed(started), setup_includes_pack=True)


def provision_cached(sessions):
    started = time.monotonic()
    expected = identities(ROOT)
    misses = parallel([(s.probe, expected) for s in sessions])
    probe_ms = elapsed(started)
    # Share a compressed stream only among workers needing the same files.
    groups = {}
    for i, missing in enumerate(misses):
        groups.setdefault(missing, []).append(i)
    reports = parallel([(provision, [sessions[i] for i in indices], missing)
                        for missing, indices in groups.items()])
    sizes = [None] * len(sessions)
    ready = [None] * len(sessions)
    for indices, report in zip(groups.values(), reports):
        for i, ms in zip(indices, report["ready_ms"]):
            sizes[i] = report["bundle_bytes"]
            ready[i] = ms
    return dict(cache_misses=[list(m) for m in misses], host_bundle_bytes=sizes,
                ready_ms=ready, probe_ms=probe_ms, setup_ms=elapsed(started),
                pack_ms=max(r["pack_ms"] for r in reports), setup_includes_pack=True)


def command(target, runtime_cache=False, adaptive=False, background=False, mixed=False,
            *, application=False, dependency_cache=False, admission_probe=False, public_shards=False):
    script = Path(worker.__file__).read_text()
    if public_shards and not admission_probe:
        raise ValueError("Public shards require application admission")
    if admission_probe and not (application and runtime_cache and dependency_cache):
        raise ValueError("Application admission requires both caches")
    if dependency_cache and not application:
        raise ValueError("Only application workers can reuse dependencies")
    if application:
        if adaptive or background or mixed:
            raise ValueError("Application workers use a separate fixed protocol")
        import app_worker
        script += f"\nFILES = {worker.TOOLS + app_worker.modules(dependency_cache, public_shards)!r}\n"
        if dependency_cache:
            script += "\nDEPENDENCY_CACHE = True\n"
        if public_shards:
            script += "\nPUBLIC_SHARDS = True\n"
    if mixed:
        script += f"\nEXTRA = {tuple(job.MIXED_FILES)!r}\n"
    # Keep both modules in the fixed bootstrap. The wire carries only
    # tool identities, the restricted archive and job requests.
    if adaptive or admission_probe:
        script += "\n" + Path(sensor.__file__).read_text()
    if background:
        if not adaptive:
            raise ValueError("Monitoring requires adaptive placement")
        script += "\n" + Path(monitor.__file__).read_text()
    store = "None"
    if runtime_cache:
        script += "\n" + Path(runtime_store.__file__).read_text()
        script += "\nfrom types import SimpleNamespace"
        store = "SimpleNamespace(cache_directory=cache_directory, restore=restore, publish=publish)"
    script += (f"\nmain({store}, {'snapshot' if adaptive or admission_probe else 'None'}, "
               f"{'Monitor' if background else 'None'}, application={application!r})")
    argv = [PYTHON, "-I", "-B", "-u", "-c", script]
    if target is None:
        return argv
    return ["/usr/bin/ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no", "-oForwardAgent=no",
            "-oConnectTimeout=30", "-oServerAliveInterval=15", "-oServerAliveCountMax=3",
            host(target), shlex.join(argv)]


def observation(value, rtt_ms, source):
    """Keep an upper bound on observation age without synchronizing clocks."""
    if value is None:
        return None
    if (type(value) not in (list, tuple) or len(value) != 2 or not isinstance(value[0], dict)
            or "sample_ms" in value[0] or type(value[1]) not in (int, float)
            or not 0 <= value[1] <= Monitor.MAX_AGE_MS):
        raise ValueError("Invalid background observation")
    state = planner.reading(dict(value[0], sample_ms=0), min(rtt_ms, 30000))
    del state["sample_ms"]
    if value[1] + rtt_ms > Monitor.MAX_AGE_MS:
        return None
    return dict(state, age_ms=value[1] + rtt_ms, source=source, received=time.monotonic())


def fresh(state):
    if state is None or "received" not in state:
        return state
    age = state["age_ms"] + elapsed(state["received"])
    if not 0 <= age <= Monitor.MAX_AGE_MS:
        return None
    result = dict(state, age_ms=age)
    del result["received"]
    return result


def checked_jobs(reply, jobs, workload):
    if workload == "mixed":
        if not isinstance(reply, list):
            raise ValueError("Missing mixed results")
        for row in reply:
            if (not isinstance(row, dict)
                    or row.get("output_sha256") != job.output_digest(job.kind(row.get("job")))):
                raise ValueError("Unexpected mixed result")
        reply = [{k: v for k, v in row.items() if k != "output_sha256"} for row in reply]
    return validate_reply(reply, jobs)


class WorkerDisconnected(ValueError):
    """The worker stopped before sending any bytes of the requested reply."""


class Session:
    application = False
    dependency_cache = False
    admission_probe = False
    public_shards = False
    inventory_timeout = 60

    def __init__(self, target):
        self.target = target
        self.adaptive = False
        self.background = False
        self.mixed = False
        self.latest = None
        self.channel = threading.Lock()
        self.refreshes = 0
        self.process = None
        self.ready = False
        self.pending = False
        self.can_start = False

    def write(self, data, deadline):
        dst = self.process.stdin
        view = memoryview(data)
        while view:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([], [dst], [], left)[1]:
                raise TimeoutError("Worker send timeout")
            written = os.write(dst.fileno(), view[:4096])
            if written <= 0:
                raise BrokenPipeError("Worker input closed")
            view = view[written:]

    def exchange(self, data, timeout):
        deadline = time.monotonic() + timeout
        self.write(data, deadline)
        src = self.process.stdout
        response = bytearray()
        while len(response) <= 65536:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([src], [], [], left)[0]:
                raise TimeoutError("Worker response timeout")
            chunk = os.read(src.fileno(), 4096)
            if not chunk:
                if response:
                    raise ValueError("Incomplete worker reply")
                raise WorkerDisconnected("Worker stopped before replying")
            response.extend(chunk)
            if len(response) <= 65536 and response.endswith(b"\n"):
                return json.loads(response)
        raise ValueError("Worker reply too long")

    def launch(self, runtime_cache=False):
        self.started = time.monotonic()
        argv = command(self.target, runtime_cache, self.adaptive, self.background, self.mixed,
                       application=self.application, dependency_cache=self.dependency_cache,
                       admission_probe=self.admission_probe, public_shards=self.public_shards)
        self.process = subprocess.Popen(argv, bufsize=0,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, start_new_session=True)

    def _inventory(self, expected, fields):
        self.launch(True)
        started = time.monotonic()
        reply = self.exchange(json.dumps(expected).encode("ascii") + b"\n", self.inventory_timeout)
        if not isinstance(reply, dict) or set(reply) != fields:
            raise ValueError("Missing runtime inventory")
        missing = reply["missing"]
        if not isinstance(missing, list) or missing != [n for n in worker.TOOLS if n in missing]:
            raise ValueError("Invalid runtime inventory")
        return reply, elapsed(started)

    def probe(self, expected):
        if self.admission_probe:
            raise ValueError("Expected an application admission probe")
        reply, _ = self._inventory(expected, {"missing"})
        return tuple(reply["missing"])

    def probe_application(self, expected):
        """Check tool slots and capacity before sending runner or application files."""
        if not self.admission_probe or self.process is not None:
            raise ValueError("Expected a fresh application admission session")
        reply, duration = self._inventory(expected, {"missing", "capacity"})
        reading = planner.reading(reply["capacity"], duration)
        # A declined probe can already acknowledge quit, even with missing tools.
        self.ready = True
        self.can_start = not reply["missing"]
        return dict(missing=reply["missing"], reading=reading)

    def start(self, stream):
        if self.admission_probe and not self.can_start:
            raise ValueError("Expected a successful application admission probe")
        if self.process is None:
            self.launch()
        deadline = self.started + 150
        if self.admission_probe:
            self.can_start = self.ready = False
            self.write(b"start\n", deadline)
        while True:
            frame = stream.get()
            if frame is None:
                raise ValueError("Packaging interrupted")
            if isinstance(frame, str):
                break
            self.write(frame, deadline)
        trailer = bytes(4) + frame.encode("ascii")
        sent = time.monotonic()
        reply = self.exchange(trailer, deadline - sent)
        if self.background:
            if not isinstance(reply, dict) or set(reply) != {"ready", "latest"}:
                raise ValueError("Missing monitored readiness reply")
            self.latest = observation(reply.pop("latest"), elapsed(sent), "ready")
        if reply != {"ready": frame}:
            raise ValueError("Worker failed its bundle check")
        self.ready = True
        return elapsed(self.started)

    def run(self, assignment):
        with self.channel:
            return self._run(assignment)

    def _run(self, assignment):
        slots, jobs, workload = assignment
        request = json.dumps(dict(jobs=jobs, slots=slots, workload=workload)).encode() + b"\n"
        start = time.monotonic()
        waves = (len(jobs) + slots - 1) // slots
        self.pending = True
        reply = self.exchange(request, waves * worker.WAVE_SECONDS + 30)
        self.pending = False
        if self.background:
            duration = elapsed(start)
            if (not isinstance(reply, dict) or set(reply) != {"rows", "latest", "service_ms"}
                    or type(reply["service_ms"]) not in (int, float)
                    or not 0 <= reply["service_ms"] <= duration + 1):
                raise ValueError("Invalid timed job reply")
            rtt_ms = max(0, duration - reply["service_ms"])
            self.latest = observation(reply["latest"], rtt_ms, "job")
            reply = reply["rows"]
        rows = checked_jobs(reply, jobs, workload)
        return dict(elapsed_ms=elapsed(start), jobs=rows)

    def capacity(self):
        with self.channel:
            started = time.monotonic()
            self.pending = True
            report = self.exchange(b"capacity\n", 30)
            self.pending = False
            return planner.reading(report, elapsed(started))

    def background_capacity(self):
        current = self.latest
        if fresh(current) is not None:
            return current
        with self.channel:
            if fresh(self.latest) is not None:
                return self.latest
            return self._latest("request")

    def _latest(self, source):
        started = time.monotonic()
        self.pending = True
        value = self.exchange(b"latest\n", 30)
        self.pending = False
        return observation(value, elapsed(started), source)

    def refresh_idle(self, stop):
        # Refresh only between requests. One reader owns the pipe at a time.
        while not stop.wait(Monitor.INTERVAL):
            if not self.channel.acquire(blocking=False):
                continue
            try:
                if self.pending:
                    return
                current = fresh(self.latest)
                if current is None or current["age_ms"] >= Monitor.INTERVAL * 1000:
                    self.latest = self._latest("idle")
                    self.refreshes += 1
            finally:
                self.channel.release()

    def close(self):
        p = self.process
        if p is None:
            return
        try:
            # Never mistake a late job response for a cleanup acknowledgment.
            if self.ready and not self.pending and self.exchange(b"quit\n", 30) != {"clean": True}:
                raise ValueError("Workspace cleanup failed")
        finally:
            # EOF lets the worker finish its current batch and remove its root.
            p.stdin.close()
            try:
                if self.pending:
                    p.stdin = None
                    p.communicate(timeout=worker.MAX_JOBS * worker.WAVE_SECONDS + 30)
                code = p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                p.terminate()
                try:
                    p.wait(timeout=worker.WAVE_SECONDS)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                raise
            finally:
                p.stdout.close()
        if code != 0:
            raise ValueError("Worker exited unsuccessfully")


def parallel(tasks):
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = [pool.submit(fn, *args) for fn, *args in tasks]
        return [future.result() for future in futures]


def assign(route, count, workload, capacity):
    if (route not in ROUTES or count not in (3, 6, 9, 12) or workload not in ("tiny", "cpu", "mixed")
            or capacity not in (3, 6) or count % capacity):
        raise ValueError("Invalid trial")
    hosts = 3 if route == "distributed" else 1
    slots = 1 if route == "serial" else capacity // hosts
    groups = [list(range(i, count, hosts)) for i in range(hosts)]
    if workload == "mixed":
        # Give the fixed controls the same longest-first head start as the planner.
        for group in groups:
            group.sort(key=lambda i: -mixplan.BASE_MS[job.kind(i)])
    return [(slots, group, workload) for group in groups]


def trial(sessions, count, workload, route, capacity):
    assignments = assign(route, count, workload, capacity)
    start = time.monotonic()
    hosts = parallel([(sessions[i].run, group) for i, group in enumerate(assignments)])
    return dict(wall_ms=elapsed(start), hosts=hosts)


class LocalSession:
    """Run the same reviewed fixture directly when admission rules out SSH."""
    def __init__(self, initial, started):
        self.tools = tool_paths(ROOT)
        verify(self.tools["node"])
        self.initial = initial
        self.initial_started = started
        self.area = tempfile.TemporaryDirectory(prefix="nb-fleet-", dir="/private/tmp")
        self.monitor = None

    def background_capacity(self):
        current = observation(self.monitor.read(), 0, "local")
        if current is not None:
            # A later monitor gap must never revive the admission sample.
            self.initial = None
        return current

    def capacity(self):
        initial, self.initial = self.initial, None
        if initial is not None and 0 <= elapsed(self.initial_started) <= Monitor.MAX_AGE_MS:
            return initial
        return local_capacity()

    def run(self, assignment):
        slots, jobs, workload = assignment
        started = time.monotonic()
        request = dict(slots=slots, jobs=jobs, workload=workload)
        rows = worker.dispatch(request, lambda i, case: job.run_job(
            Path(self.area.name), i, case, local_tools=self.tools, monitor=self.monitor),
            mixed=workload == "mixed")
        return dict(elapsed_ms=elapsed(started), jobs=checked_jobs(rows, jobs, workload))

    def close(self):
        self.area.cleanup()


def local_capacity():
    start = time.monotonic()
    state = sensor.snapshot()
    duration = elapsed(start)
    return planner.reading(dict(state, sample_ms=duration), duration)


class Probes:
    """One outstanding request per worker. Late replies cannot authorize jobs."""
    def __init__(self, sessions, pool):
        self.sessions = sessions
        self.pool = pool
        self.pending = {}

    def collect(self, background=False):
        readings = [None] * len(self.sessions)
        current = {}
        for i, session in enumerate(self.sessions):
            if i in self.pending:
                if not self.pending[i].done():
                    continue
                self.pending.pop(i).result()  # Discard the old reading, surface failures.
            current[i] = self.pool.submit(session.background_capacity if background else session.capacity)
        ready, _ = wait(current.values(), timeout=0.120)
        for i, future in current.items():
            if future in ready or i == 0:
                readings[i] = future.result()
            else:
                self.pending[i] = future
        if background:
            if fresh(readings[0]) is None:
                # The local worker can start before its first sample completes.
                readings[0] = dict(self.sessions[0].capacity(), source="fallback")
            return [fresh(r) for r in readings]
        return readings

    def drain(self):
        for future in self.pending.values():
            future.result()
        self.pending.clear()


def scheduled_trial(sessions, count, workload, capacity, costs, probes, background=False):
    start = time.monotonic()
    readings = probes.collect(background)
    if workload == "mixed":
        plan = mixplan.choose(readings, costs, count, capacity)
        plan["costs_ms"] = [dict(row) for row in costs]
    else:
        plan = planner.choose(readings, costs, count, capacity, workload)
        plan["costs_ms"] = list(costs)
    tasks, active = [], []
    offset = 0
    for i, size in enumerate(plan["jobs"]):
        if size:
            jobs = plan["assignments"][i] if workload == "mixed" else list(range(offset, offset + size))
            tasks.append((sessions[i].run, (plan["slots"][i], jobs, workload)))
            active.append(i)
            offset += size
    decision_ms = elapsed(start)
    hosts = [None] * 3
    for i, reply in zip(active, parallel(tasks)):
        hosts[i] = reply
    if workload == "mixed":
        mixplan.learn(readings, costs, plan, hosts)
    else:
        planner.learn(readings, costs, plan, hosts, workload)
    return dict(wall_ms=elapsed(start), hosts=hosts, slots=plan["slots"],
                decision_ms=decision_ms, plan=dict(plan, readings=readings, decision_ms=decision_ms))


def route_orders(standalone, background):
    if standalone:
        return [("background" if background else "adaptive",)]
    routes = ("parallel", "distributed", "adaptive")
    if not background:
        return list(itertools.permutations(routes))
    # Each four-round block balances position and immediate predecessors.
    routes += ("background",)
    return [tuple(routes[(i + j) % 4] for j in (0, 1, 3, 2)) for i in range(4)]


def include_mix(report, samples):
    for route, summary in report["routes"].items():
        groups = {name: [] for name in job.EVIDENCE}
        for batch in samples:
            for host in batch[route]["hosts"]:
                if host:
                    for row in host["jobs"]:
                        groups[job.kind(row["job"])].append(row)
        summary["by_kind"] = {name: dict(job_stats(rows), output_sha256=job.output_digest(name))
                              for name, rows in groups.items()}


class LocalProgress:
    """Continue a mixed run on the fleet at most once, between complete batches."""
    def __init__(self, gate):
        self.gate = gate
        self.samples = []
        self.local_costs = None
        self.promotion = None

    def reconsider(self, samples, costs, rounds):
        if len(samples) < 2:
            return False
        route, = costs
        self.promotion = mixplan.reconsider(
            self.gate, samples[-2][route]["wall_ms"], samples[-1][route]["wall_ms"],
            rounds - len(samples))
        if self.promotion is None:
            return False
        self.promotion["completed_rounds"] = len(samples)
        self.samples = samples
        self.local_costs = costs[route][0].copy()
        return True


def scheduled_rounds(sessions, count, rounds, workload, capacity, standalone, background=False,
                     progress=None):
    orders = route_orders(standalone, background)
    costs = {name: (mixplan.initial_costs(len(sessions)) if workload == "mixed"
                    else [planner.COST[workload][0]] * len(sessions))
             for name in orders[0] if name in ("adaptive", "background")}
    samples = []
    if progress is not None and progress.promotion is not None:
        samples = progress.samples
        costs[orders[0][0]][0] = progress.local_costs
    with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
        probes = Probes(sessions, pool)
        for n in range(len(samples), rounds):
            batch = {}
            for route in orders[n % len(orders)]:
                if route in costs:
                    result = scheduled_trial(sessions, count, workload, capacity, costs[route],
                                             probes, background=route == "background")
                    # The next control must get a clean pipe. Standalone batches can
                    # keep using responsive hosts while another probe is outstanding.
                    if not standalone or n + 1 == rounds:
                        start = time.monotonic()
                        probes.drain()
                        result["plan"]["drain_ms"] = elapsed(start)
                        result["wall_ms"] += result["plan"]["drain_ms"]
                    batch[route] = result
                else:
                    batch[route] = trial(sessions, count, workload, route, capacity)
            samples.append(batch)
            if (progress is not None and len(sessions) == 1
                    and progress.reconsider(samples, costs, rounds)):
                return None
    report = summarize_adaptive(samples, count, capacity, standalone=standalone, background=background)
    if workload == "mixed":
        include_mix(report, samples)
    for route in costs:
        key = "plans" if route == "adaptive" else "background_plans"
        report[key] = [s[route]["plan"] for s in samples]
    return report


def standalone_gate(workload, count, capacity, rounds, runtime_cache, mode):
    readings = []

    def sample():
        started = time.monotonic()
        reading = local_capacity()
        readings.append((started, reading))
        return reading

    first = sample()
    if workload == "mixed":
        gate = mixplan.admission(first, count, capacity, rounds, runtime_cache, confirm=sample)
        gate.update(mode=mode, recommended_connect=gate["connect"],
                    readings=[state for _, state in readings])
        if mode != "auto":
            gate["connect"] = mode == "fleet"
    else:
        gate = planner.admission(first, count, capacity, workload, rounds, runtime_cache)
    sampled_at, latest = readings[-1]
    return dict(gate, reading=latest), sampled_at


def compare(targets, count, rounds, workloads, capacity, runtime_cache=False,
            adaptive=False, standalone=False, background=False, admission="auto"):
    if (admission not in ("auto", "local", "fleet")
            or admission != "auto" and (not standalone or tuple(workloads) != ("mixed",))):
        raise ValueError("Admission controls require a standalone mixed workload")
    started = time.monotonic()
    report = dict(transport="ssh" if targets[0] else "loopback", node=VERSION,
                  jobs=count, slots=capacity, workloads={})
    progress = None
    if background:
        if not (adaptive or standalone):
            raise ValueError("Monitoring requires adaptive placement")
        report["monitor"] = dict(interval_ms=Monitor.INTERVAL * 1000, max_age_ms=Monitor.MAX_AGE_MS)
    if standalone:
        if len(workloads) != 1:
            raise ValueError("Select exactly one workload")
        # Decide before opening SSH. No results from either control route are available here.
        gate, sampled_at = standalone_gate(workloads[0], count, capacity, rounds, runtime_cache, admission)
        report["admission"] = dict(gate, elapsed_ms=elapsed(started))
        if not gate["connect"]:
            if workloads[0] == "mixed" and admission == "auto":
                progress = LocalProgress(gate)
            setup = time.monotonic()
            session = LocalSession(gate["reading"], sampled_at)
            try:
                setup_ms = elapsed(setup)
                with (Monitor(sensor.snapshot) if background else nullcontext()) as session.monitor:
                    result = scheduled_rounds([session], count, rounds, workloads[0], capacity,
                                              True, background, progress)
            finally:
                cleanup = time.monotonic()
                session.close()
                cleanup_ms = elapsed(cleanup)
            if result is not None:
                report["workloads"][workloads[0]] = result
                report.update(transport="local", setup_ms=setup_ms, cleanup_ms=cleanup_ms,
                              elapsed_ms=elapsed(started))
                return report
            report["promotion"] = dict(progress.promotion, local_setup_ms=setup_ms,
                                       local_cleanup_ms=cleanup_ms)
            report["admission"]["connect"] = True
    sessions = [Session(t) for t in (None, *targets)]
    if "mixed" in workloads:
        for session in sessions:
            session.mixed = True
    if adaptive or standalone:
        for session in sessions:
            session.adaptive = True
            session.background = background
    stop = threading.Event()
    pool, refreshers = None, []
    try:
        report.update(provision_cached(sessions) if runtime_cache else provision(sessions))
        if background:
            pool = ThreadPoolExecutor(max_workers=len(sessions))
            refreshers = [pool.submit(session.refresh_idle, stop) for session in sessions]
        # Standalone execution never sends filler jobs to otherwise idle peers.
        if not standalone:
            report["first_wave"] = trial(sessions, 3, "tiny", "distributed", 3)
        orders = list(itertools.permutations(ROUTES))
        for workload in workloads:
            if adaptive or standalone:
                report["workloads"][workload] = scheduled_rounds(
                    sessions, count, rounds, workload, capacity, standalone, background, progress)
                continue
            samples = []
            for n in range(rounds):
                order = orders[n % len(orders)]
                samples.append({r: trial(sessions, count, workload, r, capacity) for r in order})
            report["workloads"][workload] = summarize(samples)
            if workload == "mixed":
                include_mix(report["workloads"][workload], samples)
    finally:
        start = time.monotonic()
        stop.set()
        try:
            if pool:
                pool.shutdown(wait=True)
                for future in refreshers:
                    future.result()
                report["idle_refreshes"] = [s.refreshes for s in sessions]
        finally:
            parallel([(s.close,) for s in sessions])
            report["cleanup_ms"] = elapsed(start)
    if standalone:
        report["elapsed_ms"] = elapsed(started)
        return report
    # Charge all first-use costs to distribution, even the local worker's
    # share. This compares against an already prepared local environment.
    overhead = report["setup_ms"] + report["cleanup_ms"]
    overhead += report["first_wave"]["wall_ms"]
    routes = route_orders(False, background)[0] if adaptive else ROUTES
    totals = {route: sum(w["routes"][route]["total_ms"] for w in report["workloads"].values())
              for route in routes}
    report["distribution_cost_ms"] = overhead
    report["net_saving_ms"] = totals["parallel"] - totals["distributed"] - overhead
    if adaptive:
        report["adaptive_net_saving_ms"] = totals["parallel"] - totals["adaptive"] - overhead
    if background:
        report["background_net_saving_ms"] = totals["parallel"] - totals["background"] - overhead
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--host", type=host, action="append", metavar="USER@IP",
                       help="Specify twice for two trusted Macs with known SSH host keys")
    scope.add_argument("--loopback", action="store_true", help="Run all three workers on this Mac")
    parser.add_argument("--runtime-cache", action="store_true",
                        help="Keep verified Node and NativeBuild bytes on each participating Mac")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--adaptive", action="store_true",
                      help="Compare capacity-based placement with local parallel and equal splits")
    mode.add_argument("--adaptive-only", action="store_true",
                      help="Run one workload without controls and decide whether to contact peers")
    parser.add_argument("--admission", choices=("auto", "local", "fleet"), default="auto",
                        help="Standalone mixed control: decide automatically, stay local or open all sessions")
    parser.add_argument("--background", action="store_true",
                        help="Use a session monitor with --adaptive-only or compare it with --adaptive")
    parser.add_argument("--jobs", type=int, default=3, choices=(3, 6, 9, 12))
    parser.add_argument("--slots", type=int, default=3, choices=(3, 6),
                        help="Total active jobs in either parallel route")
    parser.add_argument("--rounds", type=int, default=6, choices=(1, 6, 12, 24))
    parser.add_argument("--workload", choices=("both", "tiny", "cpu", "mixed"), default="both",
                        help="Default runs tiny and cpu. Select mixed for builds, suites and SQLite.")
    args = parser.parse_args()
    if args.jobs % args.slots:
        parser.error("Choose a whole number of job waves")
    if args.adaptive_only and args.workload == "both":
        parser.error("Choose tiny, cpu or mixed for standalone placement")
    if args.admission != "auto" and not (args.adaptive_only and args.workload == "mixed"):
        parser.error("--admission local or fleet requires --adaptive-only --workload mixed")
    if args.background and not (args.adaptive or args.adaptive_only):
        parser.error("--background requires --adaptive or --adaptive-only")
    if args.host and (len(args.host) != 2 or len({h.split("@")[1] for h in args.host}) != 2):
        parser.error("Choose two distinct trusted peers")
    workloads = ("tiny", "cpu") if args.workload == "both" else (args.workload,)
    try:
        report = compare(args.host or [None, None], args.jobs, args.rounds, workloads, args.slots,
                         runtime_cache=args.runtime_cache, adaptive=args.adaptive,
                         standalone=args.adaptive_only, background=args.background, admission=args.admission)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError):
        parser.exit(1, "Trial invalid. Check the bundle, pinned tools, SSH access and worker cleanup.\n")
    print(json.dumps(report, allow_nan=False))


if __name__ == "__main__":
    main()
