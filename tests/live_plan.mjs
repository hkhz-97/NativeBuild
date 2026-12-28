import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";

// Longest groups first. A null load reserves a worker for its current job.
export function assign(groups, durations, initial) {
  const load = [...initial];
  const lanes = load.map(() => []);
  const weighted = groups.map(group => ({
    group, ms: group.reduce((sum, file) => sum + durations.get(file), 0),
  }));
  for (const { group, ms } of weighted.sort((a, b) => b.ms - a.ms)) {
    let best;
    for (const [i, start] of load.entries()) {
      if (start !== null && (best === undefined || start < load[best])) best = i;
    }
    if (best === undefined || !Number.isFinite(ms) || ms < 0) throw new Error("Missing worker or file timing");
    lanes[best].push(group);
    load[best] += ms;
  }
  return lanes;
}

// Check the real CLI against the independent JS split, including its decision
// to keep the current layout when the parallel phase would not finish sooner.
export function rebalance(binary, plan, history) {
  const started = process.hrtime.bigint();
  const report = JSON.parse(execFileSync(binary, ["scheduler", "rebalance"], {
    input: JSON.stringify({ version: 1, plan, history }), maxBuffer: 8 * 1024 * 1024, timeout: 10000,
  }));
  const planning_ms = Number(process.hrtime.bigint() - started) / 1e6;
  const { version, plan: next, reason, before_ms, after_ms } = report;
  assert.equal(version, 1);
  if (history) {
    const times = new Map(history.lanes.flatMap(lane => lane.files));
    const overhead = history.lanes.map(lane => lane.overhead_ms);
    const grouped = new Set(plan.together.flat());
    const singles = plan.lanes.flat().filter(file => !grouped.has(file)).map(file => [file]);
    const proposed = assign([...plan.together, ...singles], times, overhead).map(files => files.flat());
    const score = lanes => Math.max(history.scenario_ms, ...lanes.map((files, i) =>
      files.length ? files.reduce((total, file) => total + times.get(file), overhead[i]) : 0));
    const original = score(plan.lanes);
    const candidate = score(proposed);
    assert.equal(before_ms, original);
    assert.equal(after_ms, Math.min(original, candidate));
    assert.equal(reason, candidate < original ? "faster" : "no_gain");
    assert.deepEqual(next, candidate < original ? { ...plan, lanes: proposed } : plan);
  } else {
    assert.equal(reason, "no_history");
    assert.equal(before_ms, null);
    assert.equal(after_ms, null);
    assert.deepEqual(next, plan);
  }
  return { lanes: next.lanes, decision: { reason, before_ms, after_ms, planning_ms } };
}
