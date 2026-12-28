"""Sample a foreground command tree on macOS, with 100% CPU per logical core.

CPU includes work by children that their parents have waited for. RSS is a
snapshot of live processes, so shared pages may be counted more than once.
Short-lived allocations between samples and detached orphans may be missed.
"""
import ctypes as C
import os
import select
import signal
import statistics
import subprocess
import tempfile
import time
from contextlib import closing, suppress

from mach_clock import milliseconds_per_tick


# Darwin sys/resource.h, rusage_info_v1. CPU counters use Mach absolute ticks.
class _Usage(C.Structure):
    _fields_ = [
        ("uuid", C.c_ubyte * 16),
        ("user", C.c_uint64), ("system", C.c_uint64),
        ("wakeups_pageins_wired", C.c_uint64 * 4),
        ("rss", C.c_uint64), ("footprint", C.c_uint64),
        ("start", C.c_uint64), ("exit", C.c_uint64),
        ("child_user", C.c_uint64), ("child_system", C.c_uint64),
        ("child_wakeups_pageins_elapsed", C.c_uint64 * 4),
    ]


_proc = C.CDLL("/usr/lib/libproc.dylib", use_errno=True)
_proc.proc_pid_rusage.argtypes = [C.c_int, C.c_int, C.POINTER(_Usage)]
_proc.proc_listchildpids.argtypes = [C.c_int, C.c_void_p, C.c_int]
_ticks = C.CDLL(None).mach_absolute_time
_ticks.restype = C.c_uint64
_TICK_MS = milliseconds_per_tick()


def _sample(states, start_ticks, previous_ticks, ticks, cpu_delta):
    # A slow tree read can outlast the sampling interval. Use its completion
    # tick for both clocks so integrating the percentages recovers CPU work.
    live = [s for s in states.values() if not s.exit]
    return dict(elapsed_ms=(ticks - start_ticks) * _TICK_MS, interval_ms=(ticks - previous_ticks) * _TICK_MS,
                cpu_pct=100 * cpu_delta / (ticks - previous_ticks),
                rss_bytes=sum(s.rss for s in live), processes=len(live))


def _read(pid):
    info = _Usage()
    if _proc.proc_pid_rusage(pid, 1, C.byref(info)):
        raise OSError(C.get_errno(), "Cannot read process usage")
    return info


def _children(pid):
    size = 16
    while True:
        ids = (C.c_int * size)()
        count = _proc.proc_listchildpids(pid, ids, C.sizeof(ids))
        if count < 0:
            raise OSError(C.get_errno(), "Cannot list child processes")
        if count < size:
            return ids[:count]
        size *= 2


def _tree(root):
    # Reaping moves a child's cumulative CPU into its parent. Retry if that
    # transfer occurred during enumeration, so the child isn't counted twice.
    for _ in range(3):
        states = {}
        pending = [(root, None)]
        try:
            while pending:
                pid, parent = pending.pop()
                if pid in states:
                    # A child can move between two parents during enumeration.
                    raise ProcessLookupError("Duplicate process in tree")
                info = states[pid] = _read(pid)
                info.parent_pid = parent
                if not info.exit:
                    for child in _children(pid):
                        pending.append((child, pid))
            for pid, info in states.items():
                if not info.exit:
                    after = _read(pid)
                    if (info.start, info.child_user, info.child_system) != (
                            after.start, after.child_user, after.child_system):
                        break
            else:
                return states
        except (ProcessLookupError, PermissionError):
            # A disappearing or protected descendant can deny libproc access.
            # Discard the whole tree rather than report a partial total.
            continue
    return {}


def _stop(process, known, owner_grace=0):
    # A fixture owner may need its children alive to stop the server cleanly
    # and remove resources outside the process tree.
    if owner_grace > 0:
        process.terminate()
        try:
            process.wait(timeout=owner_grace)
            return
        except subprocess.TimeoutExpired:
            pass
    with suppress(OSError):
        known.update(_tree(process.pid))
    # macOS can return EPERM for an already exited group awaiting waitpid.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    # NativeBuild places some descendants in a separate process group.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid, info in known.items():
            if pid != process.pid:
                with suppress(ProcessLookupError, PermissionError):
                    if _read(pid).start == info.start:
                        os.kill(pid, sig)
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
    process.wait()


