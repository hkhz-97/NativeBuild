"""Time TypeScript startup and the first project check on the disposable verification fixture."""
import hashlib
import json
import math

from measure_preflight import quick_app, require


TS_SHA256 = "3ae902c92cc44dace175c0e69e13a4b0899f6983c6121d76b9ab8dd5795e7675"
FIELDS = {"node_to_entry", "load", "loaded_to_check", "execute", "program", "bind", "check",
          "emit", "parse", "resolve_module", "resolve_type", "read", "write"}

ENTRY = r"""
"use strict";
const { performance } = require("node:perf_hooks");
const start = performance.now();
const ts = require("./nativebuild-original.cjs");
const loaded = performance.now();
module.exports = ts;
if (process.argv[2] === __filename && process.argv[3] === ".next/cache/.tsbuildinfo" &&
    process.argv[4] === process.cwd()) {
  const expected = ["--noEmit", "--incremental", "--tsBuildInfoFile", process.argv[3]];
  let first = true;
  // The actual exports are read-only getters. Only the retained host sees this facade.
  module.exports = Object.create(ts, { executeCommandLine: { value(system, callback, args) {
    if (!first) return ts.executeCommandLine(system, callback, args);
    first = false;
    const perf = ts.performance;
    if (system !== ts.sys || ts.version !== "5.9.3" || perf.isEnabled() ||
        JSON.stringify(args) !== JSON.stringify(expected)) {
      throw new Error("Expected an untraced initial verification project check");
    }
    perf.enable();
    try {
      const begin = performance.now();
      const result = ts.executeCommandLine(system, callback, args);
      const end = performance.now();
      if (perf.getCount("beforeProgram") !== 1 || perf.getCount("afterProgram") !== 1) {
        throw new Error("Expected exactly one TypeScript program");
      }
      const duration = perf.getDuration;
      const timings = {
        node_to_entry: start - performance.nodeTiming.nodeStart,
        load: loaded - start, loaded_to_check: begin - loaded, execute: end - begin,
        program: duration("Program"), bind: duration("Bind"), check: duration("Check"),
        emit: duration("Emit"), parse: duration("Parse"), resolve_module: duration("ResolveModule"),
        resolve_type: duration("ResolveTypeReference"), read: duration("I/O Read"), write: duration("I/O Write"),
      };
      require("node:fs").writeFileSync(__MARKER__, JSON.stringify(timings), {flag: "wx", mode: 0o600});
      return result;
    } finally {
      perf.disable();
    }
  }}});
}
"""


def install(project):
    root = project.parent
    require(root.name.startswith("nativebuild-quick-") and project == root / "app"
            and project.is_absolute() and project.resolve() == project, "Expected a disposable quick app")
    entry = project / "node_modules/typescript/lib/typescript.js"
    original = quick_app.fixture.regular(entry)
    require(hashlib.sha256(original).hexdigest() == TS_SHA256, "Unexpected TypeScript installation")
    marker = root / "program.json"
    with entry.with_name("nativebuild-original.cjs").open("xb") as target:
        target.write(original)
    entry.write_text(ENTRY.replace("__MARKER__", json.dumps(str(marker))))
    return marker


def read(marker, stage_ms):
    timings = json.loads(quick_app.fixture.regular(marker))
    require(isinstance(timings, dict) and timings.keys() == FIELDS and all(
        type(value) in (int, float) and math.isfinite(value) and value >= 0 for value in timings.values()
    ), "Invalid TypeScript timing evidence")
    require(0 < timings["program"] <= timings["execute"] and timings["load"] > 0
            and sum(timings[key] for key in ("node_to_entry", "load", "loaded_to_check", "execute")) <= stage_ms + 1,
            "Compiler measurements exceed the typecheck stage")
    return timings
