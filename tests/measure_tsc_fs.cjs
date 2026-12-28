const fs = require("node:fs");
const totals = {};
const starts = {};
const phases = { Program: "program", Parse: "parse", ResolveModule: "resolve" };
for (const key of Object.values(phases)) totals[key] = { calls: 0, ms: 0 };

function record(key, start) {
  totals[key].ms += performance.now() - start;
  totals[key].calls++;
}

// TypeScript emits these marks with --extendedDiagnostics, including parses outside createProgram.
globalThis.onProfilerEvent = (mark) => {
  if (starts.program === undefined && mark !== "beforeProgram") return;
  const before = mark.startsWith("before");
  const key = phases[mark.slice(before ? 6 : 5)];
  if (!key) return;
  if (before) {
    starts[key] = performance.now();
  } else {
    record(key, starts[key]);
    starts[key] = undefined;
  }
};

function track(owner, method, key) {
  const original = owner[method];
  totals[key] = { calls: 0, ms: 0 };
  owner[method] = function (...args) {
    if (starts.program === undefined) return original.apply(this, args);
    const start = performance.now();
    try {
      return original.apply(this, args);
    } finally {
      record(key, start);
    }
  };
}

track(fs, "statSync", "stat");
track(fs, "readdirSync", "readdir");
track(fs.realpathSync, "native", "realpath");
track(fs, "readFileSync", "read");
process.on("exit", () => fs.writeSync(2, JSON.stringify(totals) + "\n"));
