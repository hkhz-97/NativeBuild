"""Split the offline fixture's existing Next.js trace-build into serial wall times."""
import json


PHASES = {
    "run-turbopack": "turbopack",
    "run-typescript": "typescript",
    "static-check": "static_check",
    "static-generation": "static_generation",
    "output-standalone": "standalone",
}


def _typescript_parts(calls, start, stop):
    if not isinstance(calls, list) or len(calls) != 2:
        raise ValueError("Expected both TypeScript launches")
    cursor, remaining = start, stop - start
    result = {}
    for kind, call in zip(("show_config", "no_emit"), calls):
        if not isinstance(call, list) or len(call) != 3 or call[0] != kind:
            raise ValueError(f"Expected a successful {kind} launch")
        _, stamp, duration = call
        if (type(stamp) is not int or type(duration) is not int
                or not cursor <= stamp < stamp + duration <= stop):
            raise ValueError("TypeScript launches overlap or exceed the parent span")
        result[kind] = duration / 1000
        remaining -= duration
        cursor = stamp + duration
    result["other"] = remaining / 1000
    return result


def parse_build_trace(raw, build_ms, seen, *, typescript=None):
    """Validate a fresh build before returning milliseconds, without copying trace metadata."""
    if type(build_ms) not in (int, float) or not 0 <= build_ms < 2**53:
        raise ValueError("Invalid outer build clock")
    spans = []
    for line in raw.splitlines():
        batch = json.loads(line)
        if not isinstance(batch, list) or not all(isinstance(s, dict) for s in batch):
            raise ValueError("Expected arrays of Next.js trace spans")
        spans.extend(batch)
    roots = [s for s in spans if s.get("name") == "next-build"]
    if len(roots) != 1:
        raise ValueError("Expected one Next.js build")
    root = roots[0]
    tags = root.get("tags")
    if (root.get("parentId") is not None or not isinstance(tags, dict)
            or tags.get("version") != "16.5.1" or tags.get("bundler") != "turbopack"):
        raise ValueError("Unexpected Next.js version, bundler or root")
    trace = root.get("traceId")
    if (not isinstance(trace, str) or not trace.strip() or trace in seen
            or any(s.get("traceId") != trace for s in spans)):
        raise ValueError("Expected a fresh, consistent Next.js trace")

    ids = set()

    def interval(span):
        start, duration, key = span.get("timestamp"), span.get("duration"), span.get("id")
        if (type(start) is not int or not 0 <= start < 2**53
                or type(duration) is not int or not 0 < duration < 2**53
                or type(key) is not int or key <= 0 or key in ids):
            raise ValueError("Invalid Next.js span")
        ids.add(key)
        return start, start + duration

    # Next also records overlapping work, including persistence during TypeScript.
    # Count only the direct stages the app router awaits in sequence.
    cursor, end = interval(root)
    result = {}
    parts = None
    if typescript is None and "nativebuildTsc" in tags:
        raise ValueError("Unexpected instrumented Next.js build")
    accounted = 0
    for name, field in PHASES.items():
        matches = [s for s in spans if s.get("name") == name
                   and type(s.get("parentId")) is int and s["parentId"] == root["id"]]
        if len(matches) != 1:
            raise ValueError(f"Expected one direct {name} span")
        start, stop = interval(matches[0])
        if not cursor <= start < stop <= end:
            raise ValueError("Next.js stages overlap or fall outside the build")
        if field == "typescript" and typescript is not None:
            parts = _typescript_parts(tags.get("nativebuildTsc"), start, stop)
        result[field] = (stop - start) / 1000
        accounted += stop - start
        cursor = stop
    result["other_next"] = (root["duration"] - accounted) / 1000
    outside = build_ms - root["duration"] / 1000
    # NativeBuild truncates the enclosing stage to whole milliseconds.
    if outside < 0 and (type(build_ms) is not int or outside <= -1):
        raise ValueError("Next.js trace exceeds the build stage")
    result["outside_next"] = max(0, outside)
    if parts is not None:
        typescript.update(parts)
    seen.add(trace)
    return result
