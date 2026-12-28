"""On-demand macOS host readings, using the engine's CPU and VM counters."""
import ctypes as _capacity_c
import math as _capacity_math
import os as _capacity_os
import sys as _capacity_sys
import time as _capacity_time


def _capacity_mach():
    if _capacity_sys.platform != "darwin":
        raise OSError("Host capacity requires macOS")
    c = _capacity_c
    lib = c.CDLL(None)
    word = c.c_uint32
    words = c.POINTER(word)
    lib.mach_host_self.argtypes = []
    lib.mach_host_self.restype = word
    lib.mach_port_deallocate.argtypes = [word, word]
    lib.host_processor_info.argtypes = [word, c.c_int, words, c.POINTER(words), words]
    lib.vm_deallocate.argtypes = [word, c.c_void_p, c.c_size_t]
    lib.host_statistics64.argtypes = [word, c.c_int, words, words]
    return lib


def _capacity_ticks(lib, host, task):
    # PROCESSOR_CPU_LOAD_INFO returns fresh counters per logical core.
    # Aggregate host_statistics CPU readings may be cached between requests.
    c = _capacity_c
    cores, count = c.c_uint32(), c.c_uint32()
    ticks = c.POINTER(c.c_uint32)()
    if lib.host_processor_info(host, 2, c.byref(cores), c.byref(ticks), c.byref(count)) or not ticks:
        raise OSError("Cannot sample CPU ticks")
    try:
        if not cores.value or count.value != 4 * cores.value:
            raise ValueError("Invalid CPU counters")
        return ticks[:count.value]
    finally:
        if lib.vm_deallocate(task, ticks, count.value * c.sizeof(c.c_uint32)):
            raise OSError("Cannot release CPU counters")


def _capacity_idle(before, after):
    if not before or len(before) != len(after) or len(before) % 4:
        raise ValueError("Inconsistent CPU samples")
    # Four counters per core in mach/machine.h order: user, system, idle, nice.
    changes = [end - start for start, end in zip(before, after)]
    total = sum(changes)
    if min(changes) < 0 or not total:
        raise ValueError("CPU counters reset or did not advance")
    return (len(changes) // 4) * sum(changes[2::4]) / total


def _capacity_available(lib, host):
    # HOST_VM_INFO64 reports 32-bit words. Its first three are free, active
    # and inactive. Free already includes speculative pages. Use the same
    # estimate as src/core/system/macos.rs, with no credit for swap.
    c = _capacity_c
    stats = (c.c_uint32 * 1024)()  # HOST_INFO_MAX
    count = c.c_uint32(len(stats))
    if lib.host_statistics64(host, 4, stats, c.byref(count)) or not 3 <= count.value <= len(stats):
        raise OSError("Cannot sample VM counters")
    page_size = c.c_size_t.in_dll(lib, "vm_kernel_page_size").value
    if not page_size or page_size & (page_size - 1):
        raise ValueError("Invalid kernel page size")
    return (stats[0] + stats[2]) * page_size


def snapshot():
    """Estimate idle logical cores over 50 ms and available bytes at the end."""
    lib = _capacity_mach()
    task = _capacity_c.c_uint32.in_dll(lib, "mach_task_self_").value
    host = lib.mach_host_self()
    if not host:
        raise OSError("Cannot access host counters")
    try:
        before = _capacity_ticks(lib, host, task)
        _capacity_time.sleep(0.05)
        after = _capacity_ticks(lib, host, task)
        load = _capacity_os.getloadavg()[0]
        if not _capacity_math.isfinite(load) or load < 0:
            raise ValueError("Invalid load average")
        return dict(logical_cores=len(after) // 4, idle_cores=_capacity_idle(before, after),
                    available_bytes=_capacity_available(lib, host), load_1m=load)
    finally:
        if lib.mach_port_deallocate(task, host):
            raise OSError("Cannot release host port")