def measure(argv, cwd, env, *, timeout=180, interval=0.1, include_ticks=False, stdin=None, reply=None,
            observe=None, observe_tree=None, owner_grace=0):
    """Sample full live intervals. An optional reply consumes one inspection line inside the timer.

    observe(stream, chunk, elapsed_ms) receives raw stdout and stderr bytes, excluding
    the inspection. Observation times are upper bounds. Unseen bytes get the exit time.
    observe_tree(states, ticks) receives each recorded tree and its completion tick.
    Treat the supplied states as read-only.
    owner_grace gives a trusted controller time in seconds to handle SIGTERM before tree shutdown.
    """
    if timeout <= 0 or interval <= 0:
        raise ValueError("timeout and interval must be positive")
    if reply is not None and stdin is not None:
        raise ValueError("Inline review requires a dedicated stdin pipe")
    inspection = bytearray()
    samples, known = [], {}
    missed_samples = 0
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, closing(select.kqueue()) as queue:
        streams = {stdout.fileno(): "stdout", stderr.fileno(): "stderr"}
        offsets = dict.fromkeys(streams, 0)

        def drain(fd, wall_ms=None):
            # Snapshot the extent so a busy writer cannot keep us here indefinitely.
            end = os.fstat(fd).st_size
            while offsets[fd] < end:
                data = os.pread(fd, min(65536, end - offsets[fd]), offsets[fd])
                if not data:
                    break
                offsets[fd] += len(data)
                observe(streams[fd], data, wall_ms if wall_ms is not None else (time.monotonic() - started) * 1000)

        # Watch before spawn so even the earliest inspection wakes the sampler.
        if observe is not None or reply is not None:
            queue.control([select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                                         flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=select.KQ_NOTE_WRITE)
                           for fd in streams if observe is not None or fd == stdout.fileno()], 0)
        if reply is not None:
            stdin = subprocess.PIPE
        started, previous_ticks, previous_cpu = time.monotonic(), _ticks(), 0
        start_ticks = previous_ticks
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=stderr,
                                   start_new_session=True)
        try:
            event = select.kevent(process.pid, filter=select.KQ_FILTER_PROC,
                                  flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                  fflags=select.KQ_NOTE_EXIT)
            with suppress(ProcessLookupError):
                queue.control([event], 0)
            deadline = started + timeout
            target = started + interval
            while process.poll() is None:
                delay = min(deadline, target) - time.monotonic()
                events = queue.control(None, 1, delay) if delay > 0 else []
                if events and events[0].filter == select.KQ_FILTER_PROC:
                    break
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if events and reply is not None and events[0].ident == stdout.fileno():
                    # pread leaves the child's stdout offset untouched. Bound both sides of the exchange.
                    limit = 1024 * 1024
                    chunk = os.pread(stdout.fileno(), limit + 1 - len(inspection), len(inspection))
                    inspection.extend(chunk)
                    if len(inspection) > limit:
                        raise ValueError("Oversized inline inspection")
                    if b"\n" in chunk:
                        if chunk.count(b"\n") != 1 or not chunk.endswith(b"\n"):
                            raise ValueError("Unexpected output before inline approval")
                        answer = reply(bytes(inspection))
                        if not answer or len(answer) > select.PIPE_BUF:
                            raise ValueError("Invalid inline reply length")
                        if time.monotonic() >= deadline:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        if observe is None:
                            queue.control([select.kevent(stdout.fileno(), filter=select.KQ_FILTER_VNODE,
                                                         flags=select.KQ_EV_DELETE)], 0)
                        else:
                            offsets[stdout.fileno()] = len(inspection)
                        process.stdin.write(answer)
                        process.stdin.close()
                        reply = None
                elif events and observe is not None:
                    drain(events[0].ident)
                if time.monotonic() < target:
                    continue
                states = _tree(process.pid)
                ticks = _ticks()
                if process.poll() is not None:
                    break
                target += interval
                if target < time.monotonic():
                    target = time.monotonic() + interval
                if not states:
                    missed_samples += 1
                    continue
                # libproc can report exit before poll() can reap the root.
                if states[process.pid].exit:
                    continue
                known = states
                cpu = sum(s.user + s.system + s.child_user + s.child_system for s in states.values())
                if cpu >= previous_cpu:
                    samples.append(_sample(states, start_ticks, previous_ticks, ticks, cpu - previous_cpu))
                    if include_ticks:
                        samples[-1]["mach_ticks"] = ticks
                    if observe_tree is not None:
                        observe_tree(states, ticks)
                else:
                    # Preserve the last complete interval boundary. Rebasing on a partial
                    # tree would count recovered child CPU twice in the next sample.
                    missed_samples += 1
                    continue
                previous_ticks, previous_cpu = ticks, cpu
            code = process.wait()
            wall_ms = (time.monotonic() - started) * 1000
        except BaseException:
            _stop(process, known, owner_grace)
            raise
        finally:
            if reply is not None:
                process.stdin.close()
        if reply is not None:
            raise ValueError("Missing complete inline inspection")
        if observe is not None:
            for fd in streams:
                drain(fd, wall_ms)
        stdout.seek(len(inspection))
        stderr.seek(0)
        return dict(returncode=code, stdout=stdout.read().decode(errors="replace"),
                    stderr=stderr.read().decode(errors="replace"), wall_ms=wall_ms, samples=samples,
                    missed_samples=missed_samples)


def usage(samples):
    """Summarize live samples. A sub-interval command has no measured extrema."""
    report = {}
    for key in ("cpu_pct", "rss_bytes"):
        values = [sample[key] for sample in samples]
        report[key] = dict(low=min(values, default=None), peak=max(values, default=None),
                           median=statistics.median(values) if values else None)
    return report
