"""Convert Darwin process and wall-clock counters using the host's Mach timebase."""
import ctypes


def milliseconds_per_tick():
    timebase = (ctypes.c_uint32 * 2)()
    if ctypes.CDLL(None).mach_timebase_info(ctypes.byref(timebase)) or not all(timebase):
        raise OSError("Mach timebase unavailable")
    return timebase[0] / timebase[1] / 1e6
